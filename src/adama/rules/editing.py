"""Control's editing commands: /unit, /station and /ship."""

import random
from copy import deepcopy
from dataclasses import replace

from adama import ids
from adama.channels import crew_role_name
from adama.models.galaxy import Galaxy
from adama.models.player import LOCATION_BRIG, LOCATION_COMBAT
from adama.models.resources import RESOURCE_NAMES, StationCost
from adama.models.ship import DISTANCES, RATION_LEVELS, Ship
from adama.models.station import Station, StationMode
from adama.models.unit import Unit, is_misleading_team_name
from adama.rules import (
	BRIDGE,
	BRIG,
	COMBAT,
	CONTROL,
	COUNCIL,
	HANGAR,
	GameError,
	Notice,
)
from adama.rules.jumps import check_coordinates
from adama.rules.shuttles import cancel_launches_for_ship, combat_notice
from adama.rules import stations as st
from adama.rules.stations import destroy_or_damage_unit, find_station
from adama.shipfiles import ship_name_problem


def _new_id(galaxy: Galaxy, kind: str, ship: Ship) -> str:
	try:
		return ids.next_object_id(galaxy, kind, ids.conjure_prefix(galaxy, ship.prefix))
	except ids.NoFreeIDError as error:
		raise GameError(str(error)) from error


def _amount(num: int) -> int:
	if num < 0:
		raise GameError("The amount can't be negative.")
	return num


# Units


def find_unit(galaxy: Galaxy, unit_id: str) -> tuple[dict[str, Unit], Unit]:
	"""The unit and the ship's or shuttle's units it is in."""
	unit_id = unit_id.strip()
	for ship in galaxy.ships.values():
		for holder in (ship.units, *(s.units for s in ship.shuttles.values())):
			if unit_id in holder:
				return holder, holder[unit_id]
	raise GameError(f"There is no unit `{unit_id}`.")


def _unit_bridge(unit: Unit, text: str) -> list[Notice]:
	return [Notice(BRIDGE, text, unit.affiliation)]


def _check_unit_name(name: str) -> None:
	if not name:
		raise GameError("The unit needs a name.")
	if is_misleading_team_name(name):
		raise GameError(
			f'"{name}" is an on-foot unit or squadron, so it must not contain "team" '
			"(it could be spent as crew)."
		)


def conjure_unit(galaxy: Galaxy, name: str, ship: Ship) -> Unit:
	name = name.strip()
	_check_unit_name(name)
	unit = Unit(id=_new_id(galaxy, ids.UNIT, ship), name=name, affiliation=ship.id)
	ship.units[unit.id] = unit
	galaxy.used_unit_ids.add(unit.id)
	return unit


def damage_unit(galaxy: Galaxy, unit_id: str) -> tuple[str, list[Notice]]:
	"""Damages the unit, or destroys it if it was already damaged."""
	_, unit = find_unit(galaxy, unit_id)
	what = destroy_or_damage_unit(galaxy, unit.id)
	assert what is not None
	return f"{what}.", _unit_bridge(unit, f"{what}.")


def damage(galaxy: Galaxy, target: str, rng: random.Random) -> tuple[str, list[Notice]]:
	"""/damage: a station or unit by ID, or a random station on a ship by name.
	Station and unit IDs never clash, so an ID is whichever of the two exists."""
	target = target.strip()
	if target.isdigit() and not any(s.id == target for _, s in galaxy.iter_stations()):
		if any(u.id == target for u in galaxy.iter_units()):
			return damage_unit(galaxy, target)
		raise GameError(f"There is no station or unit `{target}`.")
	return st.damage(galaxy, target, rng)


def heal_unit(galaxy: Galaxy, unit_id: str) -> tuple[str, list[Notice]]:
	_, unit = find_unit(galaxy, unit_id)
	if not unit.damaged:
		raise GameError(f"`{unit.id}` {unit.name} isn't damaged.")
	unit.damaged = False
	st.discharge(galaxy, unit)
	text = f"`{unit.id}` {unit.name} has been repaired."
	return text, _unit_bridge(unit, text)


def defect_unit(galaxy: Galaxy, unit_id: str, ship: Ship) -> str:
	_, unit = find_unit(galaxy, unit_id)
	unit.affiliation = ship.id
	return f"`{unit.id}` {unit.name} is now affiliated with the {ship.name}."


def _unit_destination(
	galaxy: Galaxy, destination: str
) -> tuple[dict[str, Unit], str, Ship]:
	"""The units aboard a ship or shuttle, what to call it, and the ship (or the
	shuttle's ship)."""
	ship = galaxy.ship_by_name(destination)
	if ship is not None:
		return ship.units, f"the {ship.name}", ship
	found = galaxy.find_shuttle(destination)
	if found is not None:
		return found[1].units, found[1].name, found[0]
	raise GameError(f'There is no ship or shuttle named "{destination}".')


def duplicate_unit(galaxy: Galaxy, unit_id: str, destination: str) -> str:
	"""/unit duplicate: a new unit just like it (affiliation too), undamaged and ready."""
	_, unit = find_unit(galaxy, unit_id)
	units, where, ship = _unit_destination(galaxy, destination)
	copy = replace(
		unit, id=_new_id(galaxy, ids.UNIT, ship), damaged=False, exhausted=False
	)
	units[copy.id] = copy
	galaxy.used_unit_ids.add(copy.id)
	return f"Duplicated `{unit.id}` {unit.name} aboard {where} as `{copy.id}`."


def teleport_unit(
	galaxy: Galaxy, unit_id: str, destination: str
) -> tuple[str, list[Notice]]:
	"""/teleportunit: moves a unit to any ship or shuttle, keeping its affiliation."""
	holder, unit = find_unit(galaxy, unit_id)
	units, where, _ = _unit_destination(galaxy, destination)
	if units is holder:
		raise GameError(f"`{unit.id}` {unit.name} is already aboard {where}.")
	del holder[unit.id]
	units[unit.id] = unit
	st.discharge(galaxy, unit)
	text = f"`{unit.id}` {unit.name} was moved to {where}."
	return text, _unit_bridge(unit, text)


def rename_unit(galaxy: Galaxy, unit_id: str, name: str) -> str:
	_, unit = find_unit(galaxy, unit_id)
	name = name.strip()
	_check_unit_name(name)
	old, unit.name = unit.name, name
	return f"`{unit.id}` {old} is now called {name}."


def set_unit_exhausted(galaxy: Galaxy, unit_id: str, exhausted: bool) -> str:
	_, unit = find_unit(galaxy, unit_id)
	unit.exhausted = exhausted
	state = "exhausted" if exhausted else "ready"
	return f"`{unit.id}` {unit.name} is now {state}."


# Stations


def conjure_station(galaxy: Galaxy, ship: Ship, name: str) -> Station:
	name = name.strip()
	if not name:
		raise GameError("The station needs a name.")
	station = Station(id=_new_id(galaxy, ids.STATION, ship), name=name)
	ship.stations[station.id] = station
	return station


def _how_to_move_there(galaxy: Galaxy, ship: Ship, station: Station) -> str:
	"""The council chambers and brig aren't moved by making a station for them."""
	text = ""
	if (
		station.has_rules_of("Council Chamber")
		and galaxy.council_chambers_ship != ship.id
	):
		text += " To move the council chambers there, use /relocate."
	if station.has_rules_of("Brig") and galaxy.brig_ship != ship.id:
		text += " To move the brig there, use /movebrig."
	return text


def duplicate_station(galaxy: Galaxy, station_id: str, ship: Ship) -> str:
	"""/station duplicate: a new station set up just like it, undamaged and ready."""
	_, station = find_station(galaxy, station_id)
	copy = replace(
		deepcopy(station),
		id=_new_id(galaxy, ids.STATION, ship),
		damaged=False,
		exhausted=False,
		activated=False,
		riot=False,
		units_used_this_turn=[],
		patients=[],
	)
	ship.stations[copy.id] = copy
	return (
		f"Duplicated `{station.id}` {station.name} on the {ship.name} as `{copy.id}`."
		+ _how_to_move_there(galaxy, ship, copy)
	)


def rename_station(galaxy: Galaxy, station_id: str, name: str) -> str:
	ship, station = find_station(galaxy, station_id)
	name = name.strip()
	if not name:
		raise GameError("The station needs a name.")
	old = station.name
	station.rename(name)
	text = f"`{station.id}` {old} is now called {name}."
	if station.original_name:
		text += f" It still works as a {station.original_name}."
	else:
		text += _how_to_move_there(galaxy, ship, station)
	return text


def _resource_or_crew(what: str) -> tuple[str, bool]:
	"""The resource or crew keyword, and whether it is a resource."""
	what = what.strip().casefold()
	if not what:
		raise GameError("Give a resource name or crew keyword.")
	return what, what in RESOURCE_NAMES


def set_io(galaxy: Galaxy, station_id: str, direction: str, num: int, what: str) -> str:
	_, station = find_station(galaxy, station_id)
	num = _amount(num)
	what, is_resource = _resource_or_crew(what)
	if direction == "in":
		if is_resource:
			station.input.set(what, num)
		else:
			station.input.crew_keyword, station.input.crew_amount = what, num
	elif direction == "out":
		if not is_resource:
			raise GameError("Outputs can't be crew.")
		station.output.set(what, num)
	else:
		raise GameError("Direction must be in or out.")
	return f"`{station.id}` {station.name}: {direction}put {what} set to {num}."


def set_description(galaxy: Galaxy, station_id: str, text: str, damaged: bool) -> str:
	_, station = find_station(galaxy, station_id)
	if damaged:
		station.damaged_description = text.strip()
		return f"Set the damaged description of `{station.id}` {station.name}."
	station.description = text.strip()
	return f"Set the description of `{station.id}` {station.name}."


def set_repair_cost(galaxy: Galaxy, station_id: str, num: int, what: str) -> str:
	_, station = find_station(galaxy, station_id)
	num = _amount(num)
	what, is_resource = _resource_or_crew(what)
	cost: StationCost = station.repair_cost
	if is_resource:
		cost.set(what, num)
	else:
		cost.crew_keyword, cost.crew_amount = what, num
	return f"`{station.id}` {station.name}: repair cost {what} set to {num}."


CALL_GM = {
	"damaged": (False, True),
	"used": (True, False),
	"any": (True, True),
	"never": (False, False),
}


def set_call_gm(galaxy: Galaxy, station_id: str, when: str) -> str:
	_, station = find_station(galaxy, station_id)
	if when not in CALL_GM:
		raise GameError("Must be damaged, used, any or never.")
	station.alert_gm_on_use, station.alert_gm_on_damage = CALL_GM[when]
	return f"`{station.id}` {station.name} now calls control: {when}."


STATION_FLAGS = ("usable", "reusable", "startofturn")


def set_flag(galaxy: Galaxy, station_id: str, flag: str, value: bool) -> str:
	_, station = find_station(galaxy, station_id)
	if flag not in STATION_FLAGS:
		raise GameError(f"Unknown flag: use one of {', '.join(STATION_FLAGS)}.")
	setattr(station, flag, value)
	return f"`{station.id}` {station.name}: {flag} set to {str(value).lower()}."


MODE_ACTIONS = ("in", "out", "morale", "remove")


def set_mode(
	galaxy: Galaxy,
	station_id: str,
	mode_name: str,
	action: str,
	num: int | None,
	resource: str | None,
) -> str:
	_, station = find_station(galaxy, station_id)
	mode_name = mode_name.strip()
	folded = mode_name.casefold()
	mode = next((m for m in station.modes if m.name.casefold() == folded), None)
	label = f"`{station.id}` {station.name}"
	if action == "remove":
		if mode is None:
			raise GameError(f'{label} has no mode "{mode_name}".')
		station.modes.remove(mode)
		return f'Removed mode "{mode.name}" from {label}.'
	if action not in MODE_ACTIONS:
		raise GameError("Must be in, out, morale or remove.")
	if num is None:
		raise GameError("Give the amount.")
	if not mode_name:
		raise GameError("Give the mode a name.")
	# Check everything before adding a new mode, so a mistake can't leave an empty one.
	if action != "morale":
		if resource is None or resource.casefold() not in RESOURCE_NAMES:
			raise GameError(f"Give a resource: one of {', '.join(RESOURCE_NAMES)}.")
		resource = resource.casefold()
		_amount(num)
	if mode is None:
		mode = StationMode(name=mode_name)
		station.modes.append(mode)
	if action == "morale":
		mode.morale_modifier = num
		return f'{label} mode "{mode.name}": morale modifier set to {num:+d}.'
	assert resource is not None
	target = mode.input if action == "in" else mode.output
	target.set(resource, num)
	return f'{label} mode "{mode.name}": {action}put {resource} set to {num}.'


def destroy_station(galaxy: Galaxy, station_id: str) -> tuple[str, list[Notice]]:
	ship, station = find_station(galaxy, station_id)
	del ship.stations[station.id]
	text = f"`{station.id}` {station.name} has been destroyed."
	notices = [Notice(BRIDGE, text, ship.id)]
	patients = [
		f"`{u.id}` {u.name}" for u in galaxy.iter_units() if u.id in station.patients
	]
	if patients:
		notices.append(
			Notice(
				CONTROL,
				f"`{station.id}` {station.name} on the {ship.name} was destroyed while "
				f"treating {', '.join(patients)}, which won't be healed at the end of "
				"the turn. Decide what happens to it.",
				claim=True,
				links=((BRIDGE, ship.id),),
			)
		)
	return text, notices


# Ships


def free_ship_name(galaxy: Galaxy, name: str, ship: Ship | None = None) -> str:
	"""A name nothing else has (`ship` may keep its own)."""
	name = name.strip()
	if not name:
		raise GameError("The ship needs a name.")
	problem = ship_name_problem(name)
	if problem is not None:
		raise GameError(problem)
	if galaxy.ship_by_name(name) not in (None, ship):
		raise GameError(f'A ship named "{name}" already exists.')
	if galaxy.find_shuttle(name) is not None:
		raise GameError(f'"{name}" is already the name of a shuttle.')
	aegis = galaxy.aegis()
	if name.casefold() == "aegis" and aegis not in (None, ship):
		assert aegis is not None
		raise GameError(
			f"The {aegis.name} has the Aegis' special rules, so no other ship can be "
			"called Aegis."
		)
	return name


def rename_ship(galaxy: Galaxy, ship: Ship, name: str) -> list[Notice]:
	"""/ship rename. The cog renames its crew role and channels."""
	name = free_ship_name(galaxy, name, ship)
	old = ship.name
	if name == old:
		return []
	ship.rename(name)
	# The dead get these roles back, by name, if they're resurrected.
	for player in galaxy.players.values():
		if player.stored_state is not None:
			player.stored_state["roles"] = [
				crew_role_name(name) if role == crew_role_name(old) else role
				for role in player.stored_state.get("roles", [])
			]
	text = f"The {old} is now called the **{name}**."
	return [Notice(HANGAR, text, ship.id), Notice(BRIDGE, text, ship.id)]


def conjure_ship(galaxy: Galaxy, name: str, coordinates: str) -> Ship:
	"""A new empty ship. The cog creates its channels and crew role."""
	name = free_ship_name(galaxy, name)
	coordinates = check_coordinates(coordinates)
	try:
		ship_id = ids.next_ship_id(galaxy)
	except ids.NoFreeIDError as error:
		raise GameError(str(error)) from error
	ship = Ship(id=ship_id, name=name, coordinates=coordinates)
	galaxy.add_ship(ship)
	return ship


def destroy_ship(galaxy: Galaxy, ship: Ship) -> list[Notice]:
	"""Marks the ship destroyed. Nothing is deleted: control moves people as needed."""
	if ship.destroyed:
		raise GameError(f"The {ship.name} is already destroyed.")
	reason = f"the {ship.name} has been destroyed."
	notices = cancel_launches_for_ship(galaxy, ship, reason)
	galaxy.jumps.pop(ship.id, None)
	ship.jumping = False
	destroyed = f"**The {ship.name} has been destroyed.**"
	for other in galaxy.ships_at(ship.coordinates):
		notices.append(Notice(HANGAR, destroyed, other.id))
		notices.append(Notice(BRIDGE, destroyed, other.id))
	notices += combat_notice(galaxy, ship.coordinates, destroyed)
	if galaxy.brig_ship == ship.id:
		notices.append(Notice(BRIG, destroyed))
	if galaxy.council_chambers_ship == ship.id:
		notices.append(Notice(COUNCIL, destroyed))
	people = [
		p
		for p in galaxy.players.values()
		if p.location == ship.id
		or (p.location == LOCATION_BRIG and galaxy.brig_ship == ship.id)
	]
	if people:
		names = ", ".join(
			f"<@{p.discord_user_id}>" + (" (in the brig)" if p.brigged else "")
			for p in people
		)
		notices.append(
			Notice(
				CONTROL,
				f"The {ship.name} has been destroyed with players aboard: {names}. "
				"They can only use /control until you move them.",
				claim=True,
				links=((HANGAR, ship.id),),
			)
		)
	else:
		notices.append(
			Notice(CONTROL, f"The {ship.name} has been destroyed. Nobody was aboard.")
		)
	for coords in galaxy.coordinates.values():
		if coords.locked_down and coords.commanding_ship == ship.id:
			notices.append(
				Notice(
					CONTROL,
					f"The {ship.name} was commanding the lockdown at "
					f"{coords.coordinates}: use /transfercommand to give command to "
					"another ship.",
					claim=True,
					links=((COMBAT, coords.coordinates),),
				)
			)
	aboard = []
	links = []
	if galaxy.council_chambers_ship == ship.id:
		aboard.append("the council chambers (move them with /relocate)")
		links.append((COUNCIL, ""))
	if galaxy.brig_ship == ship.id:
		aboard.append("the brig (move it with /movebrig)")
		links.append((BRIG, ""))
	if aboard:
		notices.append(
			Notice(
				CONTROL,
				f"The destroyed {ship.name} holds " + " and ".join(aboard) + ".",
				claim=True,
				links=tuple(links),
			)
		)
	ship.destroyed = True
	return notices


def set_combat_ship(ship: Ship, combat: bool) -> str:
	if ship.combat_ship == combat:
		raise GameError(
			f"The {ship.name} is {'already' if combat else 'not'} a combat ship."
		)
	ship.combat_ship = combat
	return f"The {ship.name} is {'now' if combat else 'no longer'} a combat ship."


def set_primary_controller(ship: Ship, user_id: int) -> str:
	"""/ship primarycontroller: user_id 0 clears it."""
	if not user_id:
		if not ship.primary_controller:
			raise GameError(f"The {ship.name} has no primary controller.")
		ship.primary_controller = 0
		return f"The {ship.name} no longer has a primary controller."
	if ship.primary_controller == user_id:
		raise GameError(
			f"<@{user_id}> is already the {ship.name}'s primary controller."
		)
	ship.primary_controller = user_id
	return (
		f"<@{user_id}> is now the {ship.name}'s primary controller: they're pinged in "
		"#control-calls when one of its stations is damaged, when it makes its morale "
		"roll and when an action card is played aboard."
	)


def primary_controller_text(ship: Ship) -> str:
	if not ship.primary_controller:
		return f"The {ship.name} has no primary controller."
	return f"The {ship.name}'s primary controller is <@{ship.primary_controller}>."


def set_depot(ship: Ship, depot: bool) -> str:
	if ship.depot == depot:
		raise GameError(f"The {ship.name} is {'already' if depot else 'not'} a depot.")
	ship.depot = depot
	return f"The {ship.name} is {'now' if depot else 'no longer'} a depot."


def check_channels_deletable(galaxy: Galaxy, ship: Ship) -> None:
	"""/ship delete only works on a destroyed ship, and refuses while any living player
	is aboard, fighting from it in combat or launching to it, or while it holds the
	council chambers or the brig: control moves them off first."""
	if not ship.destroyed:
		raise GameError(
			f"The {ship.name} isn't destroyed: only a destroyed ship's channels can be "
			"deleted (/destroyship first)."
		)
	aboard = [
		f"<@{p.discord_user_id}>"
		for p in galaxy.players.values()
		if not p.dead
		and (
			p.location == ship.id
			or (p.location == LOCATION_COMBAT and p.combat_origin_ship == ship.id)
		)
	]
	problems = []
	if aboard:
		problems.append(f"players are aboard or fighting from it ({', '.join(aboard)})")
	if any(launch.destination_id == ship.id for launch in galaxy.launches.values()):
		problems.append("a shuttle is launching to it")
	if galaxy.council_chambers_ship == ship.id:
		problems.append("it holds the council chambers")
	if galaxy.brig_ship == ship.id:
		problems.append("it holds the brig")
	if problems:
		raise GameError(
			f"Can't delete the {ship.name}'s channels: {'; '.join(problems)}. "
			"Move them off it first."
		)


def set_ration_consumption(
	ship: Ship, level: str, num: int | None, resource: str
) -> str:
	"""`num` None makes the level unavailable on this ship."""
	if level not in RATION_LEVELS:
		raise GameError(f"Unknown ration level: use one of {', '.join(RATION_LEVELS)}.")
	if resource not in ("food", "water"):
		raise GameError("The resource must be food or water.")
	# The morale roll falls back to 'none', so it must always be there and free.
	if level == "none" and num != 0:
		raise GameError("The none ration level always costs 0.")
	if num is not None:
		_amount(num)
	setattr(ship.ration_levels[level], resource, num)
	shown = "unavailable" if num is None else str(num)
	return f"The {ship.name}'s {level} {resource} ration is now {shown}."


def set_fuel_consumption(ship: Ship, distance: str, num: int) -> str:
	if distance not in DISTANCES:
		raise GameError("Distance must be short, medium or long.")
	setattr(ship.fuel_consumption, distance, _amount(num))
	return f"The {ship.name} now uses {num} fuel for a {distance} jump."
