"""Lockdowns, observers, first responders, units on shuttles and control's editing."""

import random

import pytest
from test_ship_rules import galaxy
from test_travel_rules import aboard

from adama.access import READ_ONLY, VOICE, player_access
from adama.models.galaxy import Launch
from adama.models.player import LOCATION_COMBAT
from adama.rules import BRIDGE, CONTROL, COUNCIL, COUNCILLORS, CREWS, HANGAR, PDA
from adama.rules import GameError
from adama.rules import combat
from adama.rules import editing
from adama.rules import jumps
from adama.rules import players as pl
from adama.rules import shuttles as sh

AEGIS = "0100"


def test_lockdown_stops_travel_and_summons_responders():
	g = galaxy()
	aegis = g.ships[AEGIS]
	commander = aboard(g, AEGIS)
	commander.first_responder = True
	other = aboard(g, "0200", "0003")  # a first responder aboard the Dione
	other.first_responder = True
	pilot = aboard(g, AEGIS, "0002")
	sh.launch(g, pilot, aegis, "Cyclops", "Dione")
	coords, change = combat.lockdown(g, "12903", aegis)
	assert coords.locked_down and coords.commanding_ship == AEGIS and not g.launches
	pings = {n.id: n for n in change.notices if n.target == PDA}
	assert set(pings) == {"0001", "0003"} and all(n.ping for n in pings.values())
	assert "/travel combat" in pings["0003"].text
	assert "/travel combat" not in pings["0001"].text
	assert "already see" in pings["0001"].text and "already" not in pings["0003"].text
	with pytest.raises(GameError, match="should already see the combat channels"):
		pl.travel(g, commander, "combat")
	at_aegis = {n.id for n in change.notices if n.target in (HANGAR, BRIDGE)}
	assert {n.target for n in change.notices if n.id == AEGIS} >= {HANGAR, BRIDGE}
	assert at_aegis == {s.id for s in g.ships_at("12903")}
	assert any(n.target == COUNCIL for n in change.notices)  # chambers on the Dione
	shared = [
		n
		for n in change.notices
		if "Nobody can travel" in n.text and n.target in (HANGAR, BRIDGE, COUNCIL)
	]
	assert shared and not any(n.everyone for n in change.notices)
	assert {n.roles for n in shared if n.target != COUNCIL} == {CREWS}
	assert [n.roles for n in shared if n.target == COUNCIL] == [COUNCILLORS]
	[to_control] = [
		n for n in change.notices if n.target == CONTROL and "commanded by" in n.text
	]
	assert to_control.ping
	assert commander in change.resync and other not in change.resync
	with pytest.raises(GameError, match="lockdown"):
		pl.travel(g, pilot, "Dione")
	with pytest.raises(GameError, match="already in lockdown"):
		combat.lockdown(g, "12903", aegis)
	with pytest.raises(GameError, match="No ships"):
		combat.lockdown(g, "00000", None)
	elsewhere = editing.conjure_ship(g, "Pegasus", "44444")
	with pytest.raises(GameError, match="name the ship commanding"):
		combat.lockdown(g, "44444", None)
	_, change = combat.lockdown(g, "44444", aegis)  # may command from elsewhere
	assert not any(n.target == COUNCIL for n in change.notices)
	assert {n.id for n in change.notices if n.target == HANGAR} == {elsewhere.id}

	coords.combat_text_channel_id, coords.combat_voice_channel_id = 501, 502
	# Commanding ship's crew see the combat from aboard; others must travel.
	assert player_access(g, commander)[502] == VOICE
	assert 502 not in player_access(g, other)
	pl.travel(g, other, "combat")
	assert other.location == LOCATION_COMBAT and player_access(g, other)[502] == VOICE


def test_ending_lockdowns_returns_combat_players():
	g = galaxy()
	responder = aboard(g, "0200")
	responder.first_responder = True
	watcher = aboard(g, "0200", "0002")
	coords, _ = combat.lockdown(g, "12903", g.ships[AEGIS])
	coords.combat_text_channel_id, coords.combat_voice_channel_id = 501, 502
	combat.set_observer(g, None, watcher, True)
	assert player_access(g, watcher)[501] == READ_ONLY
	pl.travel(g, responder, "combat")

	change = combat.end_lockdown(g, None)
	assert any(n.target == COUNCIL for n in change.notices)
	shared = [
		n
		for n in change.notices
		if "has ended" in n.text and n.target in (HANGAR, BRIDGE, COUNCIL)
	]
	assert shared and not any(n.everyone for n in change.notices)
	assert {n.roles for n in shared if n.target != COUNCIL} == {CREWS}
	assert [n.roles for n in shared if n.target == COUNCIL] == [COUNCILLORS]
	[to_control] = [
		n for n in change.notices if n.target == CONTROL and "ended" in n.text
	]
	assert to_control.ping
	assert not to_control.claim  # nobody to place
	assert not coords.locked_down and change.deleted_channels == [501, 502]
	assert coords.commanding_ship is None
	assert responder.location == "0200" and responder in change.resync
	assert responder.combat_coordinates is None
	assert watcher in change.resync and 501 not in player_access(g, watcher)
	with pytest.raises(GameError, match="No lockdown"):
		combat.end_lockdown(g, None)
	with pytest.raises(GameError, match="isn't in lockdown"):
		combat.end_lockdown(g, "12903")


def test_jumping_away_leaves_first_responders_and_alerts_control():
	g = galaxy()
	aegis, dione = g.ships[AEGIS], g.ships["0200"]
	commander = aboard(g, AEGIS)
	commander.first_responder = True
	fighter = aboard(g, "0200", "0002")
	fighter.first_responder = True
	coords, _ = combat.lockdown(g, "12903", aegis)
	coords.combat_text_channel_id, coords.combat_voice_channel_id = 501, 502
	pl.travel(g, fighter, "combat")

	moved = jumps.teleport_ship(g, dione, "55555")
	alert = next(n for n in moved.notices if n.target == CONTROL)
	assert alert.claim and "<@2>" in alert.text and "commanding" not in alert.text
	assert fighter.location == LOCATION_COMBAT  # still fighting at 12903
	assert player_access(g, fighter)[502] == VOICE
	with pytest.raises(GameError, match="can't leave until it ends"):
		pl.travel(g, fighter, "Aegis")

	crew = aboard(g, AEGIS, "0004")  # ordinary crew jump away with the ship
	moved = jumps.teleport_ship(g, aegis, "66666")
	alert = next(n for n in moved.notices if n.target == CONTROL)
	assert "left behind in combat (<@1>)" in alert.text
	assert "/transfercommand" in alert.text
	assert commander in moved.resync and crew not in moved.resync
	assert commander.location == LOCATION_COMBAT and crew.location == AEGIS
	assert commander.combat_coordinates == "12903"
	assert player_access(g, commander)[502] == VOICE

	lucas = g.ships_at("12903")[0]
	text, change = combat.transfer_command(g, "12903", lucas)
	assert coords.commanding_ship == lucas.id

	# Both the Dione and the Aegis left: the Aegis lost command, but the Dione's
	# fighter now goes to the commanding Lucas.
	change = combat.end_lockdown(g, "12903")
	assert fighter.location == lucas.id
	# The commander's own ship (the Aegis) left; the Lucas commands and is still
	# here, so they go there too.
	assert commander.location == lucas.id
	alert = next(n for n in change.notices if n.target == CONTROL and n.claim)
	assert "now aboard the" in alert.text and "Aegis Crew" in alert.text
	with pytest.raises(GameError, match="isn't in lockdown"):
		combat.transfer_command(g, "12903", lucas)


def test_nobody_to_take_them_leaves_players_for_control():
	g = galaxy()
	aegis = g.ships[AEGIS]
	commander = aboard(g, AEGIS)
	commander.first_responder = True
	coords, _ = combat.lockdown(g, "12903", aegis)
	jumps.teleport_ship(g, aegis, "66666")  # leaves the commander behind
	change = combat.end_lockdown(g, "12903")
	assert commander.location == ""  # for control to place
	alert = next(n for n in change.notices if n.target == CONTROL and n.claim)
	assert "/teleportplayer" in alert.text and "<@1>" in alert.text


def test_lockdown_readiness_report():
	g = galaxy()
	ready = aboard(g, "0200")
	ready.first_responder = True
	hurt = aboard(g, "0200", "0002")
	hurt.first_responder = hurt.wounded = True
	away = aboard(g, "0200", "0003")
	away.first_responder = True
	g.ships["0200"].coordinates = "12903"
	g.ships["0300"].coordinates = "55555"
	away.location = "0300"
	_, change = combat.lockdown(g, "12903", g.ships[AEGIS])
	report = next(n for n in change.notices if "can't /travel combat" in n.text)
	assert report.claim and "<@1>" not in report.text
	assert "<@2> (wounded)" in report.text and "<@3> (aboard the" in report.text
	assert "Combat ships here with no first responder in their crew:" in report.text
	# Only combat ships at the coordinates: the Dione has one, the Lucas isn't a
	# combat ship, and the Icebreaker (moved away) isn't here.
	assert "Aegis" in report.text and "Dione" not in report.text
	assert "Lucas" not in report.text and "Icebreaker." not in report.text


def test_destroying_the_commanding_ship_alerts_control():
	g = galaxy()
	combat.lockdown(g, "12903", g.ships[AEGIS])
	notices = editing.destroy_ship(g, g.ships[AEGIS])
	assert any(n.target == CONTROL and "/transfercommand" in n.text for n in notices)
	editing.conjure_ship(g, "Pegasus", "44444")
	with pytest.raises(GameError, match="destroyed"):
		combat.lockdown(g, "44444", g.ships[AEGIS])


def test_combat_players_whose_ship_left_land_on_the_commanding_ship():
	g = galaxy()
	aegis, dione = g.ships[AEGIS], g.ships["0200"]
	fighter = aboard(g, "0200", "0002")
	fighter.first_responder = True
	stayer = aboard(g, "1000", "0003")  # the Salvador stays at the combat
	stayer.first_responder = True
	combat.lockdown(g, "12903", aegis)
	pl.travel(g, fighter, "combat")
	pl.travel(g, stayer, "combat")
	jumps.teleport_ship(g, dione, "55555")

	change = combat.end_lockdown(g, "12903")
	assert fighter.location == AEGIS and stayer.location == "1000"
	alert = next(n for n in change.notices if n.target == CONTROL and n.claim)
	assert "<@2>" in alert.text and "Dione Crew" in alert.text
	assert "<@3>" not in alert.text  # their ship never left


def test_observers_need_an_aegis_first_responder():
	g = galaxy()
	target = aboard(g, "0200", "0002")
	outsider = aboard(g, "0200", "0003")
	outsider.first_responder = True
	with pytest.raises(GameError, match="crew of the Aegis"):
		combat.set_observer(g, outsider, target, True)
	responder = aboard(g, AEGIS)
	responder.first_responder = True
	combat.set_observer(g, responder, target, True)
	assert target.battlemap_observer
	with pytest.raises(GameError, match="already an observer"):
		combat.set_observer(g, responder, target, True)
	combat.set_observer(g, responder, target, False)
	assert not target.battlemap_observer


def test_first_responder_flag():
	g = galaxy()
	p = aboard(g, AEGIS)
	combat.set_first_responder(p, True)
	assert p.first_responder
	with pytest.raises(GameError, match="already"):
		combat.set_first_responder(p, True)
	combat.set_first_responder(p, False)
	with pytest.raises(GameError, match="isn't"):
		combat.set_first_responder(p, False)


def test_loading_units_onto_shuttles():
	g = galaxy()
	aegis = g.ships[AEGIS]
	crew = aboard(g, AEGIS)
	visitor = aboard(g, AEGIS, "0002", crew=False)
	unit_id = next(iter(aegis.units))
	with pytest.raises(GameError, match="Only crew of the Aegis"):
		combat.load_unit(g, visitor, aegis, unit_id, "Cyclops")
	combat.load_unit(g, crew, aegis, unit_id, "Cyclops")
	assert unit_id in aegis.shuttles["0101"].units
	combat.unload_unit(g, visitor, aegis, unit_id)  # anyone may unload any unit
	assert unit_id in aegis.units
	aegis.units[unit_id].exhausted = True
	with pytest.raises(GameError, match="exhausted"):
		combat.load_unit(g, crew, aegis, unit_id, "Cyclops")


def test_unit_editing():
	g = galaxy()
	aegis = g.ships[AEGIS]
	unit = editing.conjure_unit(g, "Marine Squad", aegis)
	assert unit.id == "9970" and unit.id in g.used_unit_ids
	editing.damage_unit(g, unit.id)
	assert unit.damaged
	editing.heal_unit(g, unit.id)
	with pytest.raises(GameError, match="isn't damaged"):
		editing.heal_unit(g, unit.id)
	editing.defect_unit(g, unit.id, g.ships["0200"])
	editing.rename_unit(g, unit.id, "Pilot Squad")
	editing.set_unit_exhausted(g, unit.id, True)
	assert unit.affiliation == "0200" and unit.name == "Pilot Squad" and unit.exhausted
	editing.damage_unit(g, unit.id)
	text, _ = editing.damage_unit(g, unit.id)
	assert "destroyed" in text
	with pytest.raises(GameError, match="no unit"):
		editing.find_unit(g, unit.id)


def test_station_editing():
	g = galaxy()
	station = editing.conjure_station(g, g.ships[AEGIS], "Laser Grid")
	sid = station.id
	editing.set_io(g, sid, "in", 2, "ore")
	editing.set_io(g, sid, "in", 1, "Pilot")
	editing.set_io(g, sid, "out", 3, "fuel")
	assert station.input.ore == 2 and station.output.fuel == 3
	assert (station.input.crew_keyword, station.input.crew_amount) == ("pilot", 1)
	with pytest.raises(GameError, match="Outputs can't be crew"):
		editing.set_io(g, sid, "out", 1, "team")
	with pytest.raises(GameError, match="negative"):
		editing.set_io(g, sid, "in", -1, "ore")
	editing.set_repair_cost(g, sid, 2, "materials")
	editing.set_call_gm(g, sid, "any")
	editing.set_flag(g, sid, "reusable", True)
	assert station.repair_cost.materials == 2 and station.reusable
	assert station.alert_gm_on_use and station.alert_gm_on_damage
	editing.set_mode(g, sid, "Burst", "out", 5, "fuel")
	editing.set_mode(g, sid, "burst", "morale", -1, None)
	assert station.modes[0].output.fuel == 5 and station.modes[0].morale_modifier == -1
	editing.set_mode(g, sid, "Burst", "remove", None, None)
	assert not station.modes
	editing.destroy_station(g, sid)
	assert sid not in g.ships[AEGIS].stations


def test_ship_editing():
	g = galaxy()
	ship = editing.conjure_ship(g, "Pegasus", "44444")
	assert ship.id in g.ships and "44444" in g.coordinates
	with pytest.raises(GameError, match="already exists"):
		editing.conjure_ship(g, "pegasus", "44444")
	editing.set_ration_consumption(ship, "low", None, "food")
	editing.set_fuel_consumption(ship, "long", 7)
	assert ship.ration_levels["low"].food is None and ship.fuel_consumption.long == 7

	aegis = g.ships[AEGIS]
	jumps.set_coords(aegis, "55555")
	aegis.resources.fuel = 99
	aegis.stations["0126"].activated = True  # the Jump Drive has been activated
	jumps.start_jump(g, aegis)
	notices = editing.destroy_ship(g, aegis)
	assert aegis.destroyed and not aegis.jumping and not g.jumps
	assert any(n.id == AEGIS for n in notices)
	with pytest.raises(GameError, match="already destroyed"):
		editing.destroy_ship(g, aegis)


def test_start_of_turn_station_during_a_lockdown_is_late():
	from adama.rules import CONTROL
	from adama.rules import stations as st
	from adama.rules import turns
	from adama.status import fleet_status

	g = galaxy()
	aegis = g.ships[AEGIS]
	drive = aegis.stations["0126"]  # Jump Drive, a start-of-turn station
	assert drive.startofturn
	notices = st.activate(aegis, drive.id, None, None, "@me", late=g.late_activations)
	assert g.late_activations == {"0126"}
	assert any(n.target == CONTROL and n.claim for n in notices)
	assert "`0126` Jump Drive ⏳" in fleet_status(g)
	turns.end_turn(g)
	turns.end_turn(g)  # the first is refused: no morale rolls
	assert not g.late_activations
	assert "`0126` Jump Drive ❌" in fleet_status(g)
	notices = st.activate(aegis, drive.id, None, None, "@me")
	assert not any(n.target == CONTROL for n in notices)
	assert "`0126` Jump Drive ✅" in fleet_status(g)


def test_destroyed_ships_refuse_players_and_alert_about_chambers_and_brig():
	from adama.bot import destroyed_reason
	from adama.rules import council

	g = galaxy()
	aegis, dione = g.ships[AEGIS], g.ships["0200"]
	aboard_aegis = aboard(g, AEGIS)
	notices = editing.destroy_ship(g, aegis)  # the brig is aboard the Aegis
	alert = next(n for n in notices if "holds" in n.text)
	assert "/movebrig" in alert.text and "/relocate" not in alert.text
	assert "control should be on their way" in destroyed_reason(
		g, aboard_aegis, "status"
	)
	assert destroyed_reason(g, aboard_aegis, "control") is None
	notices = editing.destroy_ship(g, dione)  # the chambers are aboard the Dione
	assert any("/relocate" in n.text for n in notices if "holds" in n.text)
	council.relocate(g, None, g.ships["1000"])  # control may move the chambers
	assert g.council_chambers_ship == "1000"


def test_wounded_combat_players_are_left_for_control():
	g = galaxy()
	fighter = aboard(g, "0200")
	fighter.first_responder = True
	combat.lockdown(g, "12903", g.ships[AEGIS])
	pl.travel(g, fighter, "combat")
	fighter.wounded = True
	change = combat.end_lockdown(g, "12903")
	assert fighter.location == ""
	alert = next(n for n in change.notices if n.target == CONTROL and n.claim)
	assert "<@1>" in alert.text and "wounded" in alert.text
	pda = next(n for n in change.notices if n.target == PDA and n.id == fighter.id)
	assert "Sickbay" in pda.text and "/control" in pda.text


def test_start_of_turn_reminder_reaches_crews():
	from adama.rules import BROADCAST
	from adama.rules import stations as st
	from adama.rules import turns
	from adama.status import bridge_status

	g = galaxy()
	aegis = g.ships[AEGIS]
	assert "Jump Drive** [start of turn ❌]" in bridge_status(g, aegis)
	st.activate(aegis, "0126", None, None, "@me")
	assert "Jump Drive** [exhausted, start of turn ✅]" in bridge_status(g, aegis)
	turns.end_turn(g)
	ended = turns.end_turn(g)  # the first is refused: no morale rolls
	broadcast = next(n for n in ended.notices if n.target == BROADCAST)
	assert "start-of-turn stations" in broadcast.text


def test_unit_teleport_and_crew_errors():
	from adama.rules import stations as st

	g = galaxy()
	aegis = g.ships[AEGIS]
	unit_id = next(iter(aegis.units))
	text, notices = editing.teleport_unit(g, unit_id, "Dione")
	assert unit_id in g.ships["0200"].units and unit_id not in aegis.units
	assert g.ships["0200"].units[unit_id].affiliation == AEGIS
	assert notices[0].target == BRIDGE and notices[0].id == AEGIS
	editing.teleport_unit(g, unit_id, "Cyclops")  # a shuttle
	assert unit_id in aegis.shuttles["0101"].units
	with pytest.raises(GameError, match="already aboard"):
		editing.teleport_unit(g, unit_id, "Cyclops")
	with pytest.raises(GameError, match="no ship or shuttle"):
		editing.teleport_unit(g, unit_id, "Nowhere")
	with pytest.raises(GameError, match="choose_crew set to true"):
		st.pick_crew(aegis, "team", 99, None)


def test_combat_ship_flag():
	g = galaxy()
	combat_ships = {s.name for s in g.ships.values() if s.combat_ship}
	assert combat_ships == {"Aegis", "Dione", "Icebreaker", "Quellon", "Vulcan"}
	lucas = g.ships["0600"]
	editing.set_combat_ship(lucas, True)
	assert lucas.combat_ship
	with pytest.raises(GameError, match="already a combat ship"):
		editing.set_combat_ship(lucas, True)
	editing.set_combat_ship(lucas, False)
	with pytest.raises(GameError, match="not a combat ship"):
		editing.set_combat_ship(lucas, False)


def test_depot_flag():
	g = galaxy()
	assert not any(s.depot for s in g.ships.values())
	lucas = g.ships["0600"]
	editing.set_depot(lucas, True)
	assert lucas.depot
	assert type(lucas).from_dict(lucas.id, lucas.to_dict()).depot
	with pytest.raises(GameError, match="already a depot"):
		editing.set_depot(lucas, True)
	editing.set_depot(lucas, False)
	with pytest.raises(GameError, match="not a depot"):
		editing.set_depot(lucas, False)


def test_ship_channels_are_only_deleted_when_destroyed_and_empty():
	g = galaxy()
	lucas = g.ships["0600"]
	with pytest.raises(GameError, match="isn't destroyed"):
		editing.check_channels_deletable(g, lucas)
	lucas.destroyed = True
	editing.check_channels_deletable(g, lucas)
	player = aboard(g, "0600")
	with pytest.raises(GameError, match="players are aboard"):
		editing.check_channels_deletable(g, lucas)
	player.location, player.combat_origin_ship = LOCATION_COMBAT, "0600"
	with pytest.raises(GameError, match="fighting from it"):
		editing.check_channels_deletable(g, lucas)
	player.dead = True
	editing.check_channels_deletable(g, lucas)
	g.launches["0101"] = Launch("0101", "0002", AEGIS, "0600")
	with pytest.raises(GameError, match="launching to it"):
		editing.check_channels_deletable(g, lucas)
	g.launches.clear()
	g.brig_ship = lucas.id
	g.council_chambers_ship = lucas.id
	with pytest.raises(GameError, match="council chambers; it holds the brig"):
		editing.check_channels_deletable(g, lucas)


def test_deleted_channels_keep_only_the_crew_role():
	g = galaxy()
	g.discord.ship_channels["0600"] = {"category": 1, "hangar": 2, "role": 3}
	assert not g.discord.channels_deleted("0600")
	g.discord.ship_channels["0600"] = {"role": 3}
	assert g.discord.channels_deleted("0600")
	assert g.discord.channels_deleted("0100")  # no record: creating them failed


def test_destroying_a_ship_lists_who_is_aboard():
	g = galaxy()
	aboard(g, "0200", "0005")
	prisoner = aboard(g, "0300", "0006")
	from adama.rules import characters as chars

	chars.brig(g, prisoner)  # the brig is on the Aegis
	notices = editing.destroy_ship(g, g.ships["0200"])
	call = next(
		n for n in notices if n.target == CONTROL and "players aboard" in n.text
	)
	assert call.claim and "<@5>" in call.text and "<@6>" not in call.text
	notices = editing.destroy_ship(g, g.ships[AEGIS])
	call = next(
		n for n in notices if n.target == CONTROL and "players aboard" in n.text
	)
	assert "<@6> (in the brig)" in call.text
	notices = editing.destroy_ship(g, g.ships["0600"])  # the Lucas: nobody aboard
	assert any("Nobody was aboard" in n.text and not n.claim for n in notices)


def test_loading_several_units_is_all_or_nothing():
	g = galaxy()
	aegis = g.ships[AEGIS]
	crew = aboard(g, AEGIS)
	first, second = list(aegis.units)[:2]
	with pytest.raises(GameError, match="no unit `9999`"):
		combat.load_units(g, crew, aegis, [first, "9999"], "Cyclops")
	assert first in aegis.units
	notices = combat.load_units(g, crew, aegis, [first, second], "Cyclops")
	assert len(notices) == 1 and first in notices[0].text and second in notices[0].text
	combat.unload_units(g, crew, aegis, [first, second])
	assert {first, second} <= set(aegis.units)


def test_damage_takes_stations_units_and_ships():
	g = galaxy()
	aegis = g.ships[AEGIS]
	unit = next(iter(aegis.units.values()))
	text, _ = editing.damage(g, unit.id, random.Random())
	assert unit.damaged and "damaged" in text
	text, _ = editing.damage(g, "0129", random.Random())
	assert aegis.stations["0129"].damaged and "0129" in text
	editing.damage(g, "Aegis", random.Random())
	with pytest.raises(GameError, match="no station or unit"):
		editing.damage(g, "4242", random.Random())


def test_misleading_team_names_are_refused():
	g = galaxy()
	aegis = g.ships[AEGIS]
	with pytest.raises(GameError, match='must not contain "team"'):
		editing.conjure_unit(g, "Marine Team", aegis)
	unit = editing.conjure_unit(g, "Marine Squad", aegis)
	with pytest.raises(GameError, match='must not contain "team"'):
		editing.rename_unit(g, unit.id, "Fighter Team")
	assert unit.name == "Marine Squad"


def test_failed_station_mode_leaves_nothing_behind():
	g = galaxy()
	station = editing.conjure_station(g, g.ships[AEGIS], "Laser Grid")
	with pytest.raises(GameError, match="Give a resource"):
		editing.set_mode(g, station.id, "Ore", "in", 2, None)
	with pytest.raises(GameError, match="negative"):
		editing.set_mode(g, station.id, "Ore", "in", -1, "ore")
	assert station.modes == []


def test_none_rations_always_cost_nothing():
	g = galaxy()
	ship = g.ships[AEGIS]
	for num in (3, None):
		with pytest.raises(GameError, match="always costs 0"):
			editing.set_ration_consumption(ship, "none", num, "food")
	editing.set_ration_consumption(ship, "none", 0, "food")


def test_a_unit_listed_twice_is_only_damaged_once():
	g = galaxy()
	aegis = g.ships[AEGIS]
	hangar = aegis.stations["0128"]  # Hangar Bay: reusable
	hangar.units_used_this_turn = ["0170", "0170"]
	editing.damage(g, hangar.id, random.Random(0))
	assert aegis.units["0170"].damaged


def test_combat_channels_hear_ships_jump_away_and_arrive():
	from test_travel_rules import ready_to_jump

	from adama.rules import COMBAT

	def heard(notices):
		return [(n.id, n.text, n.ping) for n in notices if n.target == COMBAT]

	g = galaxy()
	aegis = ready_to_jump(g)
	origin = aegis.coordinates
	# Nothing without a lockdown.
	_, notices = jumps.start_jump(g, aegis)
	assert heard(notices) == [] and heard(jumps.abort_jump(g, aegis)) == []

	for coordinates in (origin, "55555"):
		g.get_or_create_coordinates(coordinates).locked_down = True
	_, notices = jumps.start_jump(g, aegis)
	[(where, text, ping)] = heard(notices)
	# The destination isn't given away.
	assert where == origin and "55555" not in text and not ping
	[(where, text, _)] = heard(jumps.abort_jump(g, aegis))
	assert where == origin and "aborted" in text

	jump, _ = jumps.start_jump(g, aegis)
	moved = jumps.complete_jump(g, jump)
	assert heard(moved.notices) == [
		(origin, "The Aegis has jumped away.", True),
		("55555", "The Aegis has arrived.", True),
	]


def test_forced_jumps_need_no_fuel_or_working_drive():
	g = galaxy()
	aegis = g.ships["0100"]
	jumps.set_coords(aegis, "55555")
	aegis.resources.fuel = 0
	drive = next(s for s in aegis.stations.values() if s.name == jumps.JUMP_DRIVE)
	drive.damaged = True
	with pytest.raises(GameError, match="activated"):
		jumps.start_jump(g, aegis)
	jump, notices = jumps.start_jump(g, aegis, force=True)
	alert = next(n.text for n in notices if n.target == CONTROL)
	assert "forced by control, no fuel used" in alert
	jumps.complete_jump(g, jump)
	assert aegis.coordinates == "55555" and aegis.resources.fuel == 0
	# It still needs coordinates, and isolation still stops it.
	with pytest.raises(GameError, match="No jump coordinates"):
		jumps.start_jump(g, aegis, force=True)
	jumps.set_coords(aegis, "66666")
	jumps.isolate(g, aegis)
	with pytest.raises(GameError, match="can't jump"):
		jumps.start_jump(g, aegis, force=True)


def test_combat_channel_hears_of_jumps_it_would_otherwise_miss():
	from test_travel_rules import ready_to_jump

	from adama.rules import COMBAT

	g = galaxy()
	aegis = ready_to_jump(g)
	jumps.start_jump(g, aegis)
	_, change = combat.lockdown(g, aegis.coordinates, aegis)
	heard = [n.text for n in change.notices if n.target == COMBAT]
	assert heard == ["The Aegis is already preparing to jump away."]
	# Destroyed during the countdown.
	notices = editing.destroy_ship(g, aegis)
	assert any(n.target == COMBAT and "destroyed" in n.text for n in notices)
	with pytest.raises(GameError, match="destroyed"):
		jumps.start_jump(g, aegis, force=True)


def test_ships_never_jump_to_where_they_are():
	g = galaxy()
	aegis = g.ships["0100"]
	jumps.set_coords(aegis, "55555")
	jumps.sub_coords(aegis, "55555")
	moved = jumps.teleport_ship(g, aegis, "55555")
	assert aegis.next_coordinates == aegis.sabotage_coordinates == ""
	assert any(n.target == BRIDGE and "cleared" in n.text for n in moved.notices)
	# Other coordinates are kept.
	jumps.set_coords(aegis, "66666")
	assert "cleared" not in str(jumps.teleport_ship(g, aegis, "77777").notices)
	assert aegis.next_coordinates == "66666"
	# A game saved with them already matching.
	aegis.next_coordinates = aegis.coordinates
	with pytest.raises(GameError, match="already at"):
		jumps.start_jump(g, aegis, force=True)


def test_isolating_every_ship_or_every_ship_at_coordinates():
	def ids(ships):
		return {s.id for s in ships}

	g = galaxy()
	ships = [s for s in g.ships.values() if not s.destroyed]
	assert len(ships) > 2
	aegis = g.ships["0100"]
	others = [s for s in ships if s is not aegis]
	others[0].coordinates = aegis.coordinates
	for s in others[1:]:
		s.coordinates = "99999" if s.coordinates == aegis.coordinates else s.coordinates
	here, described = jumps.isolation_targets(g, aegis.coordinates)
	assert ids(here) == {aegis.id, others[0].id}
	assert described == f"every ship at {aegis.coordinates}"
	jumps.isolate(g, aegis)
	_, changed = jumps.set_isolated(g, here, True)  # the Aegis already was
	assert changed == [others[0]] and aegis.isolated and others[0].isolated
	with pytest.raises(GameError, match="all already isolated"):
		jumps.set_isolated(g, here, True)
	everyone, described = jumps.isolation_targets(g, " ALL ")
	assert described == "every ship" and ids(everyone) == ids(ships)
	jumps.set_isolated(g, everyone, True)
	assert all(s.isolated for s in ships)
	_, changed = jumps.set_isolated(g, everyone, False)
	assert ids(changed) == ids(ships) and not any(s.isolated for s in ships)
	with pytest.raises(GameError, match="None of those ships is isolated"):
		jumps.set_isolated(g, everyone, False)
	# One ship still works as before; unknown targets and empty coordinates are refused.
	assert jumps.isolation_targets(g, "Aegis") == ([aegis], "the Aegis")
	with pytest.raises(GameError, match="isn't isolated"):
		jumps.set_isolated(g, [aegis], False)
	with pytest.raises(GameError, match="no ships at 00001"):
		jumps.isolation_targets(g, "00001")
	with pytest.raises(GameError, match='no ship named "Nowhere"'):
		jumps.isolation_targets(g, "Nowhere")
