import logging

import discord
from discord import app_commands
from discord.ext import commands

from adama import discord_ops as ops
from adama.bot import AdamaBot, defer, reply
from adama.cogs._shared import (
	HANGAR_OR_BRIDGE,
	FIRST_RESPONDER_ONLY,
	WHERE_SHIP,
	WHERE_SHIP_UNIT_CREW,
	CrewPicker,
	choices,
	player_of,
	ship_for_channel,
	ship_here,
	ship_named,
)
from adama.models.galaxy import Galaxy
from adama.models.player import Player
from adama.models.ship import Ship
from adama.models.unit import Unit
from adama.perms import UserError, control_only, is_gm
from adama.rules import Notice
from adama.rules import combat as combat_rules
from adama.rules import editing

logger = logging.getLogger()

GM = {"gm": True}


def unit_label(galaxy: Galaxy, unit: Unit) -> str:
	owner = galaxy.ships.get(unit.affiliation)
	flags = [f for f, on in (("damaged", unit.damaged), ("used", unit.exhausted)) if on]
	label = f"{unit.id} {unit.name} ({owner.name if owner else '?'})"
	return label + (f" [{', '.join(flags)}]" if flags else "")


class CombatCommands(commands.Cog):
	"""Lockdowns, observers, first responders and units."""

	unit = app_commands.Group(
		name="unit", description="Control: create and edit units", extras=GM
	)

	def __init__(self, bot: AdamaBot):
		self.bot = bot
		self.galaxies = bot.container.services.galaxy
		self.roles = bot.config.roles

	def galaxy(self, interaction: discord.Interaction) -> Galaxy:
		assert interaction.guild is not None
		return self.galaxies.get(interaction.guild.id)

	def gm(self, interaction: discord.Interaction) -> bool:
		return is_gm(interaction.user, self.roles)

	async def finish(
		self,
		interaction: discord.Interaction,
		galaxy: Galaxy,
		notices: list[Notice],
		done: str,
		*,
		sync: list[Player] | None = None,
		fleet: bool = False,
	) -> None:
		"""Saves, posts the notices, updates access and confirms to the user."""
		guild = interaction.guild
		assert guild is not None
		self.galaxies.save(galaxy)
		if not interaction.response.is_done():
			await defer(interaction, ephemeral=True)
		await ops.post_notices(guild, galaxy, notices, self.roles)
		if sync:
			await ops.sync_players(guild, galaxy, sync)
		if fleet and galaxy.started:
			await ops.update_fleet_status(guild, galaxy)
		await reply(interaction, done, ephemeral=True)

	# Autocomplete

	async def ship_autocomplete(self, interaction: discord.Interaction, current: str):
		galaxy = self.galaxy(interaction)
		return choices([(s.name, s.name) for s in galaxy.ships.values()], current)

	async def coordinates_autocomplete(
		self, interaction: discord.Interaction, current: str
	):
		galaxy = self.galaxy(interaction)
		command = interaction.command.name if interaction.command else ""
		values = [
			(f"{c.coordinates} ({', '.join(s.name for s in ships)})", c.coordinates)
			for c in galaxy.coordinates.values()
			if (ships := galaxy.ships_at(c.coordinates))
			and c.locked_down == (command in ("endlockdown", "transfercommand"))
		]
		return choices(values, current)

	async def ship_or_shuttle_autocomplete(
		self, interaction: discord.Interaction, current: str
	):
		galaxy = self.galaxy(interaction)
		values = [(s.name, s.name) for s in galaxy.ships.values()]
		values += [
			(f"{sh.name} (shuttle at {s.name})", sh.name)
			for s, sh in galaxy.iter_shuttles()
		]
		return choices(values, current)

	async def any_unit_autocomplete(
		self, interaction: discord.Interaction, current: str
	):
		galaxy = self.galaxy(interaction)
		return choices(
			[(unit_label(galaxy, u), u.id) for u in galaxy.iter_units()], current
		)

	def _channel_ship(self, interaction: discord.Interaction) -> Ship | None:
		found = ship_for_channel(self.galaxy(interaction), interaction.channel_id)
		return found[0] if found else None

	async def aboard_unit_autocomplete(
		self, interaction: discord.Interaction, current: str
	):
		galaxy, ship = self.galaxy(interaction), self._channel_ship(interaction)
		movable = self._may_move(interaction, galaxy)
		units = [u for u in (ship.units.values() if ship else []) if not u.exhausted]
		return choices(
			[(unit_label(galaxy, u), u.id) for u in units if movable(u)], current
		)

	async def shuttle_unit_autocomplete(
		self, interaction: discord.Interaction, current: str
	):
		# Any unit may be unloaded, whatever its affiliation.
		galaxy, ship = self.galaxy(interaction), self._channel_ship(interaction)
		values = [
			(f"{unit_label(galaxy, u)} on {shuttle.name}", u.id)
			for shuttle in (ship.shuttles.values() if ship else [])
			for u in shuttle.units.values()
		]
		return choices(values, current)

	def _may_move(self, interaction: discord.Interaction, galaxy: Galaxy):
		"""Which units the user may load: control any, players only those of ships
		they're crew of (so nobody else learns what's aboard)."""
		if self.gm(interaction):
			return lambda unit: True
		player = galaxy.player_by_user(interaction.user.id)
		crews = set(player.crew_affiliations) if player else set()
		return lambda unit: unit.affiliation in crews

	async def docked_autocomplete(self, interaction: discord.Interaction, current: str):
		ship = self._channel_ship(interaction)
		shuttles = ship.shuttles.values() if ship else []
		return choices([(s.name, s.name) for s in shuttles], current)

	# Lockdowns

	@app_commands.command(
		name="lockdown",
		description="Call action stations: stop travel at some coordinates and open combat channels",
		extras=GM,
	)
	@app_commands.describe(
		coordinates="5 digits, e.g. 12903",
		commanding_ship="Its first responders aboard see the combat (default: Aegis)",
	)
	@app_commands.autocomplete(
		coordinates=coordinates_autocomplete, commanding_ship=ship_autocomplete
	)
	@control_only()
	async def lockdown(
		self,
		interaction: discord.Interaction,
		coordinates: str,
		commanding_ship: str | None = None,
	):
		guild = interaction.guild
		assert guild is not None
		async with self.galaxies.lock(guild.id):
			galaxy = self.galaxy(interaction)
			control = ops.get_control_role(guild, self.roles)
			if control is None:
				raise UserError("There is no control role.")
			commanding = (
				ship_named(galaxy, commanding_ship)
				if commanding_ship
				else galaxy.aegis()
			)
			coords, change = combat_rules.lockdown(galaxy, coordinates, commanding)
			await defer(interaction, ephemeral=True)
			text, voice = await ops.create_combat_channels(
				guild, galaxy, coords.coordinates, control
			)
			coords.combat_text_channel_id = text.id
			coords.combat_voice_channel_id = voice.id
			self.galaxies.save(galaxy)
			await ops.sync_players(guild, galaxy, change.resync)
			await self.finish(
				interaction,
				galaxy,
				change.notices,
				f"{coords.coordinates} is in lockdown: {text.mention}.",
				fleet=True,
			)

	@app_commands.command(
		name="endlockdown",
		description="End the lockdown at some coordinates, or every lockdown",
		extras=GM,
	)
	@app_commands.describe(coordinates="Leave out to end every lockdown")
	@app_commands.autocomplete(coordinates=coordinates_autocomplete)
	@control_only()
	async def endlockdown(
		self, interaction: discord.Interaction, coordinates: str | None = None
	):
		guild = interaction.guild
		assert guild is not None
		async with self.galaxies.lock(guild.id):
			galaxy = self.galaxy(interaction)
			change = combat_rules.end_lockdown(galaxy, coordinates)
			await defer(interaction, ephemeral=True)
			# Deleting the combat VC disconnects everyone still in it.
			await ops.delete_channels(guild, change.deleted_channels)
			await self.finish(
				interaction,
				galaxy,
				change.notices,
				"Lockdown ended.",
				sync=change.resync,
				fleet=True,
			)

	@app_commands.command(
		name="transfercommand",
		description="Give command of a lockdown to another ship (e.g. after the commander jumped away)",
		extras=GM,
	)
	@app_commands.autocomplete(
		coordinates=coordinates_autocomplete, ship_name=ship_autocomplete
	)
	@control_only()
	async def transfercommand(
		self, interaction: discord.Interaction, coordinates: str, ship_name: str
	):
		assert interaction.guild is not None
		async with self.galaxies.lock(interaction.guild.id):
			galaxy = self.galaxy(interaction)
			ship = ship_named(galaxy, ship_name)
			text, change = combat_rules.transfer_command(galaxy, coordinates, ship)
			await self.finish(
				interaction,
				galaxy,
				change.notices,
				text,
				sync=change.resync,
				fleet=True,
			)

	# Observers

	@app_commands.command(
		name="observer",
		extras=FIRST_RESPONDER_ONLY,
		description="First Responder: let a player watch the combat channels (Aegis crew only)",
	)
	async def observer(self, interaction: discord.Interaction, player: discord.Member):
		await self._observer(interaction, player, True, "can now watch the battlemap")

	@app_commands.command(
		name="removeobserver",
		extras=FIRST_RESPONDER_ONLY,
		description="First Responder: stop a player watching the combat channels (Aegis crew only)",
	)
	async def removeobserver(
		self, interaction: discord.Interaction, player: discord.Member
	):
		await self._observer(
			interaction, player, False, "can no longer watch the battlemap"
		)

	async def _observer(
		self,
		interaction: discord.Interaction,
		member: discord.Member,
		observing: bool,
		done: str,
	) -> None:
		assert interaction.guild is not None
		async with self.galaxies.lock(interaction.guild.id):
			galaxy = self.galaxy(interaction)
			by = None if self.gm(interaction) else player_of(galaxy, interaction.user)
			target = player_of(galaxy, member)
			notices = combat_rules.set_observer(galaxy, by, target, observing)
			await self.finish(
				interaction, galaxy, notices, f"{member.mention} {done}.", sync=[target]
			)

	# Units on shuttles

	def _hangar(self, interaction: discord.Interaction) -> tuple[Galaxy, Ship]:
		galaxy = self.galaxy(interaction)
		ship = ship_here(
			galaxy, interaction, HANGAR_OR_BRIDGE, gm=self.gm(interaction), crew=False
		)
		return galaxy, ship

	def _mover(self, interaction: discord.Interaction, galaxy: Galaxy) -> Player | None:
		return None if self.gm(interaction) else player_of(galaxy, interaction.user)

	async def _pick_units(
		self,
		interaction: discord.Interaction,
		units: list[Unit],
		galaxy: Galaxy,
		verb: str,
		run,
	) -> None:
		"""Sends a menu of up to 25 units; picking some runs `run` with their IDs."""
		if not units:
			raise UserError(f"There are no units here you can {verb}.")
		picker = CrewPicker(
			interaction.user.id,
			units,
			len(units),
			run,
			galaxy,
			at_least=1,
			placeholder=f"Choose the units to {verb}",
		)
		await interaction.followup.send(
			f"Choose the units to {verb}:", view=picker, ephemeral=True
		)

	@app_commands.command(
		name="loadunit",
		extras=WHERE_SHIP_UNIT_CREW,
		description="Load units onto a docked shuttle (leave out unit to pick several)",
	)
	@app_commands.describe(
		unit="Leave out to pick several from a menu",
		shuttle="Leave out if only one shuttle is docked",
	)
	@app_commands.autocomplete(
		unit=aboard_unit_autocomplete, shuttle=docked_autocomplete
	)
	async def loadunit(
		self,
		interaction: discord.Interaction,
		unit: str | None = None,
		shuttle: str | None = None,
	):
		assert interaction.guild is not None

		async def run(i: discord.Interaction, unit_ids: list[str]) -> None:
			assert i.guild is not None
			async with self.galaxies.lock(i.guild.id):
				galaxy, ship = self._hangar(i)
				notices = combat_rules.load_units(
					galaxy, self._mover(i, galaxy), ship, unit_ids, shuttle
				)
				done = "Unit loaded." if len(unit_ids) == 1 else "Units loaded."
				await self.finish(i, galaxy, notices, done, fleet=True)

		if unit is not None:
			await run(interaction, [unit])
			return
		galaxy, ship = self._hangar(interaction)
		movable = self._may_move(interaction, galaxy)
		units = [u for u in ship.units.values() if not u.exhausted and movable(u)]
		await self._pick_units(interaction, units, galaxy, "load", run)

	@app_commands.command(
		name="unloadunit",
		extras=WHERE_SHIP,
		description="Unload units from docked shuttles (leave out unit to pick several)",
	)
	@app_commands.describe(unit="Leave out to pick several from a menu")
	@app_commands.autocomplete(unit=shuttle_unit_autocomplete)
	async def unloadunit(
		self, interaction: discord.Interaction, unit: str | None = None
	):
		assert interaction.guild is not None

		async def run(i: discord.Interaction, unit_ids: list[str]) -> None:
			assert i.guild is not None
			async with self.galaxies.lock(i.guild.id):
				galaxy, ship = self._hangar(i)
				notices = combat_rules.unload_units(
					galaxy, self._mover(i, galaxy), ship, unit_ids
				)
				done = "Unit unloaded." if len(unit_ids) == 1 else "Units unloaded."
				await self.finish(i, galaxy, notices, done, fleet=True)

		if unit is not None:
			await run(interaction, [unit])
			return
		galaxy, ship = self._hangar(interaction)
		units = [u for s in ship.shuttles.values() for u in s.units.values()]
		await self._pick_units(interaction, units, galaxy, "unload", run)

	# /unit (control)

	async def _edit_unit(self, interaction: discord.Interaction, change, *args) -> None:
		"""Runs a rules function returning either text or (text, notices)."""
		assert interaction.guild is not None
		async with self.galaxies.lock(interaction.guild.id):
			galaxy = self.galaxy(interaction)
			result = change(galaxy, *args)
			text, notices = result if isinstance(result, tuple) else (result, [])
			await self.finish(interaction, galaxy, notices, text, fleet=True)

	@unit.command(name="conjure", description="Create a new unit aboard a ship")
	@app_commands.autocomplete(ship_name=ship_autocomplete)
	@control_only()
	async def unit_conjure(
		self, interaction: discord.Interaction, name: str, ship_name: str
	):
		assert interaction.guild is not None
		async with self.galaxies.lock(interaction.guild.id):
			galaxy = self.galaxy(interaction)
			ship = ship_named(galaxy, ship_name)
			created = editing.conjure_unit(galaxy, name, ship)
			await self.finish(
				interaction,
				galaxy,
				[],
				f"Conjured `{created.id}` {created.name} aboard the {ship.name}.",
				fleet=True,
			)

	@unit.command(
		name="duplicate",
		description="Copy a unit, with a new ID, to any ship or shuttle (keeps its affiliation)",
	)
	@app_commands.autocomplete(
		unit=any_unit_autocomplete, destination=ship_or_shuttle_autocomplete
	)
	@control_only()
	async def unit_duplicate(
		self, interaction: discord.Interaction, unit: str, destination: str
	):
		await self._edit_unit(interaction, editing.duplicate_unit, unit, destination)

	@unit.command(name="heal", description="Repair a damaged unit")
	@app_commands.autocomplete(unit=any_unit_autocomplete)
	@control_only()
	async def unit_heal(self, interaction: discord.Interaction, unit: str):
		await self._edit_unit(interaction, editing.heal_unit, unit)

	@unit.command(
		name="defect", description="Change a unit's ship (not its ID or location)"
	)
	@app_commands.autocomplete(unit=any_unit_autocomplete, ship_name=ship_autocomplete)
	@control_only()
	async def unit_defect(
		self, interaction: discord.Interaction, unit: str, ship_name: str
	):
		await self._edit_unit(
			interaction,
			lambda galaxy: editing.defect_unit(
				galaxy, unit, ship_named(galaxy, ship_name)
			),
		)

	@unit.command(
		name="rename",
		description="Rename a unit (its name decides which crew keywords it matches)",
	)
	@app_commands.autocomplete(unit=any_unit_autocomplete)
	@control_only()
	async def unit_rename(self, interaction: discord.Interaction, unit: str, name: str):
		await self._edit_unit(interaction, editing.rename_unit, unit, name)

	@unit.command(name="exhaust", description="Mark a unit as used this turn")
	@app_commands.autocomplete(unit=any_unit_autocomplete)
	@control_only()
	async def unit_exhaust(self, interaction: discord.Interaction, unit: str):
		await self._edit_unit(interaction, editing.set_unit_exhausted, unit, True)

	@app_commands.command(
		name="teleportunit",
		description="Move a unit to any ship or shuttle (keeps its affiliation)",
		extras=GM,
	)
	@app_commands.autocomplete(
		unit=any_unit_autocomplete, destination=ship_or_shuttle_autocomplete
	)
	@control_only()
	async def unit_teleport(
		self, interaction: discord.Interaction, unit: str, destination: str
	):
		await self._edit_unit(interaction, editing.teleport_unit, unit, destination)

	@unit.command(name="refresh", description="Let a unit be used again this turn")
	@app_commands.autocomplete(unit=any_unit_autocomplete)
	@control_only()
	async def unit_refresh(self, interaction: discord.Interaction, unit: str):
		await self._edit_unit(interaction, editing.set_unit_exhausted, unit, False)


async def setup(bot: AdamaBot):
	await bot.add_cog(CombatCommands(bot))
