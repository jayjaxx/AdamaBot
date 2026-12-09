import asyncio
import logging

import discord
from discord import app_commands
from discord.ext import commands

from adama import channels as ch
from adama.access import managed_channels
from adama.config import GlobalConfig
from adama.constants import _BOT_EXTENSION_DIRECTORY, _BOT_EXTENSION_MODULE
from adama.container import Container
from adama.models.galaxy import (
	STATE_ENDED,
	STATE_IN_PROGRESS,
	STATE_INITIALIZING,
	Galaxy,
)
from adama.models.player import LOCATION_COMBAT, Player
from adama.names import with_names
from adama.perms import GM_COMMAND_PERMISSION, UserError, is_gm
from adama.rules import GameError
from adama.rules.players import current_ship
from adama.status import split_message

logger = logging.getLogger()

# Commands that still work in the otherwise blind #starting-games.
STARTING_GAMES_COMMANDS = {"startinitialization", "gm", "ungm", "shutdown"}
# The only commands brigged and dead players can use.
BRIGGED_COMMANDS = {"status", "roll", "control", "help"}
DEAD_COMMANDS = {"control", "help"}
# After /endgame, for everyone (control included). /endgame itself (control only) can
# be run again to retry channels Discord wouldn't open.
ENDED_COMMANDS = {"status", "control", "endgame"} | STARTING_GAMES_COMMANDS
# Commands that work in any channel (DMs, VCs and channels ADAMA didn't make
# included) and in any game state. Dead, brigged and destroyed-ship rules still apply.
ANYWHERE_COMMANDS = {"roll"}


def restricted_reason(dead: bool, brigged: bool, command: str | None) -> str | None:
	"""Why a dead or brigged player can't use this command, if they can't."""
	if dead and command not in DEAD_COMMANDS:
		return "You're dead: you can only use /control and /help."
	if brigged and command not in BRIGGED_COMMANDS:
		return (
			"You're in the brig: you can only use /status, /roll, /control and /help."
		)
	return None


DESTROYED_SHIP = (
	"This ship has been destroyed. If you're reading this, control should be on their "
	"way to deal with you. If they aren't here shortly, use /control."
)


def destroyed_reason(galaxy: Galaxy, player: Player, command: str | None) -> str | None:
	"""Players aboard (or in the brig of) a destroyed ship can only call control."""
	if player.location == LOCATION_COMBAT or command == "control":
		return None
	ship = current_ship(galaxy, player)
	return DESTROYED_SHIP if ship is not None and ship.destroyed else None


def describe_command(interaction: discord.Interaction, outcome: str) -> str:
	"""One log line: who ran what, where, how it went and how long it took (from
	Discord receiving it to now). Never raises: logging mustn't break a command."""
	try:
		command = interaction.command
		name = command.qualified_name if command else "?"
		options = " ".join(
			f"{key}={getattr(value, 'name', value)}"
			for key, value in interaction.namespace
		)
		channel = getattr(interaction.channel, "name", interaction.channel_id)
		ms = (discord.utils.utcnow() - interaction.created_at).total_seconds() * 1000
		user = interaction.user
	except Exception:
		return f"A command: {outcome}"
	return (
		f"{user.name} ({user.id}) ran /{name}"
		+ (f" {options}" if options else "")
		+ f" in #{channel}: {outcome} ({ms:.0f} ms)"
	)


def targets_bot(interaction: discord.Interaction) -> bool:
	"""Whether a user option names a bot (ADAMA included): bots can't be players,
	office holders or controllers."""
	return any(
		isinstance(value, (discord.Member, discord.User)) and value.bot
		for _, value in interaction.namespace
	)


def is_blind(interaction: discord.Interaction) -> bool:
	"""Whether the bot ignores commands in this channel: some text channels and every VC."""
	channel = interaction.channel
	if isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
		return True
	name = getattr(channel, "name", None)
	if name not in ch.BLIND_TEXT_CHANNELS:
		return False
	command = interaction.command.name if interaction.command else None
	return not (name == "starting-games" and command in STARTING_GAMES_COMMANDS)


def is_known_channel(galaxy: Galaxy, channel_id: int | None) -> bool:
	"""Channels ADAMA made or set up: its permanent channels, ship and combat channels
	and PDAs. It ignores commands anywhere else (e.g. a channel someone added
	mid-game). Before the server is set up, nothing is known, so nothing is refused."""
	if not galaxy.discord.channels:
		return True
	known = (
		managed_channels(galaxy)
		| set(galaxy.discord.channels.values())
		| set(galaxy.discord.pdas.values())
	)
	return channel_id in known


def hide_from_players(command) -> None:
	"""Control commands only show in the command list for roles with the GM permission.
	The control_only check still guards them if a server overrides this."""
	if isinstance(command, (app_commands.Command, app_commands.Group)) and (
		command.extras.get("gm")
	):
		command.default_permissions = GM_COMMAND_PERMISSION


async def reply(
	interaction: discord.Interaction, text: str, *, ephemeral: bool = False
) -> None:
	"""Replies with text of any length, without pinging anyone."""
	text = with_names(getattr(interaction, "guild", None), text)
	no_mentions = discord.AllowedMentions.none()
	for chunk in split_message(text):
		if interaction.response.is_done():
			await interaction.followup.send(
				chunk, ephemeral=ephemeral, allowed_mentions=no_mentions
			)
		else:
			await interaction.response.send_message(
				chunk, ephemeral=ephemeral, allowed_mentions=no_mentions
			)


# Commands whose replies everyone in the channel sees (/status too, in a PDA).
PUBLIC_COMMANDS = {"roll"}


def replies_publicly(galaxy: Galaxy, interaction: discord.Interaction) -> bool:
	command = interaction.command.name if interaction.command else None
	if command == "status":
		return interaction.channel_id in galaxy.discord.pdas.values()
	return command in PUBLIC_COMMANDS


async def defer(interaction: discord.Interaction, *, ephemeral: bool = True, **kwargs):
	"""Acknowledges the interaction unless that's already been done (every command is
	acknowledged as soon as it arrives; see AdamaTree.interaction_check)."""
	if not interaction.response.is_done():
		await interaction.response.defer(ephemeral=ephemeral, **kwargs)


async def refuse(interaction: discord.Interaction, text: str) -> None:
	"""Turns an interaction away. While the user is still typing (autocomplete) Discord
	only accepts suggestions, so they get none; the reason is shown if they send it."""
	if interaction.type == discord.InteractionType.autocomplete:
		await interaction.response.autocomplete([])
	else:
		logger.info(describe_command(interaction, f"refused ({text})"))
		await reply(interaction, text, ephemeral=True)


class AdamaTree(app_commands.CommandTree):
	async def interaction_check(self, interaction: discord.Interaction) -> bool:
		command = interaction.command.name if interaction.command else None
		anywhere = command in ANYWHERE_COMMANDS
		if interaction.guild is None:
			if anywhere:
				await defer(interaction, ephemeral=False)
				return True
			await refuse(interaction, "ADAMA commands only work in a server.")
			return False
		if is_blind(interaction) and not anywhere:
			await refuse(interaction, "ADAMA doesn't take commands in this channel.")
			return False
		if (
			interaction.type == discord.InteractionType.application_command
			and targets_bot(interaction)
		):
			await refuse(interaction, "Bots can't be players or controllers.")
			return False
		bot = interaction.client
		if not isinstance(bot, AdamaBot):
			return True
		galaxy = bot.container.services.galaxy.get(interaction.guild.id)
		if not anywhere and not is_known_channel(galaxy, interaction.channel_id):
			await refuse(interaction, "ADAMA doesn't take commands in this channel.")
			return False
		if galaxy.state == STATE_ENDED and not anywhere:
			if command not in ENDED_COMMANDS:
				await refuse(
					interaction,
					"The game is over: only /status and /control work until a new game is set up.",
				)
				return False
		elif not is_gm(interaction.user, bot.config.roles):
			player = galaxy.player_by_user(interaction.user.id)
			if player is not None:
				reason = restricted_reason(
					player.dead, player.brigged, command
				) or destroyed_reason(galaxy, player, command)
				if reason is not None:
					await refuse(interaction, reason)
					return False
		# Answer Discord at once: a command waiting for the game lock (or slowed by
		# rate limits) would otherwise miss the 3-second deadline ("Unknown
		# interaction"). Whether the reply is private is decided now.
		if interaction.type == discord.InteractionType.application_command:
			await defer(
				interaction, ephemeral=not replies_publicly(galaxy, interaction)
			)
		return True

	async def on_error(
		self, interaction: discord.Interaction, error: app_commands.AppCommandError
	):
		original = getattr(error, "original", error)
		if isinstance(original, (UserError, GameError)):
			message = str(original)
			logger.info(describe_command(interaction, f"refused ({message})"))
		elif isinstance(error, app_commands.CheckFailure):
			message = str(error) or "You can't use this command here."
			logger.info(describe_command(interaction, f"refused ({message})"))
		else:
			logger.exception(describe_command(interaction, "crashed"), exc_info=error)
			message = (
				"Something went wrong running that command. The error has been logged."
			)
		try:
			await reply(interaction, message, ephemeral=True)
		except discord.HTTPException:
			logger.exception("Could not report an error to the user")


SHUTDOWN_ALERT = (
	"**ADAMA is shutting down.** Commands won't work until it has been "
	"restarted, so please don't send any until then. It should be back shortly."
)


def back_online_alert(galaxy: Galaxy, countdowns_cancelled: bool) -> str | None:
	"""After a restart during setup or a game (None otherwise: nobody was told it went
	down with a ping)."""
	if galaxy.state not in (STATE_INITIALIZING, STATE_IN_PROGRESS):
		return None
	text = "@everyone **ADAMA is back online.** Commands work again."
	if countdowns_cancelled:
		text += (
			" Shuttle launches and jumps that were counting down were cancelled: "
			"start them again."
		)
	return text


def shutdown_alert(galaxy: Galaxy) -> str | None:
	"""Pings everyone while a game is being set up or played (None otherwise: no
	message is sent, as there's no game to interrupt)."""
	if galaxy.state not in (STATE_INITIALIZING, STATE_IN_PROGRESS):
		return None
	return f"@everyone {SHUTDOWN_ALERT}"


class AdamaBot(commands.Bot):
	def __init__(
		self, config: GlobalConfig, intents=discord.Intents.default(), container=None
	):
		super().__init__(
			command_prefix=config.discord.PREFIX, intents=intents, tree_cls=AdamaTree
		)

		self.config = config
		self.epoch = discord.utils.utcnow()
		self.container = container if container is not None else Container()

	async def setup_hook(self):
		for ext in self.get_all_extensions():
			await self.load_extension(ext)

		for command in self.tree.get_commands():
			command.allowed_contexts = app_commands.AppCommandContext(
				guild=True, dm_channel=command.name in ANYWHERE_COMMANDS
			)
			hide_from_players(command)

		if self.config.discord.DEV_GUILD_IDS:
			for guild_id in self.config.discord.DEV_GUILD_IDS:
				guild = discord.Object(id=guild_id)
				self.tree.copy_global_to(guild=guild)
				synced = await self.tree.sync(guild=guild)
				logger.info("Synced %d commands to guild %s", len(synced), guild_id)
		else:
			synced = await self.tree.sync()
			logger.info("Synced %d commands globally", len(synced))

	async def on_ready(self):
		logger.info(f"Logged in as: {self.user}")

	async def on_app_command_completion(
		self, interaction: discord.Interaction, command
	):
		logger.info(describe_command(interaction, "done"))

	async def announce_shutdown(self) -> None:
		"""Posts in #control-broadcasts that the bot is going down, pinging everyone, in
		each server where a game is being set up or played."""
		everyone = discord.AllowedMentions(everyone=True)
		for guild in self.guilds:
			galaxy = self.container.services.galaxy.get(guild.id)
			text = shutdown_alert(galaxy)
			if text is None:
				continue
			channel_id = galaxy.discord.channels.get(ch.CONTROL_BROADCASTS)
			channel = guild.get_channel(channel_id) if channel_id else None
			if not isinstance(channel, discord.TextChannel):
				continue
			try:
				await channel.send(text, allowed_mentions=everyone)
			except discord.HTTPException:
				logger.warning("Couldn't post the shutdown alert in %s", guild.name)

	async def close(self):
		if self.is_ready() and not self.is_closed():
			try:
				await asyncio.wait_for(self.announce_shutdown(), timeout=15)
			except TimeoutError:
				logger.warning("Timed out posting the shutdown alerts")
		services = self.container.services
		fields = services.__dataclass_fields__
		for field in fields:
			service = getattr(services, field)
			service.close()

		logger.info("Closing down the bot...")
		await super().close()

	@staticmethod
	def get_all_extensions():
		"""Gets all cog extensions."""
		for file in _BOT_EXTENSION_DIRECTORY.glob("*"):
			# ignore non py files
			# ignore private files e.g. '_private.py'
			if not file.suffix == ".py" or file.name.startswith("_"):
				continue

			yield f"{_BOT_EXTENSION_MODULE}.{file.name[:-3]}"

	# add logging to base extension functions
	async def load_extension(self, name: str, *, package: str | None = None):
		"""Loads a cog extension."""
		try:
			start = discord.utils.utcnow()
			await super().load_extension(f"{name}", package=package)
			end = discord.utils.utcnow()
			logger.info(
				"Successfully loaded Cog: %s in %s",
				name,
				end - start,
			)
		except commands.ExtensionError as e:
			logger.info("Failed to load Cog %s", name)
			raise e

	async def unload_extension(self, name: str, *, package: str | None = None) -> None:
		"""Unloads a cog extension."""
		try:
			start = discord.utils.utcnow()
			await super().unload_extension(f"{name}", package=package)
			end = discord.utils.utcnow()
			logger.info(
				"Successfully unloaded Cog: %s in %s",
				name,
				end - start,
			)
		except commands.ExtensionError as e:
			logger.info("Failed to unload Cog %s", name)
			raise e

	async def reload_extension(self, name: str, *, package: str | None = None) -> None:
		"""Reloads a cog extension. Will roll back to the previous version if it fails to load."""
		try:
			start = discord.utils.utcnow()
			await super().reload_extension(f"{name}", package=package)
			end = discord.utils.utcnow()
			logger.info(
				"Successfully reloaded Cog: %s in %s",
				name,
				end - start,
			)
		except commands.ExtensionError as e:
			logger.info("Failed to reload Cog %s", name)
			raise e
