import io
import logging

import discord
from discord import app_commands
from discord.ext import commands

from adama import channels as ch
from adama import discord_ops as ops
from adama.constants import DEFAULT_SHIPS_DIR
from adama.bot import AdamaBot, back_online_alert, defer, reply
from adama.models.galaxy import (
	STATE_ENDED,
	STATE_IDLE,
	STATE_IN_PROGRESS,
	STATE_INITIALIZING,
	Galaxy,
)
from adama.models.ship import Ship
from adama.names import plain_name
from adama.perms import UserError, control_only, game_starter_only, is_gm
from adama.rules.combat import end_lockdown
from adama.rules.shuttles import drop_stale_countdowns
from adama.rules.players import LobbyMember, start_game
from adama.shipfiles import ShipFile, validate_ship_files
from adama.status import location_name, round_record, ship_summary

logger = logging.getLogger()

JOIN_EMOJI = ops.JOIN_EMOJI
# Discord allows at most 10 attachments per message.
MAX_FILES = 10
GM = {"gm": True}

Attachment = discord.Attachment | None


async def read_files(attachments: list[Attachment]) -> list[ShipFile]:
	return [ShipFile(a.filename, await a.read()) for a in attachments if a is not None]


def default_ship_files() -> list[ShipFile]:
	"""The ship files in shipdefs/, used when /startinitialization has no attachments."""
	return [
		ShipFile(path.name, path.read_bytes())
		for path in sorted(DEFAULT_SHIPS_DIR.glob("*.json"))
	]


def problems_text(problems: list[str]) -> str:
	return "These ship files have problems, so nothing was loaded:\n" + "\n".join(
		f"- {problem}" for problem in problems
	)


MAX_ATTACHMENTS = 10


def file_copies(files: list[ShipFile]) -> list[discord.File]:
	return [discord.File(io.BytesIO(f.content), filename=f.filename) for f in files]


def _opened(failed: list[str]) -> str:
	if not failed:
		return "Every channel is open to everyone."
	listed = ", ".join(f"#{name}" for name in failed)
	return (
		f"Discord wouldn't open {listed} (it may be having problems): run /endgame "
		"again to retry."
	)


class GameCommands(commands.Cog):
	def __init__(self, bot: AdamaBot):
		self.bot = bot
		self.container = bot.container
		self.galaxies = bot.container.services.galaxy
		self.roles = bot.config.roles
		# Servers told the bot is back since this start-up.
		self.back_online_sent: set[int] = set()

	def galaxy(self, interaction: discord.Interaction) -> Galaxy:
		assert interaction.guild is not None
		return self.galaxies.get(interaction.guild.id)

	async def ship_autocomplete(self, interaction: discord.Interaction, current: str):
		galaxy = self.galaxy(interaction)
		return [
			app_commands.Choice(name=ship.name, value=ship.name)
			for ship in galaxy.ships.values()
			if current.casefold() in ship.name.casefold()
		][:25]

	async def load_ships(
		self,
		guild: discord.Guild,
		galaxy: Galaxy,
		ships: list[Ship],
		files: list[ShipFile],
		*,
		adopt_pregame: bool = True,
	) -> None:
		"""Adds validated ships with their channels, then reports to #control-setup."""
		control = ops.get_control_role(guild, self.roles)
		if control is None:
			control = await ops.ensure_server(guild, galaxy, self.roles)
		if not galaxy.started and not galaxy.discord.keep_roles:
			await ops.strip_crew_roles(guild, ships)
		reused: list[str] = []
		for ship in ships:
			galaxy.add_ship(ship)
			pregame = await ops.create_ship_channels(
				guild, galaxy, ship, control, adopt_pregame=adopt_pregame
			)
			if pregame is not None:
				reused.append(pregame.mention)
			# Save as we go, so a failure part-way still remembers the channels made.
			self.galaxies.save(galaxy)
		await ops.place_council_and_brig(guild, galaxy)

		setup = ops.get_text(guild, galaxy, ch.CONTROL_SETUP)
		# Discord allows at most 10 attachments per message (the default fleet has 11).
		for start in range(0, len(files), MAX_ATTACHMENTS):
			await setup.send(
				"Ship files loaded:" if start == 0 else "More ship files loaded:",
				files=file_copies(files[start : start + MAX_ATTACHMENTS]),
			)
		lines = [ship_summary(ship) for ship in ships]
		lines.append(
			"Load more ships with /loadship (Discord allows at most 10 attachments per message)."
		)
		if galaxy.council_chambers_ship is None:
			lines.append(
				"No ship has a Council Chamber station yet, so there are no council chambers."
			)
		if galaxy.brig_ship is None:
			lines.append("No ship has a Brig station yet, so there is no brig.")
		if reused:
			lines.append(f"Existing pregame channels now in use: {', '.join(reused)}.")
		await ops.send_long(setup, "\n".join(lines))
		if galaxy.started:
			await ops.update_fleet_status(guild, galaxy)

	async def admit_role_holders(
		self, guild: discord.Guild, galaxy: Galaxy, role_names: list[str]
	) -> None:
		"""keep_roles: puts everyone with these roles in the lobby and reports to
		#control-setup."""
		lines = await ops.admit_role_holders(guild, galaxy, role_names)
		self.galaxies.save(galaxy)
		await ops.send_long(
			ops.get_text(guild, galaxy, ch.CONTROL_SETUP),
			"\n".join(
				["Existing roles kept, and their holders put in the lobby:", *lines]
			),
		)

	@app_commands.command(
		name="startinitialization",
		description="Start setting up a new game (pregame lobby + ships)",
		extras=GM,
	)
	@app_commands.describe(
		player_limit="How many players (not counting control) can enter the lobby",
		keep_roles="True: keep crew, office and control roles, pregame channels and #control-chat",
		safemode="True: archive channels used in the last 48 hours (admins only) instead of "
		"deleting them",
		file1="Ship JSON files. Attach none to load the default fleet from shipdefs/",
	)
	@game_starter_only()
	async def startinitialization(
		self,
		interaction: discord.Interaction,
		player_limit: app_commands.Range[int, 0, 99],
		keep_roles: bool = False,
		safemode: bool = False,
		file1: Attachment = None,
		file2: Attachment = None,
		file3: Attachment = None,
		file4: Attachment = None,
		file5: Attachment = None,
		file6: Attachment = None,
		file7: Attachment = None,
		file8: Attachment = None,
		file9: Attachment = None,
		file10: Attachment = None,
	):
		guild = interaction.guild
		assert guild is not None
		attachments = [
			file1,
			file2,
			file3,
			file4,
			file5,
			file6,
			file7,
			file8,
			file9,
			file10,
		]
		async with self.galaxies.lock(guild.id):
			galaxy = self.galaxies.get(guild.id)
			if galaxy.state not in (STATE_IDLE, STATE_ENDED):
				raise UserError(
					"A game is already being initialized or in progress. Run /endgame first."
				)
			if getattr(interaction.channel, "name", None) != "starting-games":
				raise UserError("Run /startinitialization in #starting-games.")
			ops.check_bot_permissions(guild)

			files = await read_files(attachments) or default_ship_files()
			ships, problems = validate_ship_files(files, Galaxy(guild.id))
			if problems:
				raise UserError(problems_text(problems))
			if safemode:
				ops.check_archive_room(guild, ships)

			await defer(interaction, ephemeral=True, thinking=True)
			control = await ops.ensure_server(guild, galaxy, self.roles)
			archive = ops.Archive(guild) if safemode else None
			try:
				await ops.reset_server(
					guild, galaxy, self.roles, keep_roles=keep_roles, archive=archive
				)
			finally:
				# If it fails part-way, the channels already gone stay forgotten.
				self.galaxies.save(galaxy)
			assert isinstance(interaction.user, discord.Member)
			await ops.reset_control(
				control, keep=interaction.user, keep_others=keep_roles
			)
			spare_chats: list[discord.TextChannel] = []
			if keep_roles:
				for key in ch.REUSED_CHATS:
					spare_chats += await ops.adopt_chat(guild, galaxy, control, key)

			new = Galaxy(guild.id, state=STATE_INITIALIZING, player_limit=player_limit)
			new.discord.channels = galaxy.discord.channels
			new.discord.keep_roles = keep_roles
			new.discord.renamed_crew_roles = galaxy.discord.renamed_crew_roles
			self.galaxies.save(new)
			setup = ops.get_text(guild, new, ch.CONTROL_SETUP)
			if archive is not None:
				await ops.send_long(
					setup,
					f"Safe mode: {len(archive.archived)} channels used in the last 48 "
					f"hours were moved to {ch.ARCHIVE_CATEGORY}, which only the server's "
					"admins can see."
					+ "".join(f"\n- {name}" for name in archive.archived),
				)
			if ships:
				await self.load_ships(
					guild, new, ships, files, adopt_pregame=keep_roles
				)
			else:
				await setup.send("No ships loaded yet. Add them with /loadship.")
			unused = [*spare_chats, *ops.stray_ship_pregames(guild, new)]
			if unused:
				await ops.send_long(
					setup,
					"These existing channels aren't in use and were left as they are: "
					f"{', '.join(c.mention for c in unused)}. "
					+ (
						"They match no ship in this game, or are a second channel for "
						"the same thing."
						if keep_roles
						else "Pregame channels the bot didn't make are only used from the "
						"start with keep_roles."
					)
					+ " A ship's pregame channel is picked up if that ship is added "
					"before /startgame.",
				)

			starting = ops.get_text(guild, new, ch.STARTING_GAMES)
			message = await starting.send(
				f"A game of **Den of Wolves** is starting! React with {JOIN_EMOJI} to join the pregame lobby."
			)
			await message.add_reaction(JOIN_EMOJI)
			new.discord.start_message_id = message.id
			self.galaxies.save(new)
			if keep_roles:
				await self.admit_role_holders(
					guild,
					new,
					[
						*(ch.crew_role_name(ship.name) for ship in ships),
						*ops.office_role_names(self.roles),
					],
				)
		await reply(
			interaction,
			f"Initialization started with a player limit of {player_limit} and {len(ships)} ships. "
			"See #control-setup.",
			ephemeral=True,
		)

	@app_commands.command(
		name="loadship",
		description="Add ships from ship JSON files, while setting up or during a game",
		extras=GM,
	)
	@control_only()
	async def loadship(
		self,
		interaction: discord.Interaction,
		file1: discord.Attachment,
		file2: Attachment = None,
		file3: Attachment = None,
		file4: Attachment = None,
		file5: Attachment = None,
		file6: Attachment = None,
		file7: Attachment = None,
		file8: Attachment = None,
		file9: Attachment = None,
		file10: Attachment = None,
	):
		guild = interaction.guild
		assert guild is not None
		attachments = [
			file1,
			file2,
			file3,
			file4,
			file5,
			file6,
			file7,
			file8,
			file9,
			file10,
		]
		async with self.galaxies.lock(guild.id):
			galaxy = self.galaxies.get(guild.id)
			if galaxy.state in (STATE_IDLE, STATE_ENDED):
				raise UserError("No game is being initialized or in progress.")
			files = await read_files(attachments)
			ships, problems = validate_ship_files(files, galaxy)
			if problems:
				raise UserError(problems_text(problems))
			await defer(interaction, ephemeral=True, thinking=True)
			await self.load_ships(guild, galaxy, ships, files)
			self.galaxies.save(galaxy)
			if galaxy.discord.keep_roles and not galaxy.started:
				await self.admit_role_holders(
					guild, galaxy, [ch.crew_role_name(ship.name) for ship in ships]
				)
		await reply(
			interaction, f"Loaded {', '.join(s.name for s in ships)}.", ephemeral=True
		)

	@app_commands.command(
		name="unloadship",
		description="Remove a ship loaded by mistake (initialization only)",
		extras=GM,
	)
	@app_commands.autocomplete(ship_name=ship_autocomplete)
	@control_only()
	async def unloadship(self, interaction: discord.Interaction, ship_name: str):
		guild = interaction.guild
		assert guild is not None
		async with self.galaxies.lock(guild.id):
			galaxy = self.galaxies.get(guild.id)
			if galaxy.state != STATE_INITIALIZING:
				raise UserError(
					"Ships can only be unloaded during initialization. Use /destroyship instead."
				)
			ship = galaxy.ship_by_name(ship_name)
			if ship is None:
				raise UserError(f'There is no ship named "{ship_name}".')
			foreign = ship.foreign_ids()
			if foreign:
				raise UserError(
					f"The {ship.name} holds things from other ships "
					f"({', '.join(f'`{id}`' for id in foreign)}): move them off it first, "
					"or they would be unloaded with it."
				)
			await defer(interaction, ephemeral=True, thinking=True)
			galaxy.remove_ship(ship.id)
			await ops.place_council_and_brig(guild, galaxy)
			# Reloading the ship picks these up again. An unused channel isn't worth keeping.
			pregame = ops.ship_channel(guild, galaxy, ship.id, ch.SHIP_PREGAME)
			kept = (
				isinstance(pregame, discord.TextChannel)
				and pregame.last_message_id is not None
			)
			await ops.delete_ship_channels(
				guild,
				galaxy,
				ship.id,
				delete_role=not galaxy.discord.keep_roles,
				keep_pregame=kept,
			)
			self.galaxies.save(galaxy)
			setup = ops.get_text(guild, galaxy, ch.CONTROL_SETUP)
			await setup.send(
				f"Unloaded **{ship.name}** `{ship.id}`. Its IDs are free to load again."
				+ (
					f" {pregame.mention} was kept: it's used again if the ship is reloaded."
					if kept and pregame is not None
					else ""
				)
			)
		await reply(interaction, f"Unloaded {ship.name}.", ephemeral=True)

	@app_commands.command(
		name="playerlimit",
		description="Change the pregame lobby's player limit",
		extras=GM,
	)
	@control_only()
	async def playerlimit(
		self, interaction: discord.Interaction, num: app_commands.Range[int, 0, 99]
	):
		guild = interaction.guild
		assert guild is not None
		async with self.galaxies.lock(guild.id):
			galaxy = self.galaxies.get(guild.id)
			if galaxy.state != STATE_INITIALIZING:
				await reply(
					interaction,
					"The player limit only has an effect during initialization.",
					ephemeral=True,
				)
				return
			galaxy.player_limit = num
			await defer(interaction, ephemeral=True)
			# Raising the limit admits people from the queue; lowering it boots nobody.
			await ops.fill_lobby(guild, galaxy, self.roles)
			self.galaxies.save(galaxy)
			waiting = len(galaxy.discord.queue)
		await reply(
			interaction,
			f"Player limit set to {num}. {waiting} still queued.",
			ephemeral=True,
		)

	@app_commands.command(
		name="gm",
		description="Become or request control, or (as control) make someone a controller",
	)
	@app_commands.describe(user="Control only: the user to make a controller")
	async def gm(
		self, interaction: discord.Interaction, user: discord.Member | None = None
	):
		guild = interaction.guild
		assert guild is not None and isinstance(interaction.user, discord.Member)
		control = ops.get_control_role(guild, self.roles)
		if control is None:
			control = await guild.create_role(
				name=self.roles.CONTROL, reason="ADAMA control role"
			)
		await ops.grant_gm_commands(control)

		if user is not None:
			if not is_gm(interaction.user, self.roles):
				raise UserError(
					"Only control can make someone else a controller. To ask to become "
					"control yourself, run /gm without a user."
				)
			if is_gm(user, self.roles):
				raise UserError(f"{user.mention} is already a controller.")
			await user.add_roles(control, reason=f"/gm by {interaction.user}")
			await reply(
				interaction, f"{user.mention} is now a controller.", ephemeral=True
			)
			return

		if is_gm(interaction.user, self.roles):
			raise UserError("You are already a controller.")
		if not control.members:
			await interaction.user.add_roles(control, reason="/gm: first controller")
			await reply(
				interaction,
				"There was no control, so you are now the first controller.",
				ephemeral=True,
			)
			return
		galaxy = self.galaxy(interaction)
		chat = ops.get_text(guild, galaxy, ch.CONTROL_CALLS)
		await ops.send_call(
			chat,
			galaxy,
			f"{interaction.user.mention} asks to become a controller. Approve with "
			f"`/gm user:@{interaction.user.name}`."
			+ ops.channel_link(interaction.channel),
		)
		await reply(
			interaction, "Your request has been sent to control.", ephemeral=True
		)

	@app_commands.command(
		name="ungm", description="Remove someone's control role", extras=GM
	)
	@app_commands.describe(user="The controller to remove")
	@control_only()
	async def ungm(self, interaction: discord.Interaction, user: discord.Member):
		guild = interaction.guild
		assert guild is not None
		control = ops.get_control_role(guild, self.roles)
		if control is None or control not in user.roles:
			raise UserError(f"{user.mention} isn't a controller.")
		await user.remove_roles(control, reason=f"/ungm by {interaction.user}")
		await defer(interaction, ephemeral=True)
		# Not while /updatepermissions is working from who is watching now.
		async with self.galaxies.lock(guild.id):
			await ops.stop_watching(guild, self.galaxy(interaction), user)
		await reply(
			interaction, f"{user.mention} is no longer a controller.", ephemeral=True
		)

	@app_commands.command(
		name="startgame",
		description="Start the game: create players from the lobby's roles",
		extras=GM,
	)
	@control_only()
	async def startgame(self, interaction: discord.Interaction):
		guild = interaction.guild
		assert guild is not None
		async with self.galaxies.lock(guild.id):
			galaxy = self.galaxies.get(guild.id)
			lobby = [
				LobbyMember(member.id, frozenset(role.name for role in member.roles))
				for user_id in galaxy.discord.admitted
				if (member := guild.get_member(user_id)) is not None and not member.bot
			]
			players, left_out, notices = start_game(galaxy, lobby, self.roles)
			await defer(interaction, ephemeral=True, thinking=True)
			for player in players:
				player.pda_channel_id = galaxy.discord.pdas.get(player.discord_user_id)
			for user_id in left_out:
				await ops.delete_pda(guild, galaxy, user_id)
			waiting = await ops.keep_lobby_open(guild, galaxy, players)
			await ops.set_role_permissions(guild, galaxy, self.roles)
			still_open = await ops.close_ship_pregame(guild, galaxy)
			self.galaxies.save(galaxy)
			for player in players:
				await ops.sync_player(guild, galaxy, player)
			await ops.post_notices(guild, galaxy, notices)
			if waiting:
				await self._lobby_call(
					guild,
					galaxy,
					"Still in the pregame lobby without a character: "
					+ ", ".join(f"<@{user}>" for user in waiting)
					+ ". Add them with /addplayer.",
				)
			await ops.update_fleet_status(guild, galaxy)
			self.galaxies.save(galaxy)
		await reply(
			interaction,
			f"The game has started with {len(players)} players. "
			f"{len(left_out)} lobby members had no game role and were left out."
			+ (
				f" Discord wouldn't take the crew roles off "
				f"{', '.join(f'#{n}' for n in still_open)}, so their crews can still "
				"post there and anyone who joins those crews can see them: remove the "
				"crew role from each channel's permissions by hand."
				if still_open
				else ""
			),
			ephemeral=True,
		)

	@app_commands.command(name="endgame", description="End the game", extras=GM)
	@control_only()
	async def endgame(self, interaction: discord.Interaction):
		guild = interaction.guild
		assert guild is not None
		async with self.galaxies.lock(guild.id):
			galaxy = self.galaxies.get(guild.id)
			if galaxy.state == STATE_IDLE:
				raise UserError("No game in progress.")
			await defer(interaction, ephemeral=True)
			if galaxy.state == STATE_ENDED:
				# Already over: finish opening any channels Discord refused last time.
				failed = await ops.open_to_everyone(guild, galaxy)
				await self.post_fleet_record(guild, galaxy)
				await reply(interaction, _opened(failed), ephemeral=True)
				return
			await ops.delete_start_message(guild, galaxy)
			galaxy.discord.queue.clear()
			if not galaxy.started:
				# Still being set up: there is nothing to open up or announce.
				galaxy.state = STATE_IDLE
				self.galaxies.save(galaxy)
				await reply(
					interaction,
					"Game setup cancelled. /startinitialization can be run again.",
					ephemeral=True,
				)
				return

			deleted: list[int] = []
			if any(c.locked_down for c in galaxy.coordinates.values()):
				deleted = end_lockdown(galaxy, None).deleted_channels
			galaxy.launches.clear()
			galaxy.jumps.clear()
			drop_stale_countdowns(galaxy)  # clears the launching and jumping flags
			# A turn with nothing in it just repeats the last /endturn's snapshot.
			if galaxy.turn_events or not galaxy.history:
				galaxy.history.append(
					round_record(
						galaxy,
						f"Turn {galaxy.turn_number} (unfinished: the game ended)",
					)
				)
				galaxy.turn_events.clear()
			galaxy.state = STATE_ENDED
			self.galaxies.save(galaxy)
			await ops.delete_channels(guild, deleted)
			failed = await ops.open_to_everyone(guild, galaxy)
			await ops.announce_everywhere(guild, galaxy, ops.GAME_OVER)
			ops.cancel_fleet_status_refresh(guild)
			await ops.refresh_fleet_status(guild, galaxy)
			await self.post_fleet_record(guild, galaxy)
		await reply(
			interaction,
			"The game has ended: only /status and /control work. "
			"/startinitialization can be run again. " + _opened(failed),
			ephemeral=True,
		)

	async def post_fleet_record(self, guild: discord.Guild, galaxy: Galaxy) -> None:
		"""Saves as it goes, so running /endgame again only posts what's missing."""
		ops.cancel_fleet_status_refresh(guild)
		try:
			await ops.post_fleet_record(guild, galaxy)
		finally:
			self.galaxies.save(galaxy)

	# Server preparation: the permanent channels (including #starting-games, where
	# /startinitialization is run) must exist before any game can start.

	async def prepare_server(self, guild: discord.Guild) -> None:
		if not guild.me.guild_permissions.administrator:
			logger.warning(
				"Not preparing %s: ADAMA needs Administrator there", guild.name
			)
			return
		async with self.galaxies.lock(guild.id):
			galaxy = self.galaxies.get(guild.id)
			await ops.ensure_server(guild, galaxy, self.roles)
			# Countdowns don't survive a restart: cancel any left half-done.
			stale = drop_stale_countdowns(galaxy)
			self.galaxies.save(galaxy)
			await ops.post_notices(guild, galaxy, stale)
			# Once per start-up (not on every reconnect): tell everyone it's back.
			if guild.id not in self.back_online_sent:
				self.back_online_sent.add(guild.id)
				await self.announce_back_online(guild, galaxy, bool(stale))
			await self.catch_up_lobby(guild, galaxy)

	async def announce_back_online(
		self, guild: discord.Guild, galaxy: Galaxy, cancelled: bool
	) -> None:
		text = back_online_alert(galaxy, cancelled)
		broadcasts = ops.get_channel(guild, galaxy, ch.CONTROL_BROADCASTS)
		if text is None or not isinstance(broadcasts, discord.TextChannel):
			return
		try:
			await broadcasts.send(
				text, allowed_mentions=discord.AllowedMentions(everyone=True)
			)
		except discord.HTTPException:
			logger.warning("Couldn't post the back-online alert in %s", guild.name)

	@commands.Cog.listener()
	async def on_guild_available(self, guild: discord.Guild):
		await self.prepare_server(guild)

	@commands.Cog.listener()
	async def on_guild_join(self, guild: discord.Guild):
		await self.prepare_server(guild)

	# Players leaving and rejoining the server mid-game. Their character stays put.

	@commands.Cog.listener()
	async def on_raw_member_remove(self, payload: discord.RawMemberRemoveEvent):
		guild = self.bot.get_guild(payload.guild_id)
		galaxy = self.galaxies.get(payload.guild_id)
		player = galaxy.player_by_user(payload.user.id) if galaxy.started else None
		if guild is None or player is None:
			return
		chat = ops.get_channel(guild, galaxy, ch.CONTROL_CALLS)
		if isinstance(chat, discord.TextChannel):
			await ops.send_call(
				chat,
				galaxy,
				f"{plain_name(payload.user)} ({payload.user.name}) left the "
				f"server. Their character stays at {location_name(galaxy, player)}; "
				"if they rejoin they get their roles and channels back."
				+ ops.channel_link(guild.get_channel(player.pda_channel_id or 0)),
			)

	@commands.Cog.listener()
	async def on_member_join(self, member: discord.Member):
		galaxy = self.galaxies.get(member.guild.id)
		player = galaxy.player_by_user(member.id) if galaxy.started else None
		if player is None:
			return
		async with self.galaxies.lock(member.guild.id):
			await ops.restore_player(member.guild, galaxy, player, self.roles)
		chat = ops.get_channel(member.guild, galaxy, ch.CONTROL_CALLS)
		if isinstance(chat, discord.TextChannel):
			await chat.send(
				f"{plain_name(member)} rejoined the server: their roles and channels have "
				f"been restored ({location_name(galaxy, player)}).",
				allowed_mentions=discord.AllowedMentions.none(),
			)

	# PDAs are named after their owner's nickname (or display name), kept up to date.

	@commands.Cog.listener()
	async def on_member_update(self, before: discord.Member, after: discord.Member):
		if before.display_name != after.display_name:
			galaxy = self.galaxies.get(after.guild.id)
			await ops.rename_pda(after.guild, galaxy, after)

	@commands.Cog.listener()
	async def on_user_update(self, before: discord.User, after: discord.User):
		"""A changed global display name shows in every server where the member has
		no server nickname."""
		if before.display_name == after.display_name and before.name == after.name:
			return
		for guild in self.bot.guilds:
			member = guild.get_member(after.id)
			if member is not None and member.nick is None:
				await ops.rename_pda(guild, self.galaxies.get(guild.id), member)

	# Pregame lobby: reacting to the message in #starting-games joins the queue.

	def _lobby_galaxy(
		self, payload: discord.RawReactionActionEvent
	) -> tuple[discord.Guild, Galaxy] | None:
		if (
			payload.guild_id is None
			or self.bot.user is None
			or payload.user_id == self.bot.user.id
		):
			return None
		if str(payload.emoji) != JOIN_EMOJI:
			return None
		galaxy = self.galaxies.get(payload.guild_id)
		guild = self.bot.get_guild(payload.guild_id)
		if guild is None or galaxy.state not in (STATE_INITIALIZING, STATE_IN_PROGRESS):
			return None
		if payload.message_id != galaxy.discord.start_message_id:
			return None
		return guild, galaxy

	@commands.Cog.listener()
	async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent):
		found = self._lobby_galaxy(payload)
		if found is None:
			return
		guild, galaxy = found
		member = payload.member or guild.get_member(payload.user_id)
		if member is None:
			return
		async with self.galaxies.lock(guild.id):
			await self._join_lobby(guild, galaxy, member)

	async def _join_lobby(
		self, guild: discord.Guild, galaxy: Galaxy, member: discord.Member
	) -> None:
		"""Someone reacted to the start message. Does nothing if they're already in."""
		lobby = galaxy.discord
		if member.id in lobby.admitted_by_role:
			# From now on their reaction counts, so taking it back leaves the lobby.
			lobby.admitted_by_role.remove(member.id)
			self.galaxies.save(galaxy)
		if member.id in lobby.queue or member.id in lobby.admitted:
			return
		if galaxy.started:
			# Mid-game: straight into the lobby (no PDA until /addplayer).
			if galaxy.player_by_user(member.id) is not None or is_gm(
				member, self.roles
			):
				return
			await ops.admit_to_lobby(guild, galaxy, member, pda=False)
			self.galaxies.save(galaxy)
			await self._lobby_call(
				guild,
				galaxy,
				f"{member.mention} joined the pregame lobby mid-game. Add them "
				"with /addplayer.",
			)
			return
		if is_gm(member, self.roles):
			await ops.admit_to_lobby(guild, galaxy, member)
		else:
			lobby.queue.append(member.id)
			await ops.fill_lobby(guild, galaxy, self.roles)
		self.galaxies.save(galaxy)

	async def catch_up_lobby(self, guild: discord.Guild, galaxy: Galaxy) -> None:
		"""Applies the reactions added and removed while the bot was offline, by comparing
		the start message's reactions with the lobby. The caller holds the lock."""
		if galaxy.state not in (STATE_INITIALIZING, STATE_IN_PROGRESS):
			return
		starting = ops.get_channel(guild, galaxy, ch.STARTING_GAMES)
		message_id = galaxy.discord.start_message_id
		if message_id is None or not isinstance(starting, discord.TextChannel):
			return
		try:
			message = await starting.fetch_message(message_id)
			reaction = next(
				(r for r in message.reactions if str(r.emoji) == JOIN_EMOJI), None
			)
			if reaction is None or not reaction.me:
				# Even the bot's own is gone: they were cleared, so nobody chose to leave.
				logger.warning("The lobby reactions in %s were cleared", guild.name)
				return
			reacted = [user.id async for user in reaction.users()]
			lobby = galaxy.discord
			# Leavers first, so their places go to people who were already queued.
			for user_id in [*lobby.queue, *lobby.admitted]:
				if user_id not in reacted and user_id not in lobby.admitted_by_role:
					await self._leave_lobby(guild, galaxy, user_id)
			for user_id in reacted:
				member = guild.get_member(user_id)
				if member is not None and not member.bot:
					await self._join_lobby(guild, galaxy, member)
		except discord.HTTPException:
			logger.exception("Couldn't catch up on the lobby in %s", guild.name)

	async def _lobby_call(
		self, guild: discord.Guild, galaxy: Galaxy, text: str
	) -> None:
		"""A claimable alert about people waiting in the pregame lobby."""
		chat = ops.get_channel(guild, galaxy, ch.CONTROL_CALLS)
		if not isinstance(chat, discord.TextChannel):
			return
		pregame = ops.get_channel(guild, galaxy, ch.PREGAME_CHAT)
		await ops.send_call(chat, galaxy, text + ops.channel_link(pregame))

	@commands.Cog.listener()
	async def on_raw_reaction_remove(self, payload: discord.RawReactionActionEvent):
		found = self._lobby_galaxy(payload)
		if found is None:
			return
		guild, galaxy = found
		async with self.galaxies.lock(guild.id):
			await self._leave_lobby(guild, galaxy, payload.user_id)

	async def _leave_lobby(
		self, guild: discord.Guild, galaxy: Galaxy, user_id: int
	) -> None:
		"""Someone took back their reaction to the start message."""
		member = guild.get_member(user_id)
		lobby = galaxy.discord
		if user_id in lobby.queue:
			lobby.queue.remove(user_id)
		elif user_id in lobby.admitted:
			if member is None:
				lobby.admitted.remove(user_id)
			else:
				await ops.remove_from_lobby(guild, galaxy, member)
				roles = [role.name for role in member.roles if not role.is_default()]
				if roles:
					chat = ops.get_channel(guild, galaxy, ch.CONTROL_CALLS)
					if isinstance(chat, discord.TextChannel):
						await chat.send(
							f"{plain_name(member)} has left the pregame lobby. Their roles: {', '.join(roles)}.",
							allowed_mentions=discord.AllowedMentions.none(),
						)
			await ops.fill_lobby(guild, galaxy, self.roles)
		self.galaxies.save(galaxy)


async def setup(bot: AdamaBot):
	cog = GameCommands(bot)
	await bot.add_cog(cog)
