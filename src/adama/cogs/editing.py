import io
import logging

import discord
from discord import app_commands
from discord.ext import commands

from adama import channels as ch
from adama import discord_ops as ops
from adama.bot import AdamaBot, defer, reply
from adama.cogs._shared import choices, ship_named
from adama.models.galaxy import Galaxy
from adama.models.resources import RESOURCE_NAMES
from adama.models.ship import DISTANCES, RATION_LEVELS
from adama.perms import UserError, control_only, is_gm
from adama.rules import Notice
from adama.rules import editing
from adama.rules import stations as st_rules
from adama.rules import jumps as jump_rules
from adama.shipfiles import save_ship

logger = logging.getLogger()

GM = {"gm": True}


def _choices(values) -> list[app_commands.Choice[str]]:
	return [app_commands.Choice(name=v, value=v) for v in values]


IN_OUT = _choices(("in", "out"))
CALL_GM = [
	app_commands.Choice(name="damaged: alert when damaged", value="damaged"),
	app_commands.Choice(name="used: alert when used", value="used"),
	app_commands.Choice(name="any: alert when used or damaged", value="any"),
	app_commands.Choice(name="never", value="never"),
]
FLAGS = [
	app_commands.Choice(name="usable: can be activated at all", value="usable"),
	app_commands.Choice(
		name="reusable: can be activated more than once a turn", value="reusable"
	),
	app_commands.Choice(
		name="startofturn: bridge is reminded each turn", value="startofturn"
	),
]
MODE_ACTIONS = [
	app_commands.Choice(name="in: set an input", value="in"),
	app_commands.Choice(name="out: set an output", value="out"),
	app_commands.Choice(name="morale: set the morale roll modifier", value="morale"),
	app_commands.Choice(name="remove: delete the mode", value="remove"),
]
RESOURCES = _choices(RESOURCE_NAMES)
RATIONS = _choices(RATION_LEVELS)
FOOD_WATER = _choices(("food", "water"))
DISTANCE_CHOICES = _choices(DISTANCES)


class EditingCommands(commands.Cog):
	"""Control's /station and /ship editing commands."""

	station = app_commands.Group(
		name="station", description="Control: create and edit stations", extras=GM
	)
	ship = app_commands.Group(
		name="ship", description="Control: create, destroy and edit ships", extras=GM
	)

	def __init__(self, bot: AdamaBot):
		self.bot = bot
		self.galaxies = bot.container.services.galaxy
		self.roles = bot.config.roles

	def galaxy(self, interaction: discord.Interaction) -> Galaxy:
		assert interaction.guild is not None
		return self.galaxies.get(interaction.guild.id)

	async def finish(
		self,
		interaction: discord.Interaction,
		galaxy: Galaxy,
		notices: list[Notice],
		done: str,
	) -> None:
		guild = interaction.guild
		assert guild is not None
		self.galaxies.save(galaxy)
		if not interaction.response.is_done():
			await defer(interaction, ephemeral=True)
		await ops.post_notices(guild, galaxy, notices, self.roles)
		if galaxy.started:
			await ops.update_fleet_status(guild, galaxy)
		await reply(interaction, done, ephemeral=True)

	async def edit(self, interaction: discord.Interaction, change, *args) -> None:
		"""Runs a rules function returning either text or (text, notices)."""
		assert interaction.guild is not None
		async with self.galaxies.lock(interaction.guild.id):
			galaxy = self.galaxy(interaction)
			result = change(galaxy, *args)
			text, notices = result if isinstance(result, tuple) else (result, [])
			await self.finish(interaction, galaxy, notices, text)

	# Autocomplete

	async def ship_autocomplete(self, interaction: discord.Interaction, current: str):
		galaxy = self.galaxy(interaction)
		return choices([(s.name, s.name) for s in galaxy.ships.values()], current)

	async def station_autocomplete(
		self, interaction: discord.Interaction, current: str
	):
		galaxy = self.galaxy(interaction)
		return choices(
			[
				(f"{s.id} {s.name} ({ship.name})", s.id)
				for ship, s in galaxy.iter_stations()
			],
			current,
		)

	async def mode_autocomplete(self, interaction: discord.Interaction, current: str):
		station_id = getattr(interaction.namespace, "station", None)
		galaxy = self.galaxy(interaction)
		modes = [
			m.name
			for _, s in galaxy.iter_stations()
			if s.id == station_id
			for m in s.modes
		]
		return choices([(m, m) for m in modes], current)

	# /station

	@station.command(name="conjure", description="Create a new station on a ship")
	@app_commands.autocomplete(ship_name=ship_autocomplete)
	@control_only()
	async def station_conjure(
		self, interaction: discord.Interaction, ship_name: str, name: str
	):
		assert interaction.guild is not None
		async with self.galaxies.lock(interaction.guild.id):
			galaxy = self.galaxy(interaction)
			ship = ship_named(galaxy, ship_name)
			created = editing.conjure_station(galaxy, ship, name)
			await self.finish(
				interaction,
				galaxy,
				[],
				f"Conjured `{created.id}` {created.name} on the {ship.name}. Set it up "
				"with /station io, description, flag and the other /station commands.",
			)

	@station.command(
		name="duplicate",
		description="Copy a station and its whole setup, with a new ID, to a ship",
	)
	@app_commands.autocomplete(
		station=station_autocomplete, ship_name=ship_autocomplete
	)
	@control_only()
	async def station_duplicate(
		self, interaction: discord.Interaction, station: str, ship_name: str
	):
		await self.edit(
			interaction,
			lambda galaxy: editing.duplicate_station(
				galaxy, station, ship_named(galaxy, ship_name)
			),
		)

	@station.command(
		name="io",
		description="Set a station input or output (a non-resource input is its crew)",
	)
	@app_commands.describe(
		num="0 removes it",
		what="A resource name, or for an input a crew keyword (e.g. team, pilot)",
	)
	@app_commands.choices(direction=IN_OUT)
	@app_commands.autocomplete(station=station_autocomplete)
	@control_only()
	async def station_io(
		self,
		interaction: discord.Interaction,
		station: str,
		direction: str,
		num: int,
		what: str,
	):
		await self.edit(interaction, editing.set_io, station, direction, num, what)

	@station.command(name="description", description="Set a station's description")
	@app_commands.autocomplete(station=station_autocomplete)
	@control_only()
	async def station_description(
		self, interaction: discord.Interaction, station: str, description: str
	):
		await self.edit(
			interaction, editing.set_description, station, description, False
		)

	@station.command(
		name="damageddescription",
		description="Set what a station's damage does (shown when it is damaged)",
	)
	@app_commands.autocomplete(station=station_autocomplete)
	@control_only()
	async def station_damageddescription(
		self, interaction: discord.Interaction, station: str, description: str
	):
		await self.edit(
			interaction, editing.set_description, station, description, True
		)

	@station.command(
		name="repaircost",
		description="Set a station's repair cost (a non-resource is the repair crew)",
	)
	@app_commands.describe(num="0 removes it", what="A resource name or crew keyword")
	@app_commands.autocomplete(station=station_autocomplete)
	@control_only()
	async def station_repaircost(
		self, interaction: discord.Interaction, station: str, num: int, what: str
	):
		await self.edit(interaction, editing.set_repair_cost, station, num, what)

	@station.command(
		name="callgm", description="Set when control is alerted about a station"
	)
	@app_commands.choices(when=CALL_GM)
	@app_commands.autocomplete(station=station_autocomplete)
	@control_only()
	async def station_callgm(
		self, interaction: discord.Interaction, station: str, when: str
	):
		await self.edit(interaction, editing.set_call_gm, station, when)

	@station.command(name="flag", description="Set one of a station's behaviour flags")
	@app_commands.choices(flag=FLAGS)
	@app_commands.autocomplete(station=station_autocomplete)
	@control_only()
	async def station_flag(
		self, interaction: discord.Interaction, station: str, flag: str, value: bool
	):
		await self.edit(interaction, editing.set_flag, station, flag, value)

	@station.command(
		name="mode",
		description="Add or edit one of a station's modes (choices of output)",
	)
	@app_commands.describe(
		mode="The mode's name; a new name creates it",
		num="Not needed for remove",
		resource="Needed for in and out",
	)
	@app_commands.choices(action=MODE_ACTIONS, resource=RESOURCES)
	@app_commands.autocomplete(station=station_autocomplete, mode=mode_autocomplete)
	@control_only()
	async def station_mode(
		self,
		interaction: discord.Interaction,
		station: str,
		mode: str,
		action: str,
		num: int | None = None,
		resource: str | None = None,
	):
		await self.edit(
			interaction, editing.set_mode, station, mode, action, num, resource
		)

	@app_commands.command(
		name="exhauststation",
		description="Stop a station being used again this turn",
		extras=GM,
	)
	@app_commands.autocomplete(station=station_autocomplete)
	@control_only()
	async def station_exhaust(self, interaction: discord.Interaction, station: str):
		await self._set_exhausted(interaction, station, True)

	@app_commands.command(
		name="refreshstation",
		description="Let a station be used again this turn",
		extras=GM,
	)
	@app_commands.autocomplete(station=station_autocomplete)
	@control_only()
	async def station_refresh(self, interaction: discord.Interaction, station: str):
		await self._set_exhausted(interaction, station, False)

	async def _set_exhausted(
		self, interaction: discord.Interaction, station_id: str, exhausted: bool
	) -> None:
		assert interaction.guild is not None
		async with self.galaxies.lock(interaction.guild.id):
			galaxy = self.galaxy(interaction)
			station = st_rules.set_exhausted(galaxy, station_id, exhausted)
			state = "exhausted" if exhausted else "ready"
			await self.finish(
				interaction,
				galaxy,
				[],
				f"`{station.id}` {station.name} is now {state}.",
			)

	@station.command(
		name="rename",
		description="Rename a station (one with special rules, e.g. a Sickbay, keeps them)",
	)
	@app_commands.autocomplete(station=station_autocomplete)
	@control_only()
	async def station_rename(
		self,
		interaction: discord.Interaction,
		station: str,
		name: app_commands.Range[str, 1, 100],
	):
		await self.edit(interaction, editing.rename_station, station, name)

	@station.command(name="destroy", description="Destroy a station")
	@app_commands.autocomplete(station=station_autocomplete)
	@control_only()
	async def station_destroy(self, interaction: discord.Interaction, station: str):
		await self.edit(interaction, editing.destroy_station, station)

	# /ship

	@ship.command(
		name="conjure",
		description="Create a new empty ship with its channels and crew role",
	)
	@app_commands.describe(coordinates="5 digits, e.g. 12903")
	@control_only()
	async def ship_conjure(
		self, interaction: discord.Interaction, name: str, coordinates: str
	):
		guild = interaction.guild
		assert guild is not None
		async with self.galaxies.lock(guild.id):
			galaxy = self.galaxy(interaction)
			control = ops.get_control_role(guild, self.roles)
			if control is None:
				raise UserError("There is no control role.")
			created = editing.conjure_ship(galaxy, name, coordinates)
			await defer(interaction, ephemeral=True)
			pregame = await ops.create_ship_channels(guild, galaxy, created, control)
			done = f"Conjured the {created.name} (`{created.id}`) at {created.coordinates}."
			if pregame is not None:
				done += f" {pregame.mention} is now its pregame channel."
			if galaxy.discord.keep_roles and not galaxy.started:
				# Save first, so a failure below can't lose the channels.
				self.galaxies.save(galaxy)
				lines = await ops.admit_role_holders(
					guild, galaxy, [ch.crew_role_name(created.name)]
				)
				done += "\nPut in the lobby by role:\n" + "\n".join(lines)
			await self.finish(interaction, galaxy, [], done)

	@ship.command(
		name="rename",
		description="Rename a ship, with its channels, VCs and crew role",
	)
	@app_commands.autocomplete(ship_name=ship_autocomplete)
	@control_only()
	async def ship_rename(
		self,
		interaction: discord.Interaction,
		ship_name: str,
		# With "<name> Disused Compartment", under Discord's 100 characters.
		new_name: app_commands.Range[str, 1, 75],
	):
		guild = interaction.guild
		assert guild is not None
		async with self.galaxies.lock(guild.id):
			galaxy = self.galaxy(interaction)
			target = ship_named(galaxy, ship_name)
			old = target.name
			name = editing.free_ship_name(galaxy, new_name, target)
			await defer(interaction, ephemeral=True)
			await ops.rename_crew_role(guild, galaxy, target, name)
			notices = editing.rename_ship(galaxy, target, name)
			await self.finish(
				interaction,
				galaxy,
				notices,
				f"The {old} is now called the {name}. Its channels are being renamed: "
				"Discord allows two renames per channel every ten minutes, so this can "
				"take a while if it was renamed recently.",
			)
		failed = await ops.rename_ship_channels(guild, galaxy, target)
		if failed:
			text = (
				f"Discord wouldn't rename {', '.join(f'#{n}' for n in failed)}. Run "
				"/ship rename again with the same name to retry."
			)
			try:
				await reply(interaction, text, ephemeral=True)
			except discord.HTTPException:
				# Replies only work for 15 minutes, and the renames can take longer.
				await ops.send_long(
					ops.get_text(guild, galaxy, ch.CONTROL_COMMANDS), text
				)

	@ship.command(
		name="save",
		description="Get a ship as it is now as a JSON file, which /loadship can load",
	)
	@app_commands.autocomplete(ship_name=ship_autocomplete)
	@control_only()
	async def ship_save(self, interaction: discord.Interaction, ship_name: str):
		await defer(interaction, ephemeral=True)
		galaxy = self.galaxy(interaction)
		target = ship_named(galaxy, ship_name)
		file, problems = save_ship(target)
		held = [
			card
			for player in galaxy.players.values()
			for card in player.action_cards.values()
			if card.affiliation == target.id
		]
		await interaction.followup.send(
			f"The {target.name} as it is now, without its players or the action cards "
			"they hold:",
			file=discord.File(io.BytesIO(file.content), filename=file.filename),
			ephemeral=True,
			allowed_mentions=discord.AllowedMentions.none(),
		)
		if held:
			await reply(
				interaction,
				f"The {target.name}'s cards in players' hands, so not in the file: "
				+ ", ".join(f"`{card.id}` {card.name}" for card in held),
				ephemeral=True,
			)
		if problems:
			await reply(
				interaction,
				"/loadship won't accept this file until these are fixed in it:\n"
				+ "\n".join(f"- {p}" for p in problems),
				ephemeral=True,
			)

	@app_commands.command(
		name="teleportship",
		description="Move a ship and everything aboard to any coordinates, without fuel",
		extras=GM,
	)
	@app_commands.describe(coordinates="5 digits, e.g. 12903")
	@app_commands.autocomplete(ship_name=ship_autocomplete)
	@control_only()
	async def ship_teleport(
		self, interaction: discord.Interaction, ship_name: str, coordinates: str
	):
		guild = interaction.guild
		assert guild is not None
		async with self.galaxies.lock(guild.id):
			galaxy = self.galaxy(interaction)
			target = ship_named(galaxy, ship_name)
			moved = jump_rules.teleport_ship(galaxy, target, coordinates)
			await self.finish(
				interaction,
				galaxy,
				moved.notices,
				f"The {target.name} is now at {target.coordinates}.",
			)
			# First responders left behind in combat by a commanding ship.
			await ops.sync_players(guild, galaxy, moved.resync)

	@app_commands.command(
		name="destroyship",
		description="Mark a ship destroyed (nothing is deleted: move people yourself)",
		extras=GM,
	)
	@app_commands.autocomplete(ship_name=ship_autocomplete)
	@control_only()
	async def ship_destroy(self, interaction: discord.Interaction, ship_name: str):
		assert interaction.guild is not None
		async with self.galaxies.lock(interaction.guild.id):
			galaxy = self.galaxy(interaction)
			target = ship_named(galaxy, ship_name)
			notices = editing.destroy_ship(galaxy, target)
			await self.finish(
				interaction, galaxy, notices, f"The {target.name} has been destroyed."
			)

	@ship.command(
		name="setcombat",
		description="Make a ship a combat ship (lockdowns check it for first responders)",
	)
	@app_commands.autocomplete(ship_name=ship_autocomplete)
	@control_only()
	async def ship_setcombat(self, interaction: discord.Interaction, ship_name: str):
		await self._combat_ship(interaction, ship_name, True)

	@ship.command(name="unsetcombat", description="Stop a ship being a combat ship")
	@app_commands.autocomplete(ship_name=ship_autocomplete)
	@control_only()
	async def ship_unsetcombat(self, interaction: discord.Interaction, ship_name: str):
		await self._combat_ship(interaction, ship_name, False)

	async def _combat_ship(
		self, interaction: discord.Interaction, ship_name: str, combat: bool
	) -> None:
		assert interaction.guild is not None
		async with self.galaxies.lock(interaction.guild.id):
			galaxy = self.galaxy(interaction)
			text = editing.set_combat_ship(ship_named(galaxy, ship_name), combat)
			await self.finish(interaction, galaxy, [], text)

	@ship.command(
		name="primarycontroller",
		description="Set, clear or show who's pinged on a ship's damage, morale rolls and cards played",
	)
	@app_commands.describe(
		controller="Leave out (and clear) to see the current one",
		clear="Remove the ship's primary controller",
	)
	@app_commands.autocomplete(ship_name=ship_autocomplete)
	@control_only()
	async def ship_primarycontroller(
		self,
		interaction: discord.Interaction,
		ship_name: str,
		controller: discord.Member | None = None,
		clear: bool = False,
	):
		assert interaction.guild is not None
		if controller is not None and clear:
			raise UserError("Give a controller or clear, not both.")
		if controller is not None and not is_gm(controller, self.roles):
			raise UserError(f"{controller.mention} doesn't have the control role.")
		async with self.galaxies.lock(interaction.guild.id):
			galaxy = self.galaxy(interaction)
			target = ship_named(galaxy, ship_name)
			if controller is None and not clear:
				text = editing.primary_controller_text(target)
				await reply(interaction, text, ephemeral=True)
				return
			text = editing.set_primary_controller(
				target, controller.id if controller else 0
			)
			await self.finish(interaction, galaxy, [], text)

	@ship.command(
		name="delete",
		description="Delete a destroyed ship's channels and VCs (its crew role and pregame channel stay)",
	)
	@app_commands.autocomplete(ship_name=ship_autocomplete)
	@control_only()
	async def ship_delete(self, interaction: discord.Interaction, ship_name: str):
		guild = interaction.guild
		assert guild is not None
		async with self.galaxies.lock(guild.id):
			galaxy = self.galaxy(interaction)
			target = ship_named(galaxy, ship_name)
			if galaxy.discord.channels_deleted(target.id):
				raise UserError(f"The {target.name}'s channels are already deleted.")
			editing.check_channels_deletable(galaxy, target)
			created = galaxy.discord.ship_channels.get(target.id, {})
			deleted = {k: id for k, id in created.items() if k != ch.SHIP_PREGAME}
			if interaction.channel_id in deleted.values():
				# The confirmation would go to a channel that no longer exists.
				raise UserError(
					f"Run this outside the {target.name}'s channels, e.g. in "
					"#control-commands."
				)
			await defer(interaction, ephemeral=True)
			await ops.remove_ship_channels(guild, galaxy, target.id)
			await self.finish(
				interaction,
				galaxy,
				[],
				f"Deleted the {target.name}'s channels, apart from its pregame channel. "
				"/ship restore brings back empty ones.",
			)

	@ship.command(
		name="restore",
		description="Recreate the channels and VCs of a ship whose channels were deleted",
	)
	@app_commands.autocomplete(ship_name=ship_autocomplete)
	@control_only()
	async def ship_restore(self, interaction: discord.Interaction, ship_name: str):
		guild = interaction.guild
		assert guild is not None
		async with self.galaxies.lock(guild.id):
			galaxy = self.galaxy(interaction)
			target = ship_named(galaxy, ship_name)
			if not galaxy.discord.channels_deleted(target.id):
				raise UserError(f"The {target.name} still has its channels.")
			control = ops.get_control_role(guild, self.roles)
			if control is None:
				raise UserError("There is no control role.")
			await defer(interaction, ephemeral=True)
			kept_role = galaxy.discord.ship_channels.get(target.id, {}).get(
				ch.SHIP_ROLE
			)
			await ops.create_ship_channels(guild, galaxy, target, control, kept_role)
			# Save the new channels at once, so a failure below can't lose them.
			self.galaxies.save(galaxy)
			await ops.place_council_and_brig(guild, galaxy)
			# The crew role may be new (if the kept one was deleted by hand), and anyone
			# aboard gets the channels back.
			for player in galaxy.players.values():
				if target.id in player.crew_affiliations:
					await ops.sync_crew_roles(guild, galaxy, player)
			aboard = [p for p in galaxy.players.values() if p.location == target.id]
			await ops.sync_players(guild, galaxy, aboard)
			await self.finish(
				interaction, galaxy, [], f"Restored the {target.name}'s channels."
			)

	@ship.command(
		name="depot",
		description="Set whether a ship is a depot: anyone aboard may /load from its hangar",
	)
	@app_commands.describe(on="True: make it a depot. False: stop it being one.")
	@app_commands.autocomplete(ship_name=ship_autocomplete)
	@control_only()
	async def ship_depot(
		self, interaction: discord.Interaction, ship_name: str, on: bool
	):
		assert interaction.guild is not None
		async with self.galaxies.lock(interaction.guild.id):
			galaxy = self.galaxy(interaction)
			text = editing.set_depot(ship_named(galaxy, ship_name), on)
			await self.finish(interaction, galaxy, [], text)

	@ship.command(
		name="rationconsumption",
		description="Set how much food or water a ship uses at one ration level",
	)
	@app_commands.describe(num="Leave out to make the level unavailable on this ship")
	@app_commands.choices(ration_level=RATIONS, resource=FOOD_WATER)
	@app_commands.autocomplete(ship_name=ship_autocomplete)
	@control_only()
	async def ship_rationconsumption(
		self,
		interaction: discord.Interaction,
		ship_name: str,
		ration_level: str,
		resource: str,
		num: int | None = None,
	):
		assert interaction.guild is not None
		async with self.galaxies.lock(interaction.guild.id):
			galaxy = self.galaxy(interaction)
			text = editing.set_ration_consumption(
				ship_named(galaxy, ship_name), ration_level, num, resource
			)
			await self.finish(interaction, galaxy, [], text)

	@ship.command(
		name="fuelconsumption",
		description="Set how much fuel a ship uses for a jump of some distance",
	)
	@app_commands.choices(distance=DISTANCE_CHOICES)
	@app_commands.autocomplete(ship_name=ship_autocomplete)
	@control_only()
	async def ship_fuelconsumption(
		self,
		interaction: discord.Interaction,
		ship_name: str,
		distance: str,
		num: int,
	):
		assert interaction.guild is not None
		async with self.galaxies.lock(interaction.guild.id):
			galaxy = self.galaxy(interaction)
			text = editing.set_fuel_consumption(
				ship_named(galaxy, ship_name), distance, num
			)
			await self.finish(interaction, galaxy, [], text)


async def setup(bot: AdamaBot):
	await bot.add_cog(EditingCommands(bot))
