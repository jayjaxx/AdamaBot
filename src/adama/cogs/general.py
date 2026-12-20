import logging
from collections.abc import Set as AbstractSet
import random

import discord
from discord import app_commands
from discord.ext import commands

from adama import channels as ch
from adama import discord_ops as ops
from adama.bot import AdamaBot, defer, reply
from adama.cogs._shared import (
	OFFICES,
	choices,
	command_offices,
	ship_for_channel,
	ship_for_pregame,
)
from adama.models.galaxy import STATE_INITIALIZING, Galaxy
from adama.models.player import Player
from adama.models.ship import Ship
from adama.models.station import Station
from adama.names import plain_name, with_names
from adama.perms import UserError, is_gm
from adama.rules.players import player_coordinates
from adama.status import (
	bridge_status,
	brig_status,
	fleet_list,
	hangar_status,
	location_name,
	pda_status,
	start_of_turn_mark,
	station_details,
)

logger = logging.getLogger()

GM = {"gm": True}

HELP_PLAYERS = "players"
HELP_CONTROL = "control"
HELP_ALL = "all"
HELP_CHOICES = [
	app_commands.Choice(name="players (default)", value=HELP_PLAYERS),
	app_commands.Choice(name="control", value=HELP_CONTROL),
	*(
		app_commands.Choice(name=f"{header} only", value=office)
		for office, (header, _) in OFFICES.items()
	),
	app_commands.Choice(name="all, by section", value=HELP_ALL),
]


def stations_matching(ship: Ship, wanted: str) -> list[Station]:
	"""The ship's station with this ID (alone or as suggested, "0126 Jump Drive"), or
	every one with this name, or failing that with this in its name (in any case)."""
	wanted = wanted.strip()
	first = wanted.split(maxsplit=1)[0] if wanted else ""
	if first in ship.stations:
		return [ship.stations[first]]
	folded = wanted.casefold()
	stations = ship.stations.values()
	found = [s for s in stations if s.name.casefold() == folded]
	if not found and folded:
		found = [s for s in stations if folded in s.name.casefold()]
	if not found:
		raise UserError(f'The {ship.name} has no station "{wanted}".')
	return found


# /control's option for pinging every controller.
ALL_CONTROLLERS = "all"


class GeneralCommands(commands.Cog):
	def __init__(self, bot: AdamaBot):
		self.bot = bot
		self.container = bot.container
		self.galaxies = bot.container.services.galaxy
		self.roles = bot.config.roles

	def galaxy(self, interaction: discord.Interaction) -> Galaxy:
		assert interaction.guild is not None
		return self.galaxies.get(interaction.guild.id)

	@app_commands.command(name="ping", description="Say hello to the bot!")
	async def ping(self, interaction: discord.Interaction):
		await reply(interaction, f"Hello, {interaction.user.mention}!", ephemeral=True)

	@app_commands.command(name="roll", description="Roll 1d6")
	async def roll(self, interaction: discord.Interaction):
		result = 6 if interaction.user.name == "brickbat" else random.randint(1, 6)
		await reply(
			interaction,
			f"{interaction.user.mention} rolled a **{result}**.",
		)

	async def status_station_autocomplete(
		self, interaction: discord.Interaction, current: str
	):
		galaxy = self.galaxy(interaction)
		ship = ship_for_pregame(galaxy, interaction.channel_id)
		if ship is None:
			found = ship_for_channel(galaxy, interaction.channel_id)
			if found is None or found[1] != ch.SHIP_BRIDGE:
				return []
			ship = found[0]
		return choices(
			[(f"{s.id} {s.name}", s.id) for s in ship.stations.values()], current
		)

	@app_commands.command(
		name="status",
		description="Show your ship (hangar, bridge, pregame), one station (bridge, pregame), the brig or you (PDA)",
	)
	@app_commands.describe(
		station="On a bridge or pregame channel: one station, what it does and its damage effect"
	)
	@app_commands.autocomplete(station=status_station_autocomplete)
	async def status(
		self, interaction: discord.Interaction, station: str | None = None
	):
		galaxy = self.galaxy(interaction)
		user = interaction.user
		gm = is_gm(user, self.roles)
		player = galaxy.player_by_user(user.id)

		pda_owner = next(
			(
				owner
				for owner, channel in galaxy.discord.pdas.items()
				if channel == interaction.channel_id
			),
			None,
		)
		# A ship's pregame channel shows the bridge status.
		pregame = ship_for_pregame(galaxy, interaction.channel_id)
		found = (
			(pregame, ch.SHIP_BRIDGE)
			if pregame is not None
			else ship_for_channel(galaxy, interaction.channel_id)
		)
		if station is not None and (found is None or found[1] != ch.SHIP_BRIDGE):
			raise UserError(
				"Check a station from its ship's bridge channel (or pregame channel)."
			)

		if pda_owner is not None:
			if pda_owner != user.id and not gm:
				raise UserError("This isn't your PDA.")
			owner = galaxy.player_by_user(pda_owner)
			if owner is None:
				await reply(
					interaction,
					"No character yet: players are created when the game starts.",
					ephemeral=True,
				)
			else:
				await reply(interaction, pda_status(galaxy, owner), ephemeral=True)
			return

		if interaction.channel_id == galaxy.discord.channels.get(ch.BRIG):
			# Only prisoners, people aboard the brig ship and control can see #brig.
			await reply(interaction, brig_status(galaxy), ephemeral=True)
			return

		if found is None:
			raise UserError(
				"Run /status in a ship's hangar or bridge (or its pregame channel before "
				"the game), the brig, or your PDA."
			)
		ship, kind = found
		# Before the game there are no players to check: the pregame channel is only
		# open to people with the ship's crew role.
		planning = pregame is not None and galaxy.state == STATE_INITIALIZING
		if not gm and not planning:
			if player is None:
				raise UserError(
					"You have no character yet: ask control to add you to the game."
					if galaxy.started
					else "The game hasn't started yet."
				)
			if player.location != ship.id:
				raise UserError(f"You aren't aboard the {ship.name}.")
			if kind == ch.SHIP_BRIDGE and ship.id not in player.crew_affiliations:
				raise UserError(
					f"Only crew of the {ship.name} can check the bridge status."
				)
		if station is not None:
			text = "\n".join(
				station_details(s, start_of_turn_mark(galaxy, s))
				for s in stations_matching(ship, station)
			)
			await reply(interaction, text, ephemeral=True)
			return
		# Only the person who asked sees it, so the status doesn't bury the channel's
		# conversation.
		text = (
			bridge_status(galaxy, ship)
			if kind == ch.SHIP_BRIDGE
			else hangar_status(galaxy, ship)
		)
		await reply(interaction, text, ephemeral=True)

	@app_commands.command(
		name="fleet", description="List the ships at your coordinates"
	)
	async def fleet(self, interaction: discord.Interaction):
		galaxy = self.galaxy(interaction)
		player = galaxy.player_by_user(interaction.user.id)
		ship_id = None
		if player is not None:
			# In combat, where they're fighting (their origin ship may have jumped away).
			coords = player_coordinates(galaxy, player)
			if coords is None:
				raise UserError("You aren't anywhere yet.")
			await reply(interaction, fleet_list(galaxy, coords), ephemeral=True)
			return
		elif is_gm(interaction.user, self.roles):
			found = ship_for_channel(galaxy, interaction.channel_id)
			if found is None:
				# Control outside a ship channel sees every set of coordinates.
				lists = [fleet_list(galaxy, c) for c in sorted(galaxy.coordinates)]
				await reply(
					interaction,
					"\n\n".join(lists) or "No ships are loaded.",
					ephemeral=True,
				)
				return
			ship_id = found[0].id
		if not ship_id or ship_id not in galaxy.ships:
			raise UserError("You aren't anywhere yet.")
		await reply(
			interaction,
			fleet_list(galaxy, galaxy.ships[ship_id].coordinates),
			ephemeral=True,
		)

	async def controller_autocomplete(
		self, interaction: discord.Interaction, current: str
	):
		"""Every controller ("all"), then the members who hold the control role."""
		guild = interaction.guild
		assert guild is not None
		control = ops.get_control_role(guild, self.roles)
		members = (
			sorted(control.members, key=lambda m: m.display_name.casefold())
			if control
			else []
		)
		return choices(
			[("All controllers", ALL_CONTROLLERS)]
			+ [(m.display_name, str(m.id)) for m in members],
			current,
		)

	@app_commands.command(
		name="control",
		description="Summon one controller, or all of them, optionally with a message",
	)
	@app_commands.describe(
		controller='The controller to ping, or "All controllers"',
		message="What you need",
	)
	@app_commands.autocomplete(controller=controller_autocomplete)
	async def control(
		self,
		interaction: discord.Interaction,
		controller: str,
		message: str | None = None,
	):
		guild = interaction.guild
		assert guild is not None
		galaxy = self.galaxy(interaction)
		chat = ops.get_text(guild, galaxy, ch.CONTROL_CALLS)
		control = ops.get_control_role(guild, self.roles)
		picked: discord.Member | None = None
		if not controller.strip():
			raise UserError('Pick a controller, or "All controllers", from the list.')
		if controller.strip().casefold() != ALL_CONTROLLERS:
			member = (
				guild.get_member(int(controller.strip()))
				if controller.strip().isdigit()
				else None
			)
			if member is None or control is None or control not in member.roles:
				raise UserError("Pick a controller from the list.")
			picked = member
		player = galaxy.player_by_user(interaction.user.id)
		where = f" ({location_name(galaxy, player)})" if player is not None else ""
		channel = interaction.channel
		link = getattr(channel, "mention", "a DM")
		if picked is not None:
			ping = picked.mention
			whom = picked.mention
			allowed = discord.AllowedMentions(
				roles=False, users=[picked], everyone=False
			)
		else:
			ping = control.mention if control else "Control"
			whom = "control"
			allowed = discord.AllowedMentions(
				roles=[control] if control else False, users=False, everyone=False
			)
		text = f"{ping}: {interaction.user.mention}{where} summons {whom} from {link}"
		if message:
			text += f":\n> {message}"
		own_pda = galaxy.discord.pdas.get(interaction.user.id)
		await ops.send_call(
			chat,
			galaxy,
			text,
			allowed_mentions=allowed,
			pinged=picked.id if picked else None,
		)
		if isinstance(channel, discord.TextChannel) and channel.id == own_pda:
			# The reply is only shown once, so leave them a copy of what they asked.
			copy = f"You summoned {plain_name(picked) if picked else 'control'}"
			copy += f":\n> {with_names(guild, message)}" if message else "."
			try:
				await ops.send_long(channel, copy)
			except discord.HTTPException:
				logger.warning("Couldn't copy a summons to #%s", channel.name)
		done = (
			f"{picked.display_name} has been summoned."
			if picked is not None
			else "Control has been summoned."
		)
		await reply(interaction, done, ephemeral=True)

	def _lines(
		self, *, gm: bool, office: str | None = None, groups: bool = False
	) -> list[str]:
		"""One line per command: control commands (gm), or player commands of one office
		(None for the commands every player has). Control's command groups (/card,
		/ship, ...) are listed only with `groups`, and only they are."""
		lines: list[str] = []
		for c in sorted(self.bot.tree.get_commands(), key=lambda c: c.name):
			if bool(c.extras.get("gm")) != gm:
				continue
			if gm and isinstance(c, app_commands.Group) != groups:
				continue
			# A group (e.g. /station) lists each of its subcommands.
			listed = c.commands if isinstance(c, app_commands.Group) else [c]
			for s in listed:
				if not gm and (
					office not in command_offices(s.extras)
					if office is not None
					else command_offices(s.extras)
				):
					continue
				where = s.extras.get("where")
				tag = f" *({where})*" if where else ""
				description = getattr(s, "description", "")
				if office is not None:
					# "President: ..." or "President or Press: ..." under its header.
					label, sep, rest = description.partition(": ")
					if sep and OFFICES[office][0] in label:
						description = rest
				lines.append(f"`/{s.qualified_name}`{tag} {description}")
		return lines

	def offices_held(
		self, player: Player | None, member: discord.Member | discord.User
	) -> set[str]:
		"""Offices from the character's flags or, as before /startgame or if the role
		was given by hand, from the member's Discord roles."""
		role_names = {r.name for r in getattr(member, "roles", [])}
		role_of = {
			"president": self.roles.PRESIDENT,
			"first_responder": self.roles.FIRST_RESPONDER,
			"press": self.roles.PRESS,
		}
		return {
			office
			for office, (_, holds) in OFFICES.items()
			if (player is not None and holds(player)) or role_of[office] in role_names
		}

	def command_list(self, which: str, held: AbstractSet[str] = frozenset()) -> str:
		"""The /help text. `which` is a HELP_LISTS value; the player list adds the
		offices in `held`. Each office and control get their own header."""
		sections: list[tuple[str, list[str]]] = []
		if which in (HELP_PLAYERS, HELP_ALL):
			sections.append(("ADAMA commands", self._lines(gm=False)))
		for office, (header, _) in OFFICES.items():
			if (which == HELP_PLAYERS and office in held) or which in (
				office,
				HELP_ALL,
			):
				sections.append(
					(f"{header} commands", self._lines(gm=False, office=office))
				)
		if which in (HELP_CONTROL, HELP_ALL):
			sections.append(("Control commands", self._lines(gm=True)))
			sections.append(
				("Control editing commands", self._lines(gm=True, groups=True))
			)
		return "\n\n".join(
			"\n".join([f"**{header}**", *lines]) for header, lines in sections
		)

	@app_commands.command(name="help", description="List the commands you can use")
	@app_commands.rename(which="list")
	@app_commands.describe(
		which="Which list to show (players by default): your office's, or any for control"
	)
	@app_commands.choices(which=HELP_CHOICES)
	async def help(self, interaction: discord.Interaction, which: str = HELP_PLAYERS):
		guild = interaction.guild
		assert guild is not None
		galaxy = self.galaxy(interaction)
		player = galaxy.player_by_user(interaction.user.id)
		held = self.offices_held(player, interaction.user)
		# Office holders may pick their own office's list; control may pick any.
		if (
			which != HELP_PLAYERS
			and which not in held
			and not is_gm(interaction.user, self.roles)
		):
			raise UserError(
				"You can only pick the list of an office you hold. Control can pick any."
			)
		text = self.command_list(which, held)
		# The full list is several messages: answer Discord before sending them.
		await defer(interaction, ephemeral=True)
		# Always a DM, even for players with a PDA.
		try:
			await ops.send_long(interaction.user, text)
		except discord.HTTPException:  # DMs closed, or too many opened at once
			await reply(interaction, text, ephemeral=True)
			return
		await reply(interaction, "Sent you the command list in a DM.", ephemeral=True)

	@app_commands.command(
		name="shutdown",
		description="Shut the bot down (bot owner only: it stops ADAMA in every server)",
		extras=GM,
	)
	async def shutdown(self, interaction: discord.Interaction):
		if not await self.bot.is_owner(interaction.user):
			raise UserError("Only the bot's owner can shut it down.")
		logger.info("Shutdown requested by %s", interaction.user.name)
		await reply(
			interaction,
			"Shutting down. Game state is saved after every command.",
			ephemeral=True,
		)
		# Wait for any command still changing a game, so nothing is cut off mid-save.
		for guild in self.bot.guilds:
			async with self.galaxies.lock(guild.id):
				pass
		await self.bot.close()


async def setup(bot: AdamaBot):
	cog = GeneralCommands(bot)
	await bot.add_cog(cog)
