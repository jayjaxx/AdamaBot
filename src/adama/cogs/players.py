import asyncio
import logging

import discord
from discord import app_commands
from discord.ext import commands

from adama import channels as ch
from adama import discord_ops as ops
from adama.bot import AdamaBot, defer, reply
from adama.cogs._shared import (
	WHERE_SHIP,
	WHERE_SHIP_OR_PDA,
	choices,
	player_of,
	ship_for_channel,
	ship_named,
)
from adama.models.galaxy import STATE_IN_PROGRESS, STATE_INITIALIZING, Galaxy
from adama.models.player import LOCATION_COMBAT, Player
from adama.names import plain_name
from adama.perms import UserError, control_only, is_gm
from adama.rules import players as rules
from adama.rules.players import combat_coordinates, current_ship

logger = logging.getLogger()

GM = {"gm": True}


def in_departure_channel(
	galaxy: Galaxy, player: Player, channel_id: int | None
) -> bool:
	"""Whether the command was run in the hangar or bridge of the player's ship, or (in
	combat) in their combat channel."""
	ship = current_ship(galaxy, player)
	if ship is None:
		return False
	if player.location == LOCATION_COMBAT:
		coords = galaxy.coordinates.get(combat_coordinates(galaxy, player) or "")
		return coords is not None and coords.combat_text_channel_id == channel_id
	created = galaxy.discord.ship_channels.get(ship.id, {})
	return channel_id is not None and channel_id in (
		created.get(ch.SHIP_HANGAR),
		created.get(ch.SHIP_BRIDGE),
	)


def permissions_report(result: ops.PermissionsUpdate) -> str:
	"""What /updatepermissions did, a line per person."""

	def lines(items: list[tuple[discord.Member, str]]) -> str:
		people: dict[int, tuple[str, list[str]]] = {}
		for member, what in items:
			people.setdefault(member.id, (plain_name(member), []))[1].append(what)
		return "\n".join(f"- {name}: {', '.join(all)}" for name, all in people.values())

	parts = []
	if result.changed:
		parts.append(f"Made {len(result.changed)} change(s):\n{lines(result.changed)}")
	if result.failed:
		parts.append(
			f"Discord refused {len(result.failed)} (run this again):\n"
			+ lines(result.failed)
		)
	return "\n".join(parts) or "Everyone checked already had the right permissions."


class PlayerCommands(commands.Cog):
	def __init__(self, bot: AdamaBot):
		self.bot = bot
		self.container = bot.container
		self.galaxies = bot.container.services.galaxy
		self.roles = bot.config.roles

	async def destination_autocomplete(
		self, interaction: discord.Interaction, current: str
	):
		assert interaction.guild is not None
		galaxy = self.galaxies.get(interaction.guild.id)
		names = [ship.name for ship in galaxy.ships.values() if not ship.destroyed] + [
			"combat"
		]
		return [
			app_commands.Choice(name=name, value=name)
			for name in names
			if current.casefold() in name.casefold()
		][:25]

	async def ship_autocomplete(self, interaction: discord.Interaction, current: str):
		assert interaction.guild is not None
		galaxy = self.galaxies.get(interaction.guild.id)
		return [
			app_commands.Choice(name=ship.name, value=ship.name)
			for ship in galaxy.ships.values()
			if current.casefold() in ship.name.casefold()
		][:25]

	@app_commands.command(
		name="travel",
		extras=WHERE_SHIP,
		description="Move to another ship at your coordinates (or into combat)",
	)
	@app_commands.autocomplete(destination=destination_autocomplete)
	async def travel(self, interaction: discord.Interaction, destination: str):
		guild = interaction.guild
		assert guild is not None
		async with self.galaxies.lock(guild.id):
			galaxy = self.galaxies.get(guild.id)
			player = player_of(galaxy, interaction.user)
			if not in_departure_channel(galaxy, player, interaction.channel_id):
				raise UserError(
					"Run /travel in the hangar or bridge of the ship you're aboard."
				)
			notices = rules.travel(galaxy, player, destination)
			await defer(interaction, ephemeral=True)
			self.galaxies.save(galaxy)
			await ops.post_notices(guild, galaxy, notices)
			await ops.sync_player(guild, galaxy, player, travelled=True)
		where = current_ship(galaxy, player)
		await reply(
			interaction,
			"You travel into combat."
			if player.location == LOCATION_COMBAT
			else f"You travel to the {where.name if where else '?'}.",
			ephemeral=True,
		)

	@app_commands.command(
		name="locate",
		description="Find which ship a player at your coordinates is on (control: anyone)",
	)
	async def locate(self, interaction: discord.Interaction, player: discord.Member):
		galaxy = self.galaxies.get(interaction.guild.id) if interaction.guild else None
		assert galaxy is not None
		target = player_of(galaxy, player)
		if is_gm(interaction.user, self.roles):
			text = rules.locate_for_control(galaxy, target)
		else:
			text = rules.locate(galaxy, player_of(galaxy, interaction.user), target)
		await reply(interaction, text, ephemeral=True)

	async def note_autocomplete(self, interaction: discord.Interaction, current: str):
		"""The players aboard ships at the user's coordinates (control: every living
		player)."""
		guild = interaction.guild
		assert guild is not None
		galaxy = self.galaxies.get(guild.id)
		sender = galaxy.player_by_user(interaction.user.id)
		if is_gm(interaction.user, self.roles):
			targets = [p for p in galaxy.players.values() if not p.dead]
		elif sender is None or sender.location in ("", LOCATION_COMBAT, "brig"):
			targets = []
		else:
			here = current_ship(galaxy, sender)
			ships = {s.id for s in galaxy.ships_at(here.coordinates)} if here else set()
			targets = [
				p
				for p in galaxy.players.values()
				if p.location in ships and p.id != sender.id and not p.dead
			]

		def name(p: Player) -> str:
			member = guild.get_member(p.discord_user_id)
			return member.display_name if member else f"player {p.id}"

		return choices([(name(p), p.id) for p in targets], current)

	@app_commands.command(
		name="note",
		extras=WHERE_SHIP_OR_PDA,
		description="Send a private note to a player aboard a ship at your coordinates (to their PDA)",
	)
	@app_commands.describe(
		player="A player aboard a ship at your coordinates",
		message="What the note says",
	)
	@app_commands.autocomplete(player=note_autocomplete)
	async def note(
		self,
		interaction: discord.Interaction,
		player: str,
		message: app_commands.Range[str, 1, 1500],
	):
		guild = interaction.guild
		assert guild is not None
		gm = is_gm(interaction.user, self.roles)
		async with self.galaxies.lock(guild.id):
			galaxy = self.galaxies.get(guild.id)
			target = galaxy.players.get(player.strip())
			if target is None:
				raise UserError("Pick a player from the list.")
			sender = None if gm else player_of(galaxy, interaction.user)
			if sender is not None:
				in_pda = interaction.channel_id == sender.pda_channel_id
				found = ship_for_channel(galaxy, interaction.channel_id)
				if not in_pda and (found is None or found[0].id != sender.location):
					raise UserError(
						"Send notes from your PDA, or the hangar or bridge of your ship."
					)
			readback, notices = rules.note(galaxy, sender, target, message)
			await ops.post_notices(guild, galaxy, notices)
		await reply(interaction, readback, ephemeral=True)

	@app_commands.command(
		name="teleportplayer",
		description="Move a player anywhere, ignoring travel restrictions",
		extras=GM,
	)
	@app_commands.autocomplete(destination=destination_autocomplete)
	@control_only()
	async def teleportplayer(
		self, interaction: discord.Interaction, player: discord.Member, destination: str
	):
		guild = interaction.guild
		assert guild is not None
		async with self.galaxies.lock(guild.id):
			galaxy = self.galaxies.get(guild.id)
			target = player_of(galaxy, player)
			notices = rules.teleport(galaxy, target, destination)
			await defer(interaction, ephemeral=True)
			self.galaxies.save(galaxy)
			await ops.post_notices(guild, galaxy, notices)
			await ops.sync_player(guild, galaxy, target)
		await reply(
			interaction,
			f"Teleported {player.mention} to {destination}.",
			ephemeral=True,
		)

	@app_commands.command(
		name="addplayer",
		description="Add a player mid-game (no location until /addteam or /teleportplayer)",
		extras=GM,
	)
	@control_only()
	async def addplayer(self, interaction: discord.Interaction, user: discord.Member):
		guild = interaction.guild
		assert guild is not None
		async with self.galaxies.lock(guild.id):
			galaxy = self.galaxies.get(guild.id)
			player = rules.add_player(galaxy, user.id)
			await defer(interaction, ephemeral=True)
			pda = await ops.give_pda(guild, galaxy, user)
			player.pda_channel_id = pda.id
			await ops.leave_lobby_for_game(guild, galaxy, user.id)
			self.galaxies.save(galaxy)
			await ops.sync_player(guild, galaxy, player)
			await pda.send(
				"You have joined the game. Control will place you on a ship."
			)
		await reply(
			interaction, f"{user.mention} is now player `{player.id}`.", ephemeral=True
		)

	@app_commands.command(
		name="addteam", description="Add a player to a ship's crew", extras=GM
	)
	@app_commands.autocomplete(ship_name=ship_autocomplete)
	@control_only()
	async def addteam(
		self, interaction: discord.Interaction, player: discord.Member, ship_name: str
	):
		await self._change_team(interaction, player, ship_name, add=True)

	@app_commands.command(
		name="removeteam", description="Remove a player from a ship's crew", extras=GM
	)
	@app_commands.autocomplete(ship_name=ship_autocomplete)
	@control_only()
	async def removeteam(
		self, interaction: discord.Interaction, player: discord.Member, ship_name: str
	):
		await self._change_team(interaction, player, ship_name, add=False)

	async def _change_team(
		self,
		interaction: discord.Interaction,
		member: discord.Member,
		ship_name: str,
		*,
		add: bool,
	):
		guild = interaction.guild
		assert guild is not None
		async with self.galaxies.lock(guild.id):
			galaxy = self.galaxies.get(guild.id)
			player = player_of(galaxy, member)
			ship = ship_named(galaxy, ship_name)
			change = rules.add_team if add else rules.remove_team
			notices = change(galaxy, player, ship)
			await defer(interaction, ephemeral=True)
			self.galaxies.save(galaxy)
			await ops.sync_crew_roles(guild, galaxy, player)
			await ops.sync_player(guild, galaxy, player)
			await ops.post_notices(guild, galaxy, notices)
		verb = "is now" if add else "is no longer"
		await reply(
			interaction,
			f"{member.mention} {verb} crew of the {ship.name}.",
			ephemeral=True,
		)

	@app_commands.command(
		name="watch",
		description="See a player's PDA, a ship's crew's PDAs, or every PDA if neither is given",
		extras=GM,
	)
	@app_commands.describe(
		player="One player's PDA", ship_name="The PDAs of everyone in this ship's crew"
	)
	@app_commands.autocomplete(ship_name=ship_autocomplete)
	@control_only()
	async def watch(
		self,
		interaction: discord.Interaction,
		player: discord.Member | None = None,
		ship_name: str | None = None,
	):
		await self._watch(interaction, player, ship_name, watch=True)

	@app_commands.command(
		name="unwatch",
		description="Stop seeing a player's PDA, a ship's crew's PDAs, or every PDA if neither is given",
		extras=GM,
	)
	@app_commands.describe(
		player="One player's PDA", ship_name="The PDAs of everyone in this ship's crew"
	)
	@app_commands.autocomplete(ship_name=ship_autocomplete)
	@control_only()
	async def unwatch(
		self,
		interaction: discord.Interaction,
		player: discord.Member | None = None,
		ship_name: str | None = None,
	):
		await self._watch(interaction, player, ship_name, watch=False)

	async def _watch(
		self,
		interaction: discord.Interaction,
		member: discord.Member | None,
		ship_name: str | None,
		*,
		watch: bool,
	):
		guild = interaction.guild
		gm = interaction.user
		assert guild is not None and isinstance(gm, discord.Member)
		# Not while /updatepermissions is working from who is watching now.
		async with self.galaxies.lock(guild.id):
			galaxy = self.galaxies.get(guild.id)
			if member is not None and ship_name is not None:
				raise UserError("Give a player or a ship, not both.")
			# A controller's own PDA isn't watched: /unwatch would lock them out of it.
			if member is not None and member.id == gm.id:
				raise UserError(
					"That's your own PDA: you can only watch other people's."
				)
			if ship_name is not None:
				ship = ship_named(galaxy, ship_name)
				crew = ops.crew_user_ids(guild, galaxy, ship) - {gm.id}
				pdas = {u: c for u, c in galaxy.discord.pdas.items() if u in crew}
				if not pdas:
					raise UserError(
						f"Nobody in the {ship.name}'s crew has a PDA you can watch."
					)
			elif member is not None:
				if member.id not in galaxy.discord.pdas:
					raise UserError(f"{member.mention} has no PDA.")
				pdas = {member.id: galaxy.discord.pdas[member.id]}
			else:
				pdas = {u: c for u, c in galaxy.discord.pdas.items() if u != gm.id}

			await defer(interaction, ephemeral=True)
			wanted = ops.PDA_WATCH if watch else discord.PermissionOverwrite()
			changed: list[str] = []
			failed: list[str] = []

			async def change(channel: ops.GuildChannel) -> None:
				try:
					await channel.set_permissions(
						gm, overwrite=ops.PDA_WATCH if watch else None
					)
				except discord.HTTPException:
					logger.warning(
						"Couldn't change %s's access to #%s", gm, channel.name
					)
					failed.append(channel.mention)
				else:
					changed.append(channel.mention)

			channels = [guild.get_channel(channel_id) for channel_id in pdas.values()]
			# Every PDA has its own rate limit, so they're all changed at once.
			await asyncio.gather(
				*(
					change(channel)
					for channel in channels
					if channel is not None and channel.overwrites_for(gm) != wanted
				)
			)
		if member is not None and not changed and not failed:
			raise UserError(
				f"You are {'already' if watch else 'not'} watching {member.mention}'s PDA."
			)
		verb = "Now watching" if watch else "Stopped watching"
		await reply(
			interaction,
			f"{verb} {len(changed)} PDA(s): {', '.join(changed) or 'none'}."
			+ (
				f"\nDiscord refused {len(failed)} (run this again): {', '.join(failed)}."
				if failed
				else ""
			),
			ephemeral=True,
		)

	@app_commands.command(
		name="updatepermissions",
		description="Check and correct a person's channel permissions and roles, or everyone's",
		extras=GM,
	)
	@app_commands.describe(player="Leave out to check everyone on the server")
	@control_only()
	async def updatepermissions(
		self, interaction: discord.Interaction, player: discord.Member | None = None
	):
		guild = interaction.guild
		assert guild is not None
		async with self.galaxies.lock(guild.id):
			galaxy = self.galaxies.get(guild.id)
			if galaxy.state not in (STATE_INITIALIZING, STATE_IN_PROGRESS):
				raise UserError("No game is in progress.")
			await defer(interaction, ephemeral=True)
			if player is not None:
				# The option holds their roles from when the command was sent, and this
				# may have waited for another command since.
				player = guild.get_member(player.id) or player
			members = (
				[player]
				if player is not None
				else [m for m in guild.members if not m.bot]
			)
			result = await ops.update_permissions(guild, galaxy, members, self.roles)
		await reply(interaction, permissions_report(result), ephemeral=True)


async def setup(bot: AdamaBot):
	cog = PlayerCommands(bot)
	await bot.add_cog(cog)
