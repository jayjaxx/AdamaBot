"""Text for /status, /fleet and #fleet-status. Pure functions of the game state."""

from adama.models.action_card import ActionCard
from adama.models.galaxy import Galaxy
from adama.models.player import Player
from adama.models.resources import ResourcesContainer, StationCost
from adama.models.ship import Ship
from adama.models.shuttle import Shuttle
from adama.models.station import Station
from adama.rules.stations import SICKBAY


def mention(player: Player) -> str:
	return f"<@{player.discord_user_id}>"


def format_resources(resources: ResourcesContainer) -> str:
	nonzero = resources.nonzero()
	if not nonzero:
		return "nothing"
	return ", ".join(f"{amount} {name}" for name, amount in nonzero.items())


def _crew(keyword: str, amount: int) -> str:
	return f"{amount}× {keyword}" if amount else ""


def _cost(cost: StationCost) -> str:
	crew = _crew(cost.crew_keyword, cost.crew_amount)
	return ", ".join(
		[*([crew] if crew else []), *(f"{a} {r}" for r, a in cost.nonzero().items())]
	)


def station_details(station: Station, start_mark: str = "") -> str:
	"""/status for one station: its line in the bridge status, plus what it does, what
	damage does to it and what it costs to repair."""
	lines = [format_station(station, start_mark)]
	if station.description:
		lines.append(f"  does: {station.description}")
	if station.damaged_description and not station.damaged:
		lines.append(f"  if damaged: {station.damaged_description}")
	lines.append(f"  repair: {_cost(station.repair_cost) or 'free'}")
	return "\n".join(lines)


def format_station(station: Station, start_mark: str = "") -> str:
	"""`start_mark` (bridge status) shows whether a start-of-turn station is done."""
	flags = [
		flag
		for flag, on in (
			("DAMAGED", station.damaged),
			("RIOT", station.riot),
			("exhausted", station.exhausted),
			("unusable", not station.usable),
			("reusable", station.reusable),
			(f"start of turn {start_mark}".strip(), station.startofturn),
		)
		if on
	]
	line = f"`{station.id}` **{station.name}**"
	if flags:
		line += f" [{', '.join(flags)}]"
	if station.patients:
		line += "\n  treating " + ", ".join(f"`{u}`" for u in station.patients)
	if station.usable:
		cost = ", ".join(
			part
			for part in (
				_crew(station.input.crew_keyword, station.input.crew_amount),
				"1 damaged unit" if station.has_rules_of(SICKBAY) else "",
				", ".join(f"{a} {r}" for r, a in station.input.nonzero().items()),
			)
			if part
		)
		if station.modes:
			modes = "; ".join(
				f"{n}. {mode.name}: {format_resources(mode.input)} → {format_resources(mode.output)}"
				+ (
					f" ({mode.morale_modifier:+d} morale)"
					if mode.morale_modifier
					else ""
				)
				for n, mode in enumerate(station.modes, start=1)
			)
			line += f"\n  crew {cost or 'none'} | modes: {modes}"
		else:
			line += (
				f"\n  in: {cost or 'nothing'} | out: {format_resources(station.output)}"
			)
	if station.damaged and station.damaged_description:
		line += f"\n  damage effect: {station.damaged_description}"
	return line


def players_aboard(galaxy: Galaxy, ship: Ship) -> tuple[list[Player], list[Player]]:
	"""(crew, visitors) currently aboard the ship."""
	aboard = [
		p for p in galaxy.players.values() if p.location == ship.id and not p.dead
	]
	crew = [p for p in aboard if ship.id in p.crew_affiliations]
	visitors = [p for p in aboard if ship.id not in p.crew_affiliations]
	return crew, visitors


def shuttle_label(shuttle: Shuttle) -> str:
	flags = [
		name
		for name, on in (
			("launching", shuttle.launching),
			("intercepted", shuttle.intercepted),
			("cleared", shuttle.clearance),
		)
		if on
	]
	return shuttle.name + (f" ({', '.join(flags)})" if flags else "")


def brig_status(galaxy: Galaxy) -> str:
	ship = galaxy.ships.get(galaxy.brig_ship or "")
	prisoners = [p for p in galaxy.players.values() if p.brigged]
	lines = [
		f"# Brig — aboard the {ship.name}" if ship else "# Brig — on no ship",
		"**Currently brigged:** "
		+ (", ".join(f"<@{p.discord_user_id}>" for p in prisoners) or "nobody"),
	]
	return "\n".join(lines)


def hangar_status(galaxy: Galaxy, ship: Ship, *, bridge: bool = False) -> str:
	"""A depot's hangar also shows its resources (the bridge adds them itself)."""
	crew, visitors = players_aboard(galaxy, ship)
	lines = [f"## {ship.name} — {'Bridge' if bridge else 'Hangar'}"]
	if ship.depot and not bridge:
		lines.append(f"**Depot resources:** {format_resources(ship.resources)}")
	lines.append(f"**Crew aboard:** {', '.join(map(mention, crew)) or 'none'}")
	lines.append(f"**Visitors aboard:** {', '.join(map(mention, visitors)) or 'none'}")
	if not ship.shuttles:
		lines.append("**Docked shuttles:** none")
		return "\n".join(lines)
	lines.append("**Docked shuttles:**")
	for shuttle in ship.shuttles.values():
		units_on = ", ".join(f"`{u.id}` {u.name}" for u in shuttle.units.values())
		lines.append(
			f"- {shuttle_label(shuttle)}: {format_resources(shuttle.resources)}"
			+ (f"; units {units_on}" if units_on else "")
		)
	return "\n".join(lines)


def _ration(ship: Ship, resource: str) -> str:
	level = getattr(ship, f"{resource}_ration_level")
	amount = getattr(ship.ration_levels[level], resource)
	return f"{level} ({amount} {resource})"


def card_line(galaxy: Galaxy, card: ActionCard) -> str:
	"""A card with its use, restriction and ability, for the bridge and PDA."""
	if not card.retained:
		use = "single use"
	elif card.once_per_turn:
		use = "once per turn" + (", used this turn" if card.exhausted else "")
	else:
		use = "reusable" + (", used this turn" if card.exhausted else "")
	tags = [use]
	if card.affiliation_restricted:
		tags.append(f"restricted to {_ship_name(galaxy, card.affiliation)} crew")
	line = f"`{card.id}` **{card.name}** ({'; '.join(tags)})"
	return line + (f": {card.description}" if card.description else "")


def bridge_status(galaxy: Galaxy, ship: Ship) -> str:
	lines = [hangar_status(galaxy, ship, bridge=True), ""]

	mods = ship.morale_roll_modifiers
	lines.append(
		f"**Morale:** {ship.morale_level}/10 | **Roll modifiers:** ship {mods.temp:+d} temp, "
		f"{mods.perm:+d} perm; fleet {galaxy.fleet_temp_morale_roll_modifier:+d} temp, "
		f"{galaxy.fleet_perm_morale_roll_modifier:+d} perm"
	)
	lines.append(f"**Resources:** {format_resources(ship.resources)}")
	lines.append(
		f"**Rations:** food {_ration(ship, 'food')}, water {_ration(ship, 'water')}"
	)
	jumping = " (jump countdown running)" if ship.jumping else ""
	lines.append(f"**Jump coordinates:** {ship.next_coordinates or 'not set'}{jumping}")

	lines.append("\n**Stations**")
	lines.extend(
		format_station(station, start_of_turn_mark(galaxy, station))
		for station in ship.stations.values()
	)

	lines.append("\n**Units aboard**")
	units = [
		f"`{u.id}` {u.name}"
		+ (
			""
			if u.affiliation == ship.id
			else f" ({_ship_name(galaxy, u.affiliation)})"
		)
		+ (" [DAMAGED]" if u.damaged else "")
		+ (" [exhausted]" if u.exhausted else "")
		for u in ship.units.values()
	]
	lines.extend(units or ["none"])

	lines.append("\n**Unclaimed action cards**")
	cards = [card_line(galaxy, c) for c in ship.action_cards.values()]
	lines.extend(cards or ["none"])
	return "\n".join(lines)


def _ship_name(galaxy: Galaxy, ship_id: str | None) -> str:
	if ship_id is None or ship_id not in galaxy.ships:
		return "nowhere"
	return galaxy.ships[ship_id].name


def location_name(galaxy: Galaxy, player: Player) -> str:
	if player.location == "combat":
		where = f" at {player.combat_coordinates}" if player.combat_coordinates else ""
		return f"combat{where} (from {_ship_name(galaxy, player.combat_origin_ship)})"
	if player.location == "brig":
		return "the brig"
	return _ship_name(galaxy, player.location or None)


def pda_status(galaxy: Galaxy, player: Player) -> str:
	health = [
		state
		for state, on in (
			("dead", player.dead),
			("brigged", player.brigged),
			("wounded", player.wounded),
		)
		if on
	]
	offices = [
		office
		for office, on in (
			("President", player.president),
			("Councillor", player.councillor),
			("Battlemap observer", player.battlemap_observer),
			("First responder", player.first_responder),
			("Press", player.press),
		)
		if on
	]
	crews = ", ".join(
		_ship_name(galaxy, ship_id) for ship_id in player.crew_affiliations
	)
	clearances = ", ".join(
		shuttle.name
		for _, shuttle in galaxy.iter_shuttles()
		if shuttle.id in player.clearances
	)
	cards = [card_line(galaxy, c) for c in player.action_cards.values()]
	lines = [
		"## PDA",
		f"**Health:** {', '.join(health) or 'healthy'}",
		f"**Location:** {location_name(galaxy, player)}",
		f"**Crew of:** {crews or 'none'}",
		f"**Offices:** {', '.join(offices) or 'none'}",
		f"**Clearances:** {clearances or 'none'}",
		*(["**You are a wolf.** 🐺"] if player.wolf else []),
		"**Action cards:**",
		*(cards or ["none"]),
	]
	return "\n".join(lines)


def fleet_list(galaxy: Galaxy, coordinates: str) -> str:
	ships = galaxy.ships_at(coordinates)
	lines = [f"**Ships at {coordinates}:**"]
	lines.extend(f"`{ship.id}` {ship.name}" for ship in ships)
	if not ships:
		lines.append("none")
	return "\n".join(lines)


def start_of_turn_mark(galaxy: Galaxy, station: Station) -> str:
	"""✅ activated, ⏳ activated late (during a lockdown), ❌ not yet."""
	if station.id in galaxy.late_activations:
		return "⏳"
	return "✅" if station.activated else "❌"


def fleet_status(galaxy: Galaxy) -> str:
	"""The summary kept up to date in #fleet-status."""
	return (
		f"# Fleet status — {galaxy.state}, turn {galaxy.turn_number}\n"
		+ _fleet_overview(galaxy)
	)


def round_record(galaxy: Galaxy, title: str) -> str:
	"""One turn's entry in the fleet record: the fleet as it stood, and what happened."""
	events = [f"- {event}" for event in galaxy.turn_events] or ["none"]
	return "\n".join([f"# {title}", _fleet_overview(galaxy), "\n**Events**", *events])


def _fleet_overview(galaxy: Galaxy) -> str:
	lines: list[str] = []
	lines.append(
		f"Fleet morale roll modifiers: {galaxy.fleet_temp_morale_roll_modifier:+d} temp, "
		f"{galaxy.fleet_perm_morale_roll_modifier:+d} perm"
	)
	lines.append(
		f"Council chambers: {_ship_name(galaxy, galaxy.council_chambers_ship)}"
		f"{' (sealed)' if galaxy.council_sealed else ''} | Brig: {_ship_name(galaxy, galaxy.brig_ship)}"
	)
	for coordinates in sorted(galaxy.coordinates):
		coords = galaxy.coordinates[coordinates]
		ships = galaxy.ships_at(coordinates)
		if not ships:
			continue
		header = f"\n## {coordinates} ({coords.distance})"
		if coords.locked_down:
			header += " — LOCKDOWN"
			if coords.commanding_ship in galaxy.ships:
				header += (
					f", commanded by the {galaxy.ships[coords.commanding_ship].name}"
				)
		lines.append(header)
		for n, ship in enumerate(ships):
			if n:
				lines.append("")  # a blank line between ships
			flags = [
				f
				for f, on in (
					("combat ship", ship.combat_ship),
					("depot", ship.depot),
					("isolated", ship.isolated),
					("jumping", ship.jumping),
				)
				if on
			]
			damaged = sum(1 for s in ship.stations.values() if s.damaged)
			riots = sum(1 for s in ship.stations.values() if s.riot)
			food = ship.food_ration_level
			water = ship.water_ration_level
			lines.append(
				f"**{ship.name}** `{ship.id}` morale {ship.morale_level}/10"
				f"{' (rolled)' if ship.morale_rolled_this_turn else ''}"
				f" | rations {food}/{water} | {damaged} damaged, {riots} riots"
				+ (f" [{', '.join(flags)}]" if flags else "")
			)
			lines.append(f"  resources: {format_resources(ship.resources)}")
			start = [s for s in ship.stations.values() if s.startofturn]
			if start:
				lines.append(
					"  start of turn: "
					+ ", ".join(
						f"`{s.id}` {s.name} {start_of_turn_mark(galaxy, s)}"
						for s in start
					)
				)
			if ship.id in galaxy.morale_results:
				lines.append(f"  last morale roll ({galaxy.morale_results[ship.id]})")
	return "\n".join(lines)


def ship_summary(ship: Ship) -> str:
	return (
		f"**{ship.name}** `{ship.id}` at {ship.coordinates}: {len(ship.stations)} stations, "
		f"{len(ship.units)} units, {len(ship.action_cards)} action cards, {len(ship.shuttles)} shuttles"
	)


def split_message(text: str, limit: int = 2000) -> list[str]:
	"""Splits text into Discord-sized chunks, at line breaks (or else spaces) where
	possible."""
	chunks: list[str] = []
	current = ""
	for line in text.split("\n"):
		while len(line) > limit:
			if current:
				chunks.append(current)
				current = ""
			space = line.rfind(" ", limit // 2, limit)
			cut = space if space != -1 else limit
			chunks.append(line[:cut])
			line = line[cut:].removeprefix(" ")
		candidate = f"{current}\n{line}" if current else line
		if len(candidate) > limit:
			chunks.append(current)
			current = line
		else:
			current = candidate
	if current:
		chunks.append(current)
	return chunks
