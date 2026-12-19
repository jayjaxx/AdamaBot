"""Jumping between coordinates, and isolating ships."""

from dataclasses import dataclass, field

from adama.models.galaxy import Galaxy, Jump
from adama.models.player import LOCATION_COMBAT, Player
from adama.models.ship import DISTANCES, Ship
from adama.rules import (
	BRIDGE,
	COMBAT,
	CONTROL,
	HANGAR,
	PDA,
	GameError,
	Notice,
	isolation,
	sentence,
)
from adama.rules.shuttles import cancel_launches_for_ship, combat_notice
from adama.shipfiles import is_coordinates

JUMP_SECONDS = 15
JUMP_DRIVE = "Jump Drive"
FUEL_STORAGE = "Fuel Storage"
EMERGENCY_JUMP = "To perform an emergency jump, contact control with /control."


class JumpRefused(GameError):
	"""A refused jump that control must still hear about."""

	def __init__(self, message: str, notices: list[Notice]):
		super().__init__(message)
		self.notices = notices


@dataclass
class ShipMoved:
	notices: list[Notice] = field(default_factory=list)
	# Players whose Discord access must be updated (first responders left in combat).
	resync: list[Player] = field(default_factory=list)


def check_coordinates(coordinates: str) -> str:
	coordinates = coordinates.strip()
	if not is_coordinates(coordinates):
		raise GameError("Coordinates must be exactly 5 digits.")
	return coordinates


def _damaged(ship: Ship, name: str) -> list[str]:
	"""The names of the ship's damaged stations with this one's rules."""
	stations = ship.stations.values()
	return list(
		dict.fromkeys(s.name for s in stations if s.has_rules_of(name) and s.damaged)
	)


def _not_here(ship: Ship, coordinates: str) -> str:
	coordinates = check_coordinates(coordinates)
	if coordinates == ship.coordinates:
		raise GameError(
			f"The {ship.name} is already at {coordinates}: pick other coordinates."
		)
	return coordinates


def set_coords(ship: Ship, coordinates: str) -> list[Notice]:
	coordinates = _not_here(ship, coordinates)
	if ship.jumping:
		raise GameError("The ship is jumping. /abort the jump first.")
	ship.next_coordinates = coordinates
	return [Notice(BRIDGE, f"Jump coordinates set to **{coordinates}**.", ship.id)]


def check_coords(ship: Ship) -> str:
	"""Never reveals subbed coordinates."""
	if not ship.next_coordinates:
		return "No jump coordinates are set."
	return f"Jump coordinates: **{ship.next_coordinates}**."


def _destination(ship: Ship) -> str:
	return ship.sabotage_coordinates or ship.next_coordinates


def _fuel_needed(galaxy: Galaxy, ship: Ship, destination: str) -> tuple[str, int]:
	distance = galaxy.get_or_create_coordinates(destination).distance
	return distance, ship.fuel_consumption.get(distance)


def start_jump(
	galaxy: Galaxy, ship: Ship, *, force: bool = False
) -> tuple[Jump, list[Notice]]:
	"""/jump: starts the countdown. The cog finishes it with complete_jump. Control can
	`force` it: whatever state the Jump Drive is in, and without fuel."""
	if ship.destroyed:
		raise GameError(f"The {ship.name} has been destroyed.")
	if not ship.next_coordinates:
		raise GameError("No jump coordinates are set. Use /setcoords.")
	_not_here(ship, ship.next_coordinates)
	if ship.sabotage_coordinates == ship.coordinates:
		ship.sabotage_coordinates = ""  # it's already there
	if not force:
		drives = [s for s in ship.stations.values() if s.has_rules_of(JUMP_DRIVE)]
		if not drives:
			raise GameError(f"The {ship.name} has no Jump Drive.")
		if not any(s.activated for s in drives):
			raise GameError(f"The {drives[0].name} hasn't been activated this turn.")
	if ship.isolated:
		raise GameError(f"{sentence(isolation(ship.name))} Until then it can't jump.")
	if ship.jumping:
		raise GameError(f"The {ship.name} is already jumping.")
	destination = _destination(ship)
	distance, fuel = _fuel_needed(galaxy, ship, destination)
	if ship.resources.fuel < fuel and not force:
		raise JumpRefused(
			f"Not enough fuel: the jump needs {fuel}, the {ship.name} has {ship.resources.fuel}. "
			+ EMERGENCY_JUMP,
			[
				Notice(
					CONTROL,
					f"The {ship.name} tried to jump without enough fuel ({ship.resources.fuel} of {fuel}).",
					claim=True,
					links=((BRIDGE, ship.id),),
				)
			],
		)

	ship.jumping = True
	jump = Jump(ship.id, forced=force)
	galaxy.jumps[ship.id] = jump
	cost = "forced by control, no fuel used" if force else f"{fuel} fuel"
	alert = f"The {ship.name} is preparing to jump to {ship.next_coordinates} ({distance}, {cost})"
	if ship.sabotage_coordinates:
		alert += f", subbed to **{ship.sabotage_coordinates}**"
	damaged = _damaged(ship, JUMP_DRIVE) + _damaged(ship, FUEL_STORAGE)
	if damaged:
		alert += f". Damaged: {', '.join(damaged)}"
	return jump, [
		Notice(
			BRIDGE,
			f"Jump countdown started: jumping in {JUMP_SECONDS} seconds. Use /abort to stop it.",
			ship.id,
		),
		Notice(CONTROL, alert + "."),
		*combat_notice(
			galaxy,
			ship.coordinates,
			f"The {ship.name} is preparing to jump away: it leaves in {JUMP_SECONDS} "
			"seconds.",
		),
	]


def _stop_jump(galaxy: Galaxy, ship: Ship) -> bool:
	running = galaxy.jumps.pop(ship.id, None) is not None or ship.jumping
	ship.jumping = False
	return running


def abort_jump(galaxy: Galaxy, ship: Ship) -> list[Notice]:
	if not ship.jumping:
		raise GameError(f"The {ship.name} isn't jumping.")
	_stop_jump(galaxy, ship)
	return [
		Notice(BRIDGE, "The jump has been aborted.", ship.id),
		Notice(CONTROL, f"The {ship.name}'s jump was aborted."),
		*combat_notice(
			galaxy, ship.coordinates, f"The {ship.name}'s jump was aborted."
		),
	]


def _left_lockdown_alert(
	galaxy: Galaxy, ship: Ship, origin: str, destination: str, left: list[Player]
) -> Notice:
	"""Nobody is pulled out of the combat: control decides what happens to the first
	responders who came from the ship or are its crew. `left`: the commanding ship's
	first responders, left behind in combat."""
	in_combat = [
		p
		for p in galaxy.players.values()
		if p.location == LOCATION_COMBAT and p.combat_origin_ship == ship.id
	]
	crew = [
		p
		for p in galaxy.players.values()
		if p.first_responder and not p.dead and ship.id in p.crew_affiliations
	]

	def names(players: list[Player]) -> str:
		return ", ".join(f"<@{p.discord_user_id}>" for p in players) or "none"

	text = (
		f"The {ship.name} jumped from {origin} to {destination} during the lockdown "
		f"at {origin}. First responders in combat from the {ship.name}: "
		f"{names(in_combat)}. First responders who are its crew: {names(crew)}."
	)
	coords = galaxy.coordinates[origin]
	if coords.commanding_ship == ship.id:
		text += (
			f" **The {ship.name} was commanding the lockdown:** its first responders "
			f"aboard were left behind in combat ({names(left)}). Use /transfercommand "
			"to give command to another ship."
		)
	return Notice(CONTROL, text, claim=True, links=((COMBAT, origin),))


def _leave_commanders_behind(galaxy: Galaxy, ship: Ship, origin: str) -> list[Player]:
	"""The commanding ship's first-responder crew aboard stay in the combat it left."""
	left = [
		p
		for p in galaxy.players.values()
		if p.first_responder
		and not p.dead
		and p.location == ship.id
		and ship.id in p.crew_affiliations
	]
	for player in left:
		player.location = LOCATION_COMBAT
		player.combat_origin_ship = ship.id
		player.combat_coordinates = origin
		player.clearances.clear()
	return left


def move_ship(galaxy: Galaxy, ship: Ship, destination: str, reason: str) -> ShipMoved:
	"""Moves a ship with everything aboard it. Shared by jumps and /teleportship."""
	moved = ShipMoved(cancel_launches_for_ship(galaxy, ship, reason))
	origin = ship.coordinates
	leaving = galaxy.coordinates.get(origin)
	if leaving is not None and leaving.locked_down:
		if leaving.commanding_ship == ship.id:
			moved.resync = _leave_commanders_behind(galaxy, ship, origin)
			moved.notices += [
				Notice(
					PDA,
					f"The {ship.name} jumped away from the lockdown at {origin}: you "
					"stayed behind in the combat.",
					p.id,
				)
				for p in moved.resync
			]
		moved.notices.append(
			_left_lockdown_alert(galaxy, ship, origin, destination, moved.resync)
		)
	galaxy.get_or_create_coordinates(destination)
	ship.coordinates = destination
	moved.notices += combat_notice(
		galaxy, origin, f"The {ship.name} has jumped away.", ping=True
	)
	moved.notices += combat_notice(
		galaxy, destination, f"The {ship.name} has arrived.", ping=True
	)
	for other in galaxy.ships_at(origin):
		for target in (HANGAR, BRIDGE):
			moved.notices.append(
				Notice(target, f"The {ship.name} has jumped away.", other.id)
			)
	for other in galaxy.ships_at(destination):
		if other.id != ship.id:
			moved.notices.append(
				Notice(HANGAR, f"The {ship.name} has arrived.", other.id)
			)
	return moved


def complete_jump(galaxy: Galaxy, jump: Jump) -> ShipMoved | None:
	"""Ends the countdown. None if the jump was aborted or replaced in the meantime."""
	if galaxy.jumps.get(jump.ship_id) is not jump:
		return None
	del galaxy.jumps[jump.ship_id]
	ship = galaxy.ships.get(jump.ship_id)
	if ship is None or not ship.jumping:
		return None
	ship.jumping = False
	destination = _destination(ship)
	_, fuel = _fuel_needed(galaxy, ship, destination)
	if jump.forced:
		fuel = 0
	if ship.resources.fuel < fuel:
		return ShipMoved(
			[
				Notice(
					BRIDGE,
					f"The jump failed: not enough fuel. {EMERGENCY_JUMP}",
					ship.id,
				),
				Notice(
					CONTROL,
					f"The {ship.name}'s jump failed: not enough fuel ({ship.resources.fuel} of {fuel}).",
					claim=True,
					links=((BRIDGE, ship.id),),
				),
				*combat_notice(
					galaxy, ship.coordinates, f"The {ship.name}'s jump failed."
				),
			]
		)
	ship.resources.fuel -= fuel
	moved = move_ship(galaxy, ship, destination, f"the {ship.name} jumped.")
	ship.next_coordinates = ""
	ship.sabotage_coordinates = ""
	done = f"Jump complete: the {ship.name} is now at **{destination}**."
	moved.notices.append(Notice(HANGAR, done, ship.id))
	moved.notices.append(
		Notice(BRIDGE, f"{done} {fuel} fuel used, {ship.resources.fuel} left.", ship.id)
	)
	moved.notices.append(Notice(CONTROL, f"The {ship.name} jumped to {destination}."))
	return moved


def teleport_ship(galaxy: Galaxy, ship: Ship, coordinates: str) -> ShipMoved:
	"""/teleportship: no fuel and no Jump Drive needed."""
	coordinates = check_coordinates(coordinates)
	if ship.coordinates == coordinates:
		raise GameError(f"The {ship.name} is already at {coordinates}.")
	stopped = _stop_jump(galaxy, ship)
	moved = move_ship(galaxy, ship, coordinates, f"control moved the {ship.name}.")
	if stopped:
		moved.notices.append(
			Notice(BRIDGE, "The jump countdown was cancelled by control.", ship.id)
		)
	# It can't jump to where it already is.
	if ship.next_coordinates == coordinates:
		ship.next_coordinates = ""
		moved.notices.append(
			Notice(
				BRIDGE,
				f"The {ship.name} is now at {coordinates}, so its jump coordinates were "
				"cleared.",
				ship.id,
			)
		)
	if ship.sabotage_coordinates == coordinates:
		ship.sabotage_coordinates = ""
	moved.notices.append(
		Notice(HANGAR, f"The {ship.name} is now at **{coordinates}**.", ship.id)
	)
	return moved


def sub_coords(ship: Ship, coordinates: str) -> str:
	ship.sabotage_coordinates = _not_here(ship, coordinates)
	return f"The {ship.name}'s next jump will go to {ship.sabotage_coordinates}. The crew isn't told."


def clear_subbed_coords(ship: Ship) -> str:
	if not ship.sabotage_coordinates:
		raise GameError(f"The {ship.name} has no subbed coordinates.")
	ship.sabotage_coordinates = ""
	return f"Cleared the {ship.name}'s subbed coordinates."


def set_jump_distance(galaxy: Galaxy, coordinates: str, distance: str) -> str:
	coordinates = check_coordinates(coordinates)
	distance = distance.casefold()
	if distance not in DISTANCES:
		raise GameError(f"Distance must be one of: {', '.join(DISTANCES)}.")
	galaxy.get_or_create_coordinates(coordinates).distance = distance
	return f"{coordinates} is now a {distance} jump."


def isolate(galaxy: Galaxy, ship: Ship) -> list[Notice]:
	if ship.isolated:
		raise GameError(f"The {ship.name} is already isolated.")
	ship.isolated = True
	notices = cancel_launches_for_ship(galaxy, ship, isolation(ship.name))
	if _stop_jump(galaxy, ship):
		notices.append(
			Notice(BRIDGE, f"The jump was cancelled: {isolation(ship.name)}", ship.id)
		)
		notices += combat_notice(
			galaxy, ship.coordinates, f"The {ship.name}'s jump was cancelled."
		)
	return notices


def unisolate(ship: Ship) -> None:
	if not ship.isolated:
		raise GameError(f"The {ship.name} isn't isolated.")
	ship.isolated = False


ALL_SHIPS = "all"


def isolation_targets(galaxy: Galaxy, target: str) -> tuple[list[Ship], str]:
	"""/isolate and /unisolate: one ship by name, every ship ("all"), or every ship at
	some coordinates. Destroyed ships are left out of the last two. Returns the ships
	and how to describe the target."""
	target = target.strip()
	if target.casefold() == ALL_SHIPS:
		ships = [s for s in galaxy.ships.values() if not s.destroyed]
		if not ships:
			raise GameError("There are no ships.")
		return ships, "every ship"
	if is_coordinates(target):
		ships = galaxy.ships_at(target)
		if not ships:
			raise GameError(f"There are no ships at {target}.")
		return ships, f"every ship at {target}"
	ship = galaxy.ship_by_name(target)
	if ship is None:
		raise GameError(
			f'There is no ship named "{target}". Give a ship, "all" or 5-digit '
			"coordinates."
		)
	return [ship], f"the {ship.name}"


def set_isolated(
	galaxy: Galaxy, ships: list[Ship], isolated: bool
) -> tuple[list[Notice], list[Ship]]:
	"""Isolates or unisolates the ships, skipping any that already are. Returns the
	notices and the ships changed."""
	changed = [s for s in ships if s.isolated != isolated]
	if not changed:
		if len(ships) == 1:
			state = "already isolated" if isolated else "isn't isolated"
			raise GameError(f"The {ships[0].name} {state}.")
		raise GameError(
			"Those ships are all already isolated."
			if isolated
			else "None of those ships is isolated."
		)
	notices: list[Notice] = []
	for ship in changed:
		if isolated:
			notices += isolate(galaxy, ship)
		else:
			unisolate(ship)
	return notices, changed
