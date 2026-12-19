"""Renaming and duplicating things, and saving a ship to a file."""

import asyncio
import json
from types import SimpleNamespace

import pytest
from test_ship_rules import ROOT, galaxy
from test_travel_rules import aboard

from adama import channels as ch
from adama import discord_ops as ops
from adama.models import Galaxy, Ship
from adama.models.galaxy import DiscordState
from adama.models.shuttle import Shuttle
from adama.perms import UserError
from adama.rules import BRIDGE, HANGAR, PDA, GameError, cards, editing
from adama.rules import shuttles as sh
from adama.shipfiles import ShipFile, parse_ship, save_ship, validate_ship_files

AEGIS, DIONE = "0100", "0200"


def station_named(ship, name):
	return next(s for s in ship.stations.values() if s.name == name)


# Renaming


def test_renamed_aegis_keeps_its_rules_after_a_restart():
	g = galaxy()
	ship = g.ships[AEGIS]
	notices = editing.rename_ship(g, ship, " Galactica ")
	assert ship.name == "Galactica" and g.ship_by_name("galactica") is ship
	assert {n.target for n in notices} == {HANGAR, BRIDGE}
	assert Ship.from_dict(AEGIS, json.loads(json.dumps(ship.to_dict()))).is_aegis
	# And again, through a second rename.
	editing.rename_ship(g, ship, "Pegasus")
	assert ship.is_aegis


def test_only_one_ship_has_the_aegis_rules():
	g = galaxy()
	aegis = g.ships[AEGIS]
	editing.rename_ship(g, aegis, "Galactica")
	with pytest.raises(GameError, match="Galactica has the Aegis'"):
		editing.rename_ship(g, g.ships[DIONE], "Aegis")
	with pytest.raises(GameError, match="Galactica has the Aegis'"):
		editing.conjure_ship(g, "aegis", "12903")
	original = (ROOT / "shipdefs" / "aegis.json").read_text(encoding="utf8")
	[body] = json.loads(original).values()
	for key in ("stations", "shuttles", "units", "action_cards"):
		body[key] = {}
	file = ShipFile("aegis.json", json.dumps({"5000": body}).encode())
	_, problems = validate_ship_files([file], g)
	assert len(problems) == 1 and "only one ship can" in problems[0]
	editing.rename_ship(g, aegis, "Aegis")  # it can have its own name back
	assert aegis.name == "Aegis" and g.aegis() is aegis


def test_loaded_ships_and_shuttles_cant_share_a_name():
	g = galaxy()
	_, shuttle = next(g.iter_shuttles())
	ship = Ship(id="5000", name=shuttle.name, coordinates="12903")
	_, problems = validate_ship_files([save_ship(ship)[0]], g)
	assert len(problems) == 1 and "name of a shuttle" in problems[0]
	ship.name = "Pegasus"
	ship.shuttles["5001"] = Shuttle(id="5001", name="Dione")
	_, problems = validate_ship_files([save_ship(ship)[0]], g)
	assert len(problems) == 1 and "name of a ship" in problems[0]


def test_new_council_chamber_or_brig_says_how_to_move_there():
	g = galaxy()
	dione = g.ships[DIONE]
	station = editing.conjure_station(g, dione, "Bar")
	g.brig_ship = AEGIS
	assert "/movebrig" in editing.rename_station(g, station.id, "Brig")
	assert "/movebrig" in editing.duplicate_station(g, station.id, g.ships["0300"])
	g.brig_ship = DIONE
	assert "/movebrig" not in editing.duplicate_station(g, station.id, dione)


def test_ship_and_shuttle_names_stay_unique():
	g = galaxy()
	aegis = g.ships[AEGIS]
	_, shuttle = next(g.iter_shuttles())
	with pytest.raises(GameError, match="already exists"):
		editing.rename_ship(g, aegis, "dione")
	with pytest.raises(GameError, match="name of a shuttle"):
		editing.rename_ship(g, aegis, shuttle.name.upper())
	with pytest.raises(GameError, match="name of a ship"):
		sh.rename_shuttle(g, shuttle.name, "Dione")
	editing.rename_ship(g, aegis, "AEGIS")  # its own name, in another case
	assert aegis.name == "AEGIS"
	_, notices = sh.rename_shuttle(g, shuttle.name, "Raptor 999")
	assert shuttle.name == "Raptor 999" and notices[0].target == HANGAR


def test_the_dead_get_the_renamed_crew_role_back():
	g = galaxy()
	p = aboard(g, AEGIS)
	p.stored_state = {"roles": ["Aegis Crew", "President"]}
	editing.rename_ship(g, g.ships[AEGIS], "Galactica")
	assert p.stored_state["roles"] == ["Galactica Crew", "President"]


def test_stations_keep_or_gain_special_rules():
	g = galaxy()
	ship, sickbay = next((s, st) for s, st in g.iter_stations() if st.name == "Sickbay")
	text = editing.rename_station(g, sickbay.id, "Infirmary")
	assert "still works as a Sickbay" in text and ship.has_station("sickbay")
	plain = editing.conjure_station(g, ship, "Sickbey")
	editing.rename_station(g, plain.id, "sickbay")
	assert plain.has_rules_of("Sickbay")
	other = editing.conjure_station(g, ship, "Bar")
	editing.rename_station(g, other.id, "Casino")
	assert other.original_name == "" and other.rules_name == "Casino"
	# Only the case changed, or back to its own name: nothing else to remember.
	for name in ("sickbay", "Infirmary", "SICKBAY"):
		text = editing.rename_station(g, sickbay.id, name)
	assert sickbay.original_name == "" and sickbay.name == "SICKBAY"
	assert "still works" not in text and ship.has_station("sickbay")


def test_renamed_prisoner_labour_still_cant_be_played():
	g = galaxy()
	p = aboard(g, AEGIS)
	card, _ = cards.conjure(g, "prisoner labour", p, None)
	cards.rename(g, card.id, "Chain Gang")
	assert card.name == "Chain Gang"
	with pytest.raises(GameError, match="isn't played"):
		cards.play(g, p, card.id, None)


def _role(id, name, edits):
	async def edit(*, name, reason):
		edits.append((id, name))

	return SimpleNamespace(id=id, name=name, edit=edit)


def test_rename_crew_role_needs_a_free_name():
	g, edits = galaxy(), []
	ship = g.ships[AEGIS]
	g.discord.ship_channels[AEGIS] = {ch.SHIP_ROLE: 1}
	roles = [_role(1, "Aegis Crew", edits), _role(2, "Taken Crew", edits)]
	guild = SimpleNamespace(roles=roles, get_role=lambda id: roles[id - 1])
	with pytest.raises(UserError, match="another role"):
		asyncio.run(ops.rename_crew_role(guild, g, ship, "Taken"))
	assert edits == []
	asyncio.run(ops.rename_crew_role(guild, g, ship, "Galactica"))
	assert edits == [(1, "Galactica Crew")]
	assert g.discord.renamed_crew_roles == {"Aegis Crew": 1}


def test_next_game_gives_a_renamed_crew_role_back_to_its_ship():
	g, edits = Galaxy(1), []
	role = _role(1, "Galactica Crew", edits)
	guild = SimpleNamespace(get_role=lambda id: role if id == 1 else None)
	g.discord.renamed_crew_roles = {"Aegis Crew": 1}
	again = DiscordState.from_dict(json.loads(json.dumps(g.discord.to_dict())))
	assert again.renamed_crew_roles == {"Aegis Crew": 1}

	def reclaim(name):
		return asyncio.run(ops._reclaim_crew_role(guild, g, name))

	assert reclaim("Dione Crew") is None
	g.discord.ship_channels["0500"] = {ch.SHIP_ROLE: 1}  # a ship called Galactica
	assert reclaim("Aegis Crew") is None and edits == []
	g.discord.ship_channels.clear()
	assert reclaim("Aegis Crew") is role and edits == [(1, "Aegis Crew")]
	assert g.discord.renamed_crew_roles == {}


def test_rename_ship_channels_reports_those_discord_refuses(monkeypatch):
	from test_players import _ship_channels

	guild, g, _ = _ship_channels(monkeypatch, "in progress")
	ship = g.ships[AEGIS]

	class Refused(ops.discord.HTTPException):
		def __init__(self):
			pass

	async def refuse(**_):
		raise Refused

	bridge = next(c for c in guild.made.values() if c.name == "Aegis-bridge")
	bridge.edit = refuse
	ship.name = "Galactica"
	assert asyncio.run(ops.rename_ship_channels(guild, g, ship)) == ["Aegis-bridge"]
	left = [c.name for c in guild.made.values() if "aegis" in c.name.casefold()]
	assert left == ["Aegis-bridge"]


def test_renaming_back_during_a_slow_rename_ends_with_the_last_name(monkeypatch):
	from test_players import _ship_channels

	guild, g, _ = _ship_channels(monkeypatch, "in progress")
	ship = g.ships[AEGIS]

	async def run():
		discord_is_slow = asyncio.Event()
		for channel in guild.made.values():

			async def edit(*, name, reason, channel=channel):
				await discord_is_slow.wait()
				channel.name = name

			channel.edit = edit
		ship.name = "Galactica"
		first = asyncio.create_task(ops.rename_ship_channels(guild, g, ship))
		await asyncio.sleep(0)
		await asyncio.sleep(0)
		ship.name = "Aegis"
		second = asyncio.create_task(ops.rename_ship_channels(guild, g, ship))
		await asyncio.sleep(0)
		discord_is_slow.set()
		assert await first == await second == []

	asyncio.run(run())
	assert all("Aegis" in c.name for c in guild.made.values())
	assert ops._renames == {}


def test_channel_names_compare_as_discord_stores_them():
	same = ops._same_name
	assert same("battlestar-galactica-hangar", "Battlestar Galactica!-hangar", ch.TEXT)
	assert same("wolfs-head-bridge", "Wolf's Head-bridge", ch.TEXT)
	assert not same("staralpha-hangar", "Star Alpha-hangar", ch.TEXT)
	assert not same("Galactica Bridge", "Galactica! Bridge", "voice")


# Duplicating


def test_duplicate_card():
	g = galaxy()
	p = aboard(g, AEGIS)
	card, _ = cards.conjure(g, "Lucky Break", p, None)
	cards.set_description(g, card.id, "Reroll one die.")
	cards.set_retain(g, card.id, "once")
	card.exhausted = True
	_, notices = cards.duplicate(g, card.id, p, None)
	assert [n.target for n in notices] == [PDA]
	assert len(p.action_cards) == 2 and card.exhausted
	copy = next(c for c in p.action_cards.values() if c is not card)
	assert copy.id != card.id and copy.description == "Reroll one die."
	assert copy.once_per_turn and not copy.exhausted
	text, notices = cards.duplicate(g, card.id, None, g.ships[DIONE])
	assert notices == [] and "Dione" in text
	[unclaimed] = [
		c for c in g.ships[DIONE].action_cards.values() if c.name == "Lucky Break"
	]
	assert unclaimed.affiliation == AEGIS
	with pytest.raises(GameError, match="one of them"):
		cards.duplicate(g, card.id, p, g.ships[DIONE])


def test_duplicate_unit():
	g = galaxy()
	unit = g.ships[AEGIS].units["0170"]
	unit.damaged = unit.exhausted = True
	_, shuttle = next(g.iter_shuttles())
	for destination, units in (
		("Dione", g.ships[DIONE].units),
		(shuttle.name, shuttle.units),
	):
		before = set(units)
		editing.duplicate_unit(g, "0170", destination)
		[new] = set(units) - before
		assert units[new].name == unit.name and units[new].affiliation == AEGIS
		assert not units[new].damaged and not units[new].exhausted
		assert new in g.used_unit_ids
	assert unit.damaged and unit.exhausted
	with pytest.raises(GameError, match="no ship or shuttle"):
		editing.duplicate_unit(g, "0170", "Nowhere")


def test_duplicate_station_shares_nothing_with_the_original():
	g = galaxy()
	_, station = next((s, st) for s, st in g.iter_stations() if st.modes)
	station.damaged = station.exhausted = station.riot = True
	station.units_used_this_turn = ["0170"]
	before = set(g.ships[DIONE].stations)
	editing.duplicate_station(g, station.id, g.ships[DIONE])
	[new] = set(g.ships[DIONE].stations) - before
	copy = g.ships[DIONE].stations[new]
	assert copy.modes == station.modes and copy.input == station.input
	assert not (copy.damaged or copy.exhausted or copy.riot)
	assert copy.units_used_this_turn == []
	copy.modes[0].name = "changed"
	copy.input.crew_amount += 1
	assert station.modes[0].name != "changed"
	assert copy.input != station.input and station.units_used_this_turn == ["0170"]


# /ship save


def test_saved_ship_loads_again_as_it_was():
	g = galaxy()
	ship = g.ships[AEGIS]
	ship.resources.set("fuel", 7)
	ship.jumping = True
	editing.rename_ship(g, ship, "Battlestar Galactica!")
	editing.rename_station(g, next(iter(ship.stations)), "Renamed")
	file, problems = save_ship(ship)
	assert problems == [] and file.filename == "battlestargalactica.json"
	[loaded], problems = validate_ship_files([file], Galaxy(2))
	assert problems == []
	assert not loaded.jumping  # its countdown isn't in the file
	assert ship.jumping
	ship.jumping = False
	assert loaded == ship


def test_unchanged_ship_saves_as_its_own_file():
	original = (ROOT / "shipdefs" / "aegis.json").read_text(encoding="utf8")
	ship, _ = parse_ship(original)
	assert ship is not None
	file, _ = save_ship(ship)
	assert json.loads(file.content) == json.loads(original)


def test_saving_warns_about_ids_loadship_refuses():
	g = galaxy()
	ship = g.ships[AEGIS]
	unit = editing.conjure_unit(g, "Marine Forces", ship)
	file, problems = save_ship(ship)
	assert unit.id in json.loads(file.content)[AEGIS]["units"]
	assert len(problems) == 1 and unit.id in problems[0]


def test_ship_save_command_sends_the_file(tmp_path):
	from test_bot import load_cogs, make_bot

	bot, sent = make_bot(), []
	asyncio.run(load_cogs(bot))
	g = galaxy()
	editing.conjure_unit(g, "Marine Forces", g.ships[AEGIS])
	cards.conjure(g, "Lucky Break", aboard(g, AEGIS), None)
	cog = bot.get_cog("EditingCommands")
	assert cog is not None
	cog.galaxies = SimpleNamespace(get=lambda _: g)

	async def send(text, **options):
		sent.append((text, options.get("file"), options["ephemeral"]))

	interaction = SimpleNamespace(
		guild=SimpleNamespace(id=1, get_member=lambda _: None),
		response=SimpleNamespace(is_done=lambda: True),
		followup=SimpleNamespace(send=send),
	)
	command = type(cog).ship_save
	asyncio.run(command.callback(cog, interaction, "aegis"))
	(_, file, private), (held, _, _), (warning, _, _) = sent
	assert "Lucky Break" in held
	assert file.filename == "aegis.json" and private
	assert "99" in warning and "/loadship" in warning


def test_ships_cant_have_reserved_names_or_start_with_a_digit():
	g = galaxy()
	aegis = g.ships[AEGIS]
	for name in ("all", "ALL", "Fleet", "combat", "12903", "7th Heaven"):
		with pytest.raises(GameError, match="called|digit"):
			editing.rename_ship(g, aegis, name)
		with pytest.raises(GameError, match="called|digit"):
			editing.conjure_ship(g, name, "12903")
	assert aegis.name == "Aegis"
	editing.rename_ship(g, aegis, "Allison")  # only "all" itself is refused
	assert aegis.name == "Allison"
