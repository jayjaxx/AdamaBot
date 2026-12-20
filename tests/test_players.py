import asyncio
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import discord

import pytest

from adama.perms import UserError
from adama import channels as ch
from adama import discord_ops as ops
from adama.access import (
	IMPERMANENT,
	LISTEN,
	POST,
	READ_ONLY,
	VOICE,
	managed_channels,
	player_access,
)
from adama.config import RolesConfig
from adama.models import Galaxy, Player
from adama.models.galaxy import STATE_INITIALIZING
from adama.models.ship import Ship
from adama.rules import BROADCAST, CONTROL, HANGAR, GameError
from adama.rules import players as rules
from adama.rules.players import LobbyMember
from adama.shipfiles import ShipFile, validate_ship_files

ROOT = Path(__file__).parent.parent
ROLES = RolesConfig()


def galaxy_with_ships() -> Galaxy:
	galaxy = Galaxy(1, state=STATE_INITIALIZING)
	files = [
		ShipFile(p.name, p.read_bytes())
		for p in sorted((ROOT / "shipdefs").glob("*.json"))
	]
	ships, _ = validate_ship_files(files, galaxy)
	for ship in ships:
		galaxy.add_ship(ship)
	# Fake Discord IDs: static channels 1xx, ship channels <prefix>0<n>.
	for n, spec in enumerate(ch.CHANNELS):
		galaxy.discord.channels[spec.key] = 100 + n
	for ship in galaxy.ships.values():
		kinds = [*ch.ship_channel_names(ship.name), ch.SHIP_ROLE]
		galaxy.discord.ship_channels[ship.id] = {
			kind: int(ship.prefix) * 1000 + n for n, kind in enumerate(kinds)
		}
	return galaxy


def started(*members: LobbyMember) -> tuple[Galaxy, list[Player]]:
	galaxy = galaxy_with_ships()
	players, _, _ = rules.start_game(galaxy, list(members), ROLES)
	return galaxy, players


def member(user_id: int, *roles: str) -> LobbyMember:
	return LobbyMember(user_id, frozenset(roles))


def channel(galaxy: Galaxy, ship_id: str, kind: str) -> int:
	return galaxy.discord.ship_channels[ship_id][kind]


def static(galaxy: Galaxy, key: str) -> int:
	return galaxy.discord.channels[key]


# /startgame


def test_start_game_creates_players_from_roles():
	galaxy = galaxy_with_ships()
	members = [
		member(1, "Dione Crew", "Aegis Crew", "Councillor"),
		member(2, "President"),
		member(3, "Some Unrelated Role"),
		member(4, "First Responder", "Quellon Crew"),
	]
	players, left_out, notices = rules.start_game(galaxy, members, ROLES)
	assert left_out == [3]
	assert [p.id for p in players] == ["0001", "0002", "0003"]
	one, two, four = players
	# First crew ship = lowest ship ID.
	assert one.crew_affiliations == ["0100", "0200"] and one.location == "0100"
	assert one.councillor and not one.president
	assert two.president and two.location == ""
	assert four.first_responder
	assert galaxy.started and galaxy.turn_number == 1
	assert any(n.target == CONTROL and "<@2>" in n.text for n in notices)
	assert any(n.target == BROADCAST and n.everyone for n in notices)
	# Every ship has a Jump Drive, so every bridge gets a start-of-turn reminder.
	assert sum(1 for n in notices if n.target == "bridge") == 11


def test_start_game_needs_initialization_and_ships():
	with pytest.raises(GameError):
		rules.start_game(Galaxy(1), [], ROLES)
	galaxy, _ = started()
	with pytest.raises(GameError, match="already started"):
		rules.start_game(galaxy, [], ROLES)
	with pytest.raises(GameError, match="No ships"):
		rules.start_game(Galaxy(1, state=STATE_INITIALIZING), [], ROLES)


# /travel


def test_travel_moves_and_clears_clearances():
	galaxy, [player] = started(member(1, "Aegis Crew"))
	player.clearances.append("0101")
	notices = rules.travel(galaxy, player, "dione")
	assert player.location == "0200"
	assert player.clearances == []
	assert [(n.target, n.id) for n in notices] == [(HANGAR, "0100"), (HANGAR, "0200")]


@pytest.mark.parametrize(
	"setup, message",
	[
		(lambda g, p: setattr(p, "wounded", True), "wounded"),
		(lambda g, p: setattr(g.ships["0200"], "isolated", True), "isolated"),
		(lambda g, p: setattr(g.ships["0100"], "isolated", True), "isolated"),
		(lambda g, p: setattr(g.ships["0200"], "destroyed", True), "destroyed"),
		(lambda g, p: setattr(g.ships["0200"], "coordinates", "55555"), "coordinates"),
		(lambda g, p: setattr(g.coordinates["12903"], "locked_down", True), "lockdown"),
	],
)
def test_travel_restrictions(setup, message):
	galaxy, [player] = started(member(1, "Aegis Crew"))
	setup(galaxy, player)
	with pytest.raises(GameError, match=message):
		rules.travel(galaxy, player, "Dione")
	assert player.location == "0100"


def test_travel_errors():
	galaxy, [player] = started(member(1, "Aegis Crew"))
	with pytest.raises(GameError, match="already aboard"):
		rules.travel(galaxy, player, "Aegis")
	with pytest.raises(GameError, match="no ship named"):
		rules.travel(galaxy, player, "Galactica")


def test_only_first_responders_enter_combat_during_lockdown():
	galaxy, [crew, responder] = started(
		member(1, "Aegis Crew"), member(2, "Aegis Crew", "First Responder")
	)
	with pytest.raises(GameError, match="first responders during a lockdown"):
		rules.travel(galaxy, responder, "combat")
	galaxy.coordinates["12903"].locked_down = True
	with pytest.raises(GameError, match="first responders"):
		rules.travel(galaxy, crew, "combat")
	rules.travel(galaxy, responder, "combat")
	assert responder.location == "combat" and responder.combat_origin_ship == "0100"
	# Nobody leaves combat while the lockdown lasts.
	with pytest.raises(GameError, match="can't leave until it ends"):
		rules.travel(galaxy, responder, "Salvador")
	galaxy.coordinates["12903"].locked_down = False
	rules.travel(galaxy, responder, "Salvador")
	assert responder.location == "1000" and responder.combat_origin_ship is None


def test_teleport_ignores_restrictions_but_not_brig_or_death():
	galaxy, [player] = started(member(1, "Aegis Crew"))
	player.wounded = True
	galaxy.ships["0200"].coordinates = "55555"
	rules.teleport(galaxy, player, "Dione")
	assert player.location == "0200"
	player.brigged = True
	with pytest.raises(GameError, match="unbrig"):
		rules.teleport(galaxy, player, "Aegis")
	player.brigged, player.dead = False, True
	with pytest.raises(GameError, match="dead"):
		rules.teleport(galaxy, player, "Aegis")


def test_locate_needs_the_same_coordinates():
	galaxy, [a, b] = started(member(1, "Aegis Crew"), member(2, "Dione Crew"))
	assert rules.locate(galaxy, a, b) == "<@2> is aboard the Dione."
	galaxy.ships["0200"].coordinates = "55555"
	with pytest.raises(GameError, match="Unable to locate"):
		rules.locate(galaxy, a, b)


def test_add_and_remove_team():
	galaxy, _ = started(member(1, "Aegis Crew"))
	player = rules.add_player(galaxy, 9)
	assert player.location == ""
	rules.add_team(galaxy, player, galaxy.ships["0300"])
	assert player.crew_affiliations == ["0300"] and player.location == "0300"
	rules.add_team(galaxy, player, galaxy.ships["0400"])
	assert player.location == "0300"
	with pytest.raises(GameError, match="already crew"):
		rules.add_team(galaxy, player, galaxy.ships["0400"])
	rules.remove_team(galaxy, player, galaxy.ships["0300"])
	assert player.crew_affiliations == ["0400"]
	with pytest.raises(GameError, match="already a player"):
		rules.add_player(galaxy, 9)


# Permissions


def test_crew_aboard_get_hangar_bridge_and_voice():
	galaxy, [player] = started(member(1, "Aegis Crew"))
	access = player_access(galaxy, player)
	assert access[channel(galaxy, "0100", ch.SHIP_HANGAR)] == IMPERMANENT
	assert access[channel(galaxy, "0100", ch.SHIP_BRIDGE)] == IMPERMANENT
	assert access[channel(galaxy, "0100", ch.SHIP_VC_BRIDGE)] == VOICE
	assert access[channel(galaxy, "0100", "vc_shadowy_corner")] == VOICE
	assert access[static(galaxy, ch.LAWS)] == READ_ONLY
	assert access[static(galaxy, ch.VC_FLEET_ANNOUNCEMENTS)] == LISTEN
	assert static(galaxy, ch.SECRET_LAWS) not in access
	# Nothing on other ships.
	assert channel(galaxy, "0200", ch.SHIP_HANGAR) not in access


def test_bridge_only_while_aboard_and_visitors_get_no_bridge():
	galaxy, [player] = started(member(1, "Aegis Crew"))
	rules.travel(galaxy, player, "Quellon")
	access = player_access(galaxy, player)
	assert channel(galaxy, "0100", ch.SHIP_BRIDGE) not in access
	assert channel(galaxy, "0400", ch.SHIP_HANGAR) in access
	assert channel(galaxy, "0400", ch.SHIP_BRIDGE) not in access


def test_offices_and_council_chambers():
	galaxy, [president, councillor, visitor] = started(
		member(1, "Dione Crew", "President"),
		member(2, "Dione Crew", "Councillor"),
		member(3, "Dione Crew"),
	)
	chambers = static(galaxy, ch.VC_COUNCIL_CHAMBERS)
	notes = static(galaxy, ch.COUNCIL_NOTES)
	assert player_access(galaxy, president)[static(galaxy, ch.LAWS)] == POST
	assert player_access(galaxy, president)[static(galaxy, ch.SECRET_LAWS)] == POST
	assert (
		player_access(galaxy, councillor)[static(galaxy, ch.SECRET_LAWS)] == READ_ONLY
	)
	assert player_access(galaxy, councillor)[chambers] == VOICE
	assert player_access(galaxy, councillor)[notes] == POST
	assert player_access(galaxy, visitor)[chambers] == LISTEN
	assert notes not in player_access(galaxy, visitor)
	galaxy.council_sealed = True
	assert chambers not in player_access(galaxy, visitor)
	visitor.permitted = True
	assert player_access(galaxy, visitor)[chambers] == VOICE
	# Away from the chambers ship, councillors can't use the chambers or notes.
	rules.travel(galaxy, councillor, "Aegis")
	assert chambers not in player_access(galaxy, councillor)
	assert notes not in player_access(galaxy, councillor)


def test_brigged_and_dead_players():
	galaxy, [player] = started(member(1, "Aegis Crew"))
	player.brigged = True
	access = player_access(galaxy, player)
	assert access[static(galaxy, ch.BRIG)] == POST
	assert channel(galaxy, "0100", ch.SHIP_HANGAR) not in access
	pregame = channel(galaxy, "0100", ch.SHIP_PREGAME)
	assert access[pregame] == READ_ONLY  # their own pregame channel stays
	player.dead = True
	assert player_access(galaxy, player) == {pregame: READ_ONLY}


def test_pregame_channels_are_the_crews_had_at_startgame():
	galaxy, [player] = started(member(1, "Aegis Crew"))
	assert player.pregame_ships == ["0100"]
	aegis, lucas = (
		channel(galaxy, "0100", ch.SHIP_PREGAME),
		channel(galaxy, "0600", ch.SHIP_PREGAME),
	)
	# Moving, leaving the Aegis' crew and joining the Lucas' changes nothing.
	player.crew_affiliations, player.location = ["0600"], "0600"
	access = player_access(galaxy, player)
	assert access[aegis] == READ_ONLY and lucas not in access


def test_combat_channels_per_coordinates():
	galaxy, [crew, responder, observer] = started(
		member(1, "Aegis Crew"),
		member(2, "Aegis Crew", "First Responder"),
		member(3, "Lucas Crew"),
	)
	observer.battlemap_observer = True
	coords = galaxy.coordinates["12903"]
	coords.locked_down = True
	coords.combat_text_channel_id, coords.combat_voice_channel_id = 9001, 9002
	assert 9001 in managed_channels(galaxy)
	assert 9001 not in player_access(galaxy, crew)
	assert 9002 not in player_access(galaxy, responder)  # until they travel to combat
	coords.commanding_ship = "0100"  # ...unless aboard the commanding ship
	assert player_access(galaxy, responder)[9002] == VOICE
	assert 9002 not in player_access(galaxy, crew)
	assert player_access(galaxy, observer)[9001] == READ_ONLY
	assert player_access(galaxy, observer)[9002] == LISTEN
	with pytest.raises(GameError, match="should already see the combat channels"):
		rules.travel(galaxy, responder, "combat")
	coords.commanding_ship = "1000"  # once someone else commands, they travel in
	rules.travel(galaxy, responder, "combat")
	access = player_access(galaxy, responder)
	assert access[9001] == POST
	assert channel(galaxy, "0100", ch.SHIP_HANGAR) not in access


# The press


def test_press_travel_between_ships_during_a_lockdown():
	galaxy, [crew, press] = started(
		member(1, "Aegis Crew"), member(2, "Aegis Crew", "Press")
	)
	assert press.press and not crew.press
	galaxy.coordinates["12903"].locked_down = True
	with pytest.raises(GameError, match="lockdown"):
		rules.travel(galaxy, crew, "Salvador")
	rules.travel(galaxy, press, "Salvador")
	assert press.location == "1000"
	# Other restrictions still apply: no combat, no isolated ships.
	with pytest.raises(GameError, match="first responders"):
		rules.travel(galaxy, press, "combat")
	galaxy.ships["0100"].isolated = True
	with pytest.raises(GameError, match="isolated"):
		rules.travel(galaxy, press, "Aegis")


def test_news_broadcasts_from_anywhere_press_speak():
	galaxy, [crew, press] = started(
		member(1, "Aegis Crew"), member(2, "Dione Crew", "Press")
	)
	news = static(galaxy, ch.VC_NEWS_BROADCASTS)
	assert news in managed_channels(galaxy)
	assert player_access(galaxy, crew)[news] == LISTEN
	assert player_access(galaxy, press)[news] == VOICE
	crew.broadcast_permitted = True
	assert player_access(galaxy, crew)[news] == VOICE
	crew.broadcast_permitted = False
	crew.brigged = True
	assert player_access(galaxy, crew)[news] == LISTEN
	crew.brigged, crew.location = False, "combat"
	crew.combat_origin_ship = "0100"
	assert player_access(galaxy, crew)[news] == LISTEN
	crew.dead = True
	assert news not in player_access(galaxy, crew)


# Ship pregame channels: opened by the crew role, read-only once the game starts.


def _role(id: int) -> discord.Role:
	role = object.__new__(discord.Role)
	role.id = id
	return role


class _Channel:
	def __init__(self, id, name, overwrites=None, last_message_id=None):
		self.id, self.name, self.overwrites = id, name, dict(overwrites or {})
		self.last_message_id, self.category, self.deleted = last_message_id, None, False

	async def set_permissions(self, target, *, overwrite):
		self.overwrites[target] = overwrite

	async def edit(self, *, reason=None, **changes):
		for key, value in changes.items():
			setattr(self, key, value)

	async def delete(self, *, reason=None):
		self.deleted = True


class _Text(_Channel, discord.TextChannel):
	# Plain attributes, not Discord's properties.
	overwrites = category = None
	mention = "#channel"


def _text_channel(id, name, last_message_id=None):
	return _Text(id, name, last_message_id=last_message_id)


class _Category(_Channel, discord.CategoryChannel):
	channels: list = []
	overwrites = category = None  # plain attributes, not Discord's properties


class _Guild:
	"""Just enough of a guild to create a ship's channels in."""

	def __init__(self):
		self.default_role, self.control, self.crew = _role(1), _role(2), _role(3)
		self.roles = [self.crew]
		self.made: dict[int, _Channel] = {}
		self.text_channels: list[_Channel] = []  # those that were already there

	def get_role(self, id):
		return next((r for r in self.roles if r.id == id), None)

	def get_channel(self, id):
		return self.made.get(id)

	async def create(self, guild, kind, name, category, overwrites=None):
		fake = _Category if kind == "category" else _Channel
		channel = fake(100 + len(self.made), name, overwrites)
		self.made[channel.id] = channel
		return channel


def _ship_channels(monkeypatch, state, existing=()):
	guild, g = _Guild(), Galaxy(1, state=state)
	guild.text_channels = list(existing)
	guild.made = {c.id: c for c in existing}
	ship = Ship(id="0100", name="Aegis", coordinates="12903")
	g.ships[ship.id] = ship
	monkeypatch.setattr(ops, "_create", guild.create)
	guild.crew.name = ch.crew_role_name(ship.name)
	asyncio.run(ops.create_ship_channels(guild, g, ship, guild.control))
	pregame = g.discord.ship_channels["0100"].get(ch.SHIP_PREGAME)
	return guild, g, guild.made.get(pregame)


def test_ship_pregame_opens_by_role_and_closes_at_startgame(monkeypatch):
	guild, g, pregame = _ship_channels(monkeypatch, "initializing")
	assert pregame.name == "Aegis-pregame"
	assert pregame.overwrites[guild.default_role].view_channel is False
	crew = pregame.overwrites[guild.crew]
	assert crew.view_channel and crew.send_messages and crew.read_message_history
	# Only the pregame channel is opened by the role.
	others = [c for c in guild.made.values() if c is not pregame]
	assert not any(guild.crew in c.overwrites for c in others)

	assert asyncio.run(ops.close_ship_pregame(guild, g)) == []
	# The role no longer shows it: players get their own channels from player_access.
	assert pregame.overwrites[guild.crew] is None
	assert pregame.overwrites[guild.control].send_messages


def test_ships_made_mid_game_get_no_pregame_channel(monkeypatch):
	guild, g, pregame = _ship_channels(monkeypatch, "in progress")
	assert pregame is None
	assert ch.SHIP_PREGAME not in g.discord.ship_channels["0100"]
	assert {c.name for c in guild.made.values()} >= {"Aegis-hangar", "Aegis-bridge"}
	assert not any("pregame" in c.name for c in guild.made.values())


def test_endgame_lets_crews_post_in_ship_pregame_again(monkeypatch):
	guild, g, pregame = _ship_channels(monkeypatch, "initializing")
	asyncio.run(ops.close_ship_pregame(guild, g))
	assert asyncio.run(ops.open_to_everyone(guild, g)) == []
	assert guild.crew not in pregame.overwrites
	assert pregame.overwrites[guild.default_role].send_messages
	assert guild.control in pregame.overwrites


def test_games_saved_without_ship_pregame_still_start(monkeypatch):
	guild, g, _ = _ship_channels(monkeypatch, "initializing")
	del g.discord.ship_channels["0100"][ch.SHIP_PREGAME]
	assert asyncio.run(ops.close_ship_pregame(guild, g)) == []


# Pregame channels that were there before /startinitialization, and keep_roles.


def test_pregame_names_are_matched_forgivingly():
	for name in ("star-alpha-pregame", "staralpha-pregame", "🚀star_alpha-pre-game"):
		assert ch.is_ship_pregame(name, "Star Alpha"), name
		assert ch.is_ship_pregame(name), name
	assert not ch.is_ship_pregame("alpha-pregame", "Star Alpha")
	assert ch.is_ship_pregame("звезда-pregame")
	assert ch.is_ship_pregame("звезда-1-pregame", "Звезда 1")
	assert not ch.is_ship_pregame("луна-1-pregame", "Звезда 1")
	assert ch.is_ship_pregame("🚀pregame") is False
	for name in ("pregame-chat", "pregame", "pre-game", "pda-pregame", "aegis-bridge"):
		assert not ch.is_ship_pregame(name), name
	assert ch.is_named_like("pre-game-chat", ch.PREGAME_CHAT)
	assert not ch.is_named_like("control-chat", ch.PREGAME_CHAT)


def test_existing_ship_pregame_is_adopted_with_the_right_permissions(monkeypatch):
	visitor = _role(50)
	quiet = _Channel(11, "aegis_pregame", last_message_id=5)
	used = _Channel(12, "aegis-pregame", {visitor: ops.OPEN_TEXT}, last_message_id=9)
	other = _Channel(13, "dionysus-pregame")
	guild, g, pregame = _ship_channels(
		monkeypatch, "initializing", [quiet, used, other]
	)
	assert pregame is used  # the one posted in last
	assert used.category.name == "Aegis"
	assert set(used.overwrites) == {guild.default_role, guild.control, guild.crew}
	assert used.overwrites[guild.default_role].view_channel is False
	assert used.overwrites[guild.crew].send_messages
	assert sum("pregame" in c.name for c in guild.made.values()) == 3  # none made
	assert ops.stray_ship_pregames(guild, g) == [quiet, other]


def test_existing_ship_pregame_is_left_alone_mid_game(monkeypatch):
	old = _Channel(11, "aegis-pregame")
	_, g, pregame = _ship_channels(monkeypatch, "in progress", [old])
	assert pregame is None and old.category is None


@pytest.mark.parametrize(
	"key, category, name, variant",
	[
		(ch.PREGAME_CHAT, ch.CAT_PREGAME, "pregame-chat", "pre-game-chat"),
		(ch.CONTROL_CHAT, ch.CAT_CONTROL, "control-chat", "controlchat"),
	],
)
def test_existing_chat_is_adopted(key, category, name, variant):
	guild, g = _Guild(), Galaxy(1)
	made = _Channel(11, name)
	theirs = _Channel(12, variant, {_role(50): ops.OPEN_TEXT}, last_message_id=9)
	lobby = object.__new__(discord.CategoryChannel)
	lobby.id = 10
	guild.text_channels = [made, theirs]
	guild.made = {10: lobby, 11: made, 12: theirs}
	g.discord.channels = {category: 10, key: 11}
	assert asyncio.run(ops.adopt_chat(guild, g, guild.control, key)) == []
	assert made.deleted  # the bot's own, never used
	assert g.discord.channels[key] == 12
	assert theirs.name == name and theirs.category is lobby
	assert set(theirs.overwrites) == {guild.default_role, guild.control}
	assert theirs.overwrites[guild.default_role].view_channel is False
	assert theirs.overwrites[guild.control].view_channel


class _RoleWithMembers:
	def __init__(self, name, members):
		self.name, self.members, self.removed = name, members, []


class _Holder:
	def __init__(self, id, bot=False):
		self.id, self.bot, self.mention, self.lost = id, bot, f"<@{id}>", []
		self.display_name = f"P{id}"

	async def remove_roles(self, *roles, reason=None):
		self.lost += roles


def test_role_holders_go_straight_into_the_lobby(monkeypatch):
	guild, g = _Guild(), Galaxy(1, state="initializing", player_limit=1)
	one, two, robot = _Holder(1), _Holder(2), _Holder(3, bot=True)
	guild.roles = [
		_RoleWithMembers("Aegis Crew", [one, two, robot]),
		_RoleWithMembers("President", [one]),
		_RoleWithMembers("Moderator", [_Holder(4)]),
	]
	chat = _Channel(11, "pregame-chat", {guild.control: ops.OPEN_TEXT})
	guild.made = {11: chat}
	g.discord.channels = {ch.PREGAME_CHAT: 11}
	g.discord.queue = [2]
	pdas = []

	async def give_pda(guild, galaxy, member):
		pdas.append(member.id)

	monkeypatch.setattr(ops, "give_pda", give_pda)
	names = ["Aegis Crew", "President", "Press"]
	lines = asyncio.run(ops.admit_role_holders(guild, g, names))
	assert g.discord.admitted == pdas == [1, 2] and g.discord.queue == []
	assert g.discord.admitted_by_role == {1}  # 2 had reacted
	assert set(chat.overwrites) == {guild.control, one, two}
	assert lines[0] == "- Aegis Crew (2): **@P1**, **@P2**" and "nobody" in lines[2]
	# Running it again (another ship loaded) changes nothing.
	asyncio.run(ops.admit_role_holders(guild, g, names))
	assert pdas == [1, 2] and g.discord.admitted == [1, 2]

	saved = type(g.discord).from_dict(g.discord.to_dict())
	assert saved == g.discord


def test_keep_roles_strips_nobody(monkeypatch):
	from adama.config import RolesConfig

	async def nothing(*args, **kwargs):
		return None

	monkeypatch.setattr(ops, "place_council_and_brig", nothing)
	cleared = []

	async def clear(guild, galaxy, key, archive=None):
		cleared.append(key)

	monkeypatch.setattr(ops, "clear_channel", clear)
	for keep in (True, False):
		cleared.clear()
		guild, g = _Guild(), Galaxy(1)
		guild.id, guild.name, guild.categories = 1, "Test", []
		crew, president, gm = _Holder(1), _Holder(2), _Holder(3)
		role = _RoleWithMembers("Aegis Crew", [crew])
		role.id = 30
		office = _RoleWithMembers("President", [president])
		control = _RoleWithMembers("Control", [gm])
		guild.roles = [role, office]
		role.id, office.id = 30, 31
		pregame, hangar = _Channel(11, "aegis-pregame"), _Channel(12, "aegis-hangar")
		theirs = _Channel(5, "dionysus-pregame")  # older than its category: moved in
		guild.made = {11: pregame, 12: hangar, 5: theirs}
		g.discord.ship_channels["0100"] = {
			ch.SHIP_ROLE: 30,
			ch.SHIP_CATEGORY: 10,
			ch.SHIP_PREGAME: 11,
			ch.SHIP_HANGAR: 12,
		}
		g.discord.ship_channels["0200"] = {ch.SHIP_CATEGORY: 9, ch.SHIP_PREGAME: 5}
		asyncio.run(ops.reset_server(guild, g, RolesConfig(), keep_roles=keep))
		keeper = _Holder(9)
		keeper.roles = [control]
		asyncio.run(ops.reset_control(control, keep=keeper, keep_others=keep))
		assert hangar.deleted and not theirs.deleted
		assert pregame.deleted == (not keep)
		assert bool(crew.lost) == bool(president.lost) == bool(gm.lost) == (not keep)
		assert (ch.CONTROL_CHAT in cleared) == (not keep)
		assert ch.CONTROL_NOTES in cleared


def test_leftover_category_keeps_pregames_the_bot_did_not_make():
	for keep in (True, False):
		made, theirs = (
			_text_channel(21, "aegis-pregame"),
			_text_channel(5, "aegis-pregame"),
		)
		category = _Category(20, "Aegis")
		category.channels = [made, theirs]
		asyncio.run(ops._delete_category(category, keep_pregame=keep))
		assert category.deleted and not theirs.deleted
		assert made.deleted == (not keep)


def test_fresh_game_makes_new_pregames_and_strips_old_crew(monkeypatch):
	guild, g, _ = _ship_channels(monkeypatch, "initializing")
	ship = Ship(id="0200", name="Dionysus", coordinates="12903")
	old, holder = _Channel(50, "dionysus-pregame"), _Holder(1)
	guild.text_channels = [old]
	crew = _RoleWithMembers("Dionysus Crew", [holder])
	crew.id = 40
	guild.roles.append(crew)
	asyncio.run(ops.strip_crew_roles(guild, [ship]))
	assert holder.lost == [crew]
	adopted = asyncio.run(
		ops.create_ship_channels(guild, g, ship, guild.control, adopt_pregame=False)
	)
	assert adopted is None and old.category is None
	assert g.discord.ship_channels["0200"][ch.SHIP_PREGAME] != old.id


def test_role_report_never_splits_a_mention():
	guild, g = _Guild(), Galaxy(1, state="initializing")
	people = [_Holder(10**18 + n) for n in range(300)]
	guild.roles = [_RoleWithMembers("Press", people)]
	g.discord.admitted = [p.id for p in people]
	report = "\n".join(asyncio.run(ops.admit_role_holders(guild, g, ["Press"])))
	chunks = ops.split_message(report)
	assert len(chunks) > 1
	assert all(any(f"**@{p.display_name}**" in c for c in chunks) for p in people)


def test_unloadship_keeps_what_reloading_needs(monkeypatch):
	"""The pregame channel if it was used, and the crew role with keep_roles."""
	from test_bot import load_cogs, make_bot

	async def nothing(*args, **kwargs):
		return None

	for keep in (True, False):
		for posted in (None, 7):
			guild, g, _ = _ship_channels(monkeypatch, "initializing")
			guild.id, g.discord.keep_roles = 1, keep
			created = g.discord.ship_channels["0100"]
			pregame = _text_channel(created[ch.SHIP_PREGAME], "aegis-pregame", posted)
			guild.made[pregame.id] = pregame
			removed = []

			async def delete(*, reason=None):
				removed.append("role")

			role = SimpleNamespace(id=3, name="Aegis Crew", members=[], delete=delete)
			guild.roles = [role]
			bot = make_bot()
			asyncio.run(load_cogs(bot))
			cog = bot.get_cog("GameCommands")
			monkeypatch.setattr(cog.galaxies, "get", lambda id: g)
			monkeypatch.setattr(cog.galaxies, "save", lambda g: None)
			monkeypatch.setattr(ops, "place_council_and_brig", nothing)
			monkeypatch.setattr(
				ops, "get_text", lambda *args: SimpleNamespace(send=nothing)
			)
			code = cog.unloadship.callback.__globals__  # the extension's own module
			monkeypatch.setitem(code, "defer", nothing)
			monkeypatch.setitem(code, "reply", nothing)
			interaction = SimpleNamespace(guild=guild)
			asyncio.run(cog.unloadship.callback(cog, interaction, "Aegis"))
			assert "0100" not in g.ships and "0100" not in g.discord.ship_channels
			assert pregame.deleted == (posted is None)
			assert removed == ([] if keep else ["role"])


# /startinitialization safemode


class _Archivable(_Text):
	"""A text channel with messages: (hours ago, author, content), newest first."""

	threads = ()
	closed, closed_private = (), False

	def __init__(self, id, name, messages=(), broken=False):
		now = discord.utils.utcnow()
		times = [now - timedelta(hours=hours) for hours, _, _ in messages]
		last = discord.utils.time_snowflake(times[0], high=True) if times else None
		super().__init__(id, name, last_message_id=last)
		self.messages, self.times, self.broken = messages, times, broken

	async def history(self, *, limit, after, oldest_first):
		if self.broken:
			raise discord.HTTPException(SimpleNamespace(status=500, reason=""), "down")
		for (_, author, content), time in zip(self.messages, self.times):
			if time >= after:
				yield SimpleNamespace(author=author, content=content)

	async def archived_threads(self, *, private, limit):
		for thread in self.closed if private == self.closed_private else ():
			yield thread


def _thread(closed_hours_ago, posted_hours_ago):
	now = discord.utils.utcnow()
	posted = discord.utils.time_snowflake(now - timedelta(hours=posted_hours_ago))
	return SimpleNamespace(
		id=1,
		last_message_id=posted,
		archive_timestamp=now - timedelta(hours=closed_hours_ago),
	)


def _run(coroutine):
	"""Runs it, then waits for the archive's background renames."""

	async def run():
		result = await coroutine
		await asyncio.gather(*ops._archive_renames)
		return result

	return asyncio.run(run())


def _archive_guild():
	ops._just_archived.clear()
	guild = _Guild()
	guild.me, guild.categories, guild.id, guild.name = "ADAMA", [], 1, "Test"

	async def create_category(name, *, overwrites):
		category = _Category(900 + len(guild.categories), name, overwrites)
		guild.categories.append(category)
		return category

	guild.create_category = create_category
	return guild


def test_safemode_archives_only_channels_used_in_the_last_48_hours():
	guild = _archive_guild()
	archive = ops.Archive(guild)
	greeting = f"<@1>, {ops.PDA_GREETING}"
	kept = [
		_Archivable(1, "aegis-hangar", [(1, "someone", "hi")]),
		_Archivable(2, "aegis-pregame", [(47, "someone", "hi")]),
		_Archivable(3, "aegis-bridge", [(1, "ADAMA", "Jumped."), (90, "x", "old")]),
		_Archivable(4, "laws", [(1, "ADAMA", ops.GAME_OVER), (9, "someone", "hi")]),
		_Archivable(5, "unreadable", [(1, "someone", "hi")], broken=True),
	]
	gone = [
		_Archivable(6, "never-used"),
		_Archivable(7, "old", [(49, "someone", "hi")]),
		_Archivable(8, "pda-x", [(1, "ADAMA", ops.GAME_OVER), (2, "ADAMA", greeting)]),
		_Archivable(9, "bridge", [(1, "ADAMA", ops.GAME_OVER), (60, "x", "hi")]),
	]
	for channel in [*kept, *gone]:
		_run(ops._remove(channel, archive, "test"))
	assert all(c.deleted for c in gone) and not any(c.deleted for c in kept)
	assert archive.archived == [c.name for c in kept]
	for channel in kept:
		assert channel.category.name == ch.ARCHIVE_CATEGORY
		# Not even control: only those who see every channel.
		assert list(channel.overwrites) == [guild.default_role]
		assert channel.overwrites[guild.default_role].view_channel is False
	# The bot won't take them for its own channels, or a ship's, in a later setup.
	assert not ch.is_ship_pregame(kept[1].name)
	assert not ch.is_named_like(kept[3].name, ch.LAWS)


def test_safemode_counts_messages_in_threads():
	archive = ops.Archive(_archive_guild())
	channel = _Archivable(1, "aegis-hangar")
	recent = discord.utils.time_snowflake(discord.utils.utcnow())
	channel.threads = [SimpleNamespace(id=1, last_message_id=recent)]
	assert _run(archive.keep(channel))
	for private in (False, True):
		# Closed 6 hours ago, last used 30 hours ago; nothing in the channel itself.
		channel = _Archivable(2, "aegis-hangar")
		channel.closed, channel.closed_private = [_thread(6, 30)], private
		assert _run(archive.keep(channel))
	channel = _Archivable(3, "aegis-hangar", [(90, "someone", "hi")])
	channel.closed = [_thread(6, 60), _thread(70, 80)]
	assert not _run(archive.keep(channel))


def test_archive_starts_another_category_when_full():
	guild = _archive_guild()
	full = _Category(800, ch.ARCHIVE_CATEGORY)
	full.channels = [None] * 49
	guild.categories.append(full)
	archive = ops.Archive(guild)
	channels = [_Archivable(n, f"c{n}", [(1, "someone", "hi")]) for n in range(3)]
	for channel in channels:
		assert _run(archive.keep(channel))
	assert channels[0].category is full
	assert channels[1].category is channels[2].category is not full


def test_safemode_covers_everything_a_new_game_deletes(monkeypatch):
	from adama.config import RolesConfig

	async def nothing(*args, **kwargs):
		return None

	monkeypatch.setattr(ops, "place_council_and_brig", nothing)
	monkeypatch.setattr(ops, "_close_to_everyone", nothing)

	class Clearable(_Archivable):
		position = 0

		async def clone(self, *, category, reason):
			copy = _Archivable(self.id + 1000, self.name)
			guild.made[copy.id] = copy
			return copy

	for safe in (True, False):
		guild, g = _archive_guild(), Galaxy(1)
		guild.roles = []
		used = [(1, "someone", "hi")]
		hangar, pregame = (
			_Archivable(21, "aegis-hangar", used),
			_Archivable(22, "aegis-pregame", used),
		)
		pda, combat = _Archivable(23, "pda-x", used), _Archivable(24, "combat-1", used)
		laws, lost = Clearable(25, "laws", used), _Archivable(26, "star-hangar", used)
		bridge = _Archivable(27, "star-bridge")
		leftover = _Category(30, "Star")
		leftover.channels = [lost, bridge]
		guild.categories.append(leftover)
		everything = [hangar, pregame, pda, combat, laws, lost]
		guild.made = {c.id: c for c in everything}
		g.discord.channels = {ch.LAWS: 25}
		g.discord.ship_channels["0100"] = {
			ch.SHIP_CATEGORY: 20,
			ch.SHIP_HANGAR: 21,
			ch.SHIP_PREGAME: 22,
		}
		g.discord.pdas = {1: 23}
		g.coordinates["12903"] = SimpleNamespace(
			combat_text_channel_id=24, combat_voice_channel_id=None
		)
		archive = ops.Archive(guild) if safe else None
		_run(ops.reset_server(guild, g, RolesConfig(), archive=archive))
		assert all(c.deleted == (not safe) for c in everything)
		assert bridge.deleted and leftover.deleted
		# #laws still starts empty.
		assert g.discord.channels[ch.LAWS] == 1025


def test_retrying_a_failed_safemode_never_deletes_the_archive(monkeypatch):
	from adama.config import RolesConfig

	async def nothing(*args, **kwargs):
		return None

	monkeypatch.setattr(ops, "place_council_and_brig", nothing)
	guild, g = _archive_guild(), Galaxy(1)
	guild.roles = []
	used = [(1, "someone", "hi")]
	hangar, bridge = (
		_Archivable(21, "aegis-hangar"),
		_Archivable(22, "aegis-bridge", used),
	)
	first, second = _Archivable(23, "pda-x", used), _Archivable(24, "pda-y", used)
	guild.made = {c.id: c for c in (hangar, bridge, first, second)}
	g.discord.ship_channels["0100"] = {ch.SHIP_HANGAR: 21, ch.SHIP_BRIDGE: 22}
	g.discord.pdas = {1: 23, 2: 24}
	before = type(g.discord).from_dict(g.discord.to_dict())

	async def fail(**changes):
		raise discord.HTTPException(SimpleNamespace(status=500, reason=""), "down")

	second.edit = fail
	with pytest.raises(discord.HTTPException):
		_run(ops.reset_server(guild, g, RolesConfig(), archive=ops.Archive(guild)))
	assert g.discord.ship_channels == {} and g.discord.pdas == {2: 24}

	# Again without safemode, even if the bot still had every old ID (a restart).
	g.discord = before
	_run(ops.reset_server(guild, g, RolesConfig()))
	assert second.deleted and not first.deleted and not bridge.deleted


def test_archived_channels_are_never_reused_before_their_rename(monkeypatch):
	archived = _Archivable(11, "aegis-pregame")
	archived.category = _Category(800, ch.ARCHIVE_CATEGORY)
	guild, g, pregame = _ship_channels(monkeypatch, "initializing", [archived])
	assert pregame is not archived
	assert ops.stray_ship_pregames(guild, g) == []


def test_someone_leaving_voice_does_not_stop_the_archiving():
	class Voice(_Channel, discord.VoiceChannel):
		overwrites = category = None
		members: list = []

		async def history(self, **options):
			yield SimpleNamespace(author="someone", content="hi")

	async def gone(channel, *, reason):
		response = SimpleNamespace(status=400, reason="")
		raise discord.HTTPException(response, "Target user is not connected to voice.")

	archive = ops.Archive(_archive_guild())
	recent = discord.utils.time_snowflake(discord.utils.utcnow())
	voice = Voice(1, "Control", last_message_id=recent)
	voice.members = [SimpleNamespace(move_to=gone)] * 2
	assert _run(archive.keep(voice))


def test_archiving_does_not_wait_for_the_rename():
	archive = ops.Archive(_archive_guild())
	channel = _Archivable(1, "pda-x", [(1, "someone", "hi")])
	edit = channel.edit

	async def check():
		limit = asyncio.Event()

		async def limited(**changes):
			if "name" in changes:
				await limit.wait()
			await edit(**changes)

		channel.edit = limited
		assert await archive.keep(channel)
		assert channel.category.name == ch.ARCHIVE_CATEGORY and channel.name == "pda-x"
		limit.set()
		await asyncio.gather(*ops._archive_renames)
		assert channel.name == archive.archived[0] != "pda-x"

	asyncio.run(check())


def test_safemode_refuses_when_the_server_could_fill_up():
	ships = [Ship(id="0100", name="Aegis", coordinates="12903")]
	ops.check_archive_room(SimpleNamespace(channels=[None] * 400), ships)
	with pytest.raises(UserError, match="Nothing was changed"):
		ops.check_archive_room(SimpleNamespace(channels=[None] * 480), ships)


# Names and PDAs in messages to control.


def test_control_sees_names_instead_of_unknown_users_and_no_access():
	guild, g = _Guild(), Galaxy(1)
	guild.id = 1
	members = {
		n: SimpleNamespace(id=n, display_name=name)
		for n, name in ((1, "Zoe_x_"), (2, "Cally"))
	}
	guild.get_member = members.get
	watching = set()
	pda = _Channel(50, "pda-zoe")
	pda.permissions_for = lambda m: SimpleNamespace(view_channel=m in watching)
	guild.made = {50: pda, 60: _Channel(60, "aegis-hangar")}
	g.discord.pdas = {1: 50}
	control = ["gm1", "gm2"]  # who can read the channel

	text = "<@2>: <@1> summons <@2> from <#50> and <#60>; <@9>"
	shown = ops.for_control(guild, g, text, control, pinged=2)
	# The ping, the hangar (control sees it) and someone unknown are left as they were.
	assert shown == (
		"<@2>: **@Zoe\\_x\\_** summons <@2> from [#pda-zoe]"
		"(https://discord.com/channels/1/50) and <#60>; <@9>" + ops.WATCH_HINT
	)
	# No hint once every controller can open it, or if there's nothing to salute.
	watching.add("gm1")
	assert ops.WATCH_HINT in ops.for_control(guild, g, "<#50>", control)
	assert ops.WATCH_HINT not in ops.for_control(
		guild, g, "<#50>", control, claim=False
	)
	watching.add("gm2")
	assert ops.WATCH_HINT not in ops.for_control(guild, g, "<#50>", control)


def test_saluting_a_call_opens_its_pda_to_whoever_takes_it():
	guild, g = _Guild(), Galaxy(1)
	guild.id, guild.me = 1, SimpleNamespace(id=99)
	guild.get_member = lambda id: None
	first, second = _Holder(1), _Holder(2)
	pda, other = _Channel(50, "pda-zoe"), _Channel(51, "pda-cally")
	for c in (pda, other):
		c.permissions_for = lambda m, c=c: SimpleNamespace(
			view_channel=m in c.overwrites
		)
	guild.made = {50: pda, 51: other, 60: _Channel(60, "aegis-hangar")}
	g.discord.pdas = {7: 50, 8: 51}
	message = SimpleNamespace(
		content=ops.for_control(guild, g, "Help in <#50> and <#60>", [second]),
		author=guild.me,
		embeds=[],
		reactions=[SimpleNamespace(me=True, emoji=ops.CALL_EMOJI)],
	)

	async def edit(*, content, allowed_mentions):
		assert ops.WATCH_HINT not in content
		message.content = content

	async def fetch_message(id):
		return message

	message.edit = edit
	chat = SimpleNamespace(id=5, guild=guild, fetch_message=fetch_message)
	for gm in (first, second):
		asyncio.run(ops.take_call(chat, 500, gm, g))
	assert "**@P1**" in message.content and "P2" not in message.content
	assert ops.WATCH_HINT not in message.content
	# Only the one who took it, and only the PDA it's about.
	assert pda.overwrites == {first: ops.PDA_WATCH} and other.overwrites == {}
	assert guild.made[60].overwrites == {}


def test_replies_and_notices_write_names_out(monkeypatch):
	from adama.bot import reply
	from adama.rules import HANGAR, PDA, Notice

	guild, g = _Guild(), Galaxy(1)
	guild.get_member = {
		n: SimpleNamespace(id=n, display_name=f"P{n}") for n in (1, 2)
	}.get
	sent = []

	async def send(text, **kwargs):
		sent.append(text)

	response = SimpleNamespace(is_done=lambda: False, send_message=send)
	interaction = SimpleNamespace(guild=guild, response=response)
	asyncio.run(reply(interaction, "<@1> is wounded."))

	hangar, pda = _text_channel(60, "aegis-hangar"), _text_channel(50, "pda-p1")
	hangar.send = pda.send = send
	guild.made = {60: hangar, 50: pda}
	g.discord.ship_channels["0100"] = {ch.SHIP_HANGAR: 60}
	g.players["0001"] = Player(id="0001", discord_user_id=1, pda_channel_id=50)
	notices = [
		Notice(HANGAR, "<@2> has arrived.", "0100"),
		Notice(PDA, "<@2> needs you.", "0001", ping=True),
	]
	asyncio.run(ops.post_notices(guild, g, notices))
	assert sent == [
		"**@P1** is wounded.",
		"**@P2** has arrived.",
		"<@1> **@P2** needs you.",  # a real ping to the PDA's owner
	]


def _watcher(id):
	member = object.__new__(discord.Member)
	member._user = discord.Object(id)
	return member


def _watchable(id, name):
	channel = _Channel(id, name)
	channel.mention = f"<#{id}>"
	channel.overwrites_for = lambda target: channel.overwrites.get(
		target, discord.PermissionOverwrite()
	)

	async def set_permissions(target, *, overwrite):
		channel.overwrites.pop(target, None)
		if overwrite is not None:
			channel.overwrites[target] = overwrite

	channel.set_permissions = set_permissions
	return channel


def test_watch_takes_a_ship(monkeypatch):
	from test_bot import load_cogs, make_bot

	bot = make_bot()
	asyncio.run(load_cogs(bot))
	cog = bot.get_cog("PlayerCommands")
	replies = []

	async def nothing(*args, **kwargs):
		return None

	async def reply(interaction, text, **kwargs):
		replies.append(text)

	code = cog._watch.__func__.__globals__  # the extension's own module
	monkeypatch.setitem(code, "defer", nothing)
	monkeypatch.setitem(code, "reply", reply)

	for state in ("initializing", "in progress"):
		guild, g = _Guild(), Galaxy(1, state=state)
		guild.id, gm = 1, _watcher(9)
		monkeypatch.setattr(cog.galaxies, "get", lambda id: g)
		for id, name in (("0100", "Aegis"), ("0200", "Dionysus")):
			g.ships[id] = Ship(id=id, name=name, coordinates="12903")
		# 1 and the controller (9) are Aegis crew, 2 isn't.
		if state == "in progress":
			for user, crew in ((1, ["0100"]), (2, []), (9, ["0100"])):
				id = f"{user:04d}"
				g.players[id] = Player(
					id=id, discord_user_id=user, crew_affiliations=crew
				)
		else:
			guild.roles = [_RoleWithMembers("Aegis Crew", [_Holder(1), _Holder(9)])]
		pdas = {user: _watchable(50 + user, f"pda-{user}") for user in (1, 2, 9)}
		pdas[9].overwrites = {gm: ops.PDA_ACCESS}
		guild.made = {c.id: c for c in pdas.values()}
		g.discord.pdas = {user: c.id for user, c in pdas.items()}
		interaction = SimpleNamespace(guild=guild, user=gm)

		def run(player, ship, watch):
			asyncio.run(cog._watch(interaction, player, ship, watch=watch))

		run(None, "Aegis", True)
		assert pdas[1].overwrites == {gm: ops.PDA_WATCH} and pdas[2].overwrites == {}
		# Watching again updates permissions given by an older version.
		pdas[1].overwrites = {gm: discord.PermissionOverwrite(view_channel=True)}
		run(None, "Aegis", True)
		assert pdas[1].overwrites == {gm: ops.PDA_WATCH}
		run(None, "Aegis", False)
		assert pdas[1].overwrites == {}
		run(None, None, True)
		assert gm in pdas[1].overwrites and gm in pdas[2].overwrites
		run(None, None, False)
		assert pdas[1].overwrites == pdas[2].overwrites == {}
		assert pdas[9].overwrites == {gm: ops.PDA_ACCESS}  # their own, untouched
		with pytest.raises(UserError, match="Nobody in the Dionysus"):
			run(None, "Dionysus", True)
		with pytest.raises(UserError, match="not both"):
			run(gm, "Aegis", True)
		with pytest.raises(UserError, match="your own PDA"):
			run(gm, None, True)

		# One refusal doesn't stop the rest, and is reported.
		works = pdas[1].set_permissions

		async def refuse(target, *, overwrite):
			raise discord.HTTPException(SimpleNamespace(status=500, reason="no"), "no")

		pdas[1].set_permissions = refuse
		run(None, None, True)
		assert gm in pdas[2].overwrites and gm not in pdas[1].overwrites
		assert "watching 1 PDA(s): <#52>" in replies[-1]
		assert "refused 1 (run this again): <#51>" in replies[-1]
		pdas[1].set_permissions = works
		run(None, None, False)

		# Someone who stops being a controller keeps only their own PDA.
		run(None, None, True)
		asyncio.run(ops.stop_watching(guild, g, gm))
		assert pdas[1].overwrites == pdas[2].overwrites == {}
		assert pdas[9].overwrites == {gm: ops.PDA_ACCESS}


def test_updatepermissions_corrects_everyone(monkeypatch):
	from adama.cogs.players import permissions_report
	from adama.config import RolesConfig

	guild, g = _Guild(), Galaxy(1, state="in progress")
	roles = RolesConfig()
	ship = Ship(id="0100", name="Aegis", coordinates="12903")
	g.ships["0100"] = ship
	names = {1: "Player", 2: "Waiting", 3: "Outsider", 4: "Controller", 5: "Left"}
	people = {id: _watcher(id) for id in names}
	monkeypatch.setattr(discord.Member, "display_name", property(lambda m: names[m.id]))
	monkeypatch.setattr(discord.Member, "voice", None)
	monkeypatch.setattr(ops, "is_gm", lambda member, roles: member.id == 4)
	guild.get_member = people.get
	guild.name, guild.roles = "server", []
	g.players["0001"] = Player(
		id="0001", discord_user_id=1, location="0100", pda_channel_id=51
	)
	g.discord.admitted = [2]
	hangar, bridge, lobby = (
		_watchable(id, name)
		for id, name in ((20, "hangar"), (21, "bridge"), (22, "pregame-chat"))
	)
	pdas = [_watchable(50 + id, f"pda-{id}") for id in (1, 2, 5)]
	g.discord.ship_channels["0100"] = {ch.SHIP_HANGAR: 20, ch.SHIP_BRIDGE: 21}
	g.discord.channels[ch.PREGAME_CHAT] = 22
	g.discord.pdas = {1: 51, 2: 52, 5: 55}
	guild.made = {c.id: c for c in (hangar, bridge, lobby, *pdas)}

	async def fetch_channels(guild):
		return dict(guild.made)

	monkeypatch.setattr(ops, "fetch_channels", fetch_channels)
	stray = discord.PermissionOverwrite(view_channel=True)
	bridge.overwrites = {people[1]: stray, people[3]: stray}  # neither is crew
	lobby.overwrites = {people[1]: stray}
	pdas[0].overwrites = {people[3]: ops.PDA_WATCH, people[4]: stray}
	pdas[2].overwrites = {people[5]: ops.PDA_ACCESS}  # no longer in the lobby

	def run(*ids):
		members = [people[id] for id in ids]
		return asyncio.run(ops.update_permissions(guild, g, members, roles))

	# One person: nobody else is touched.
	result = run(1)
	assert not result.failed and {what.split("#")[1] for _, what in result.changed} == {
		"hangar",
		"bridge",
		"pregame-chat",
		"pda-1",
	}
	assert hangar.overwrites[people[1]].send_messages
	assert pdas[0].overwrites[people[1]] == ops.PDA_ACCESS
	assert bridge.overwrites == {people[3]: stray} and lobby.overwrites == {}

	result = run(*names)
	assert not result.failed and bridge.overwrites == {}
	assert set(lobby.overwrites) == {people[2]}
	assert pdas[0].overwrites == {people[1]: ops.PDA_ACCESS, people[4]: ops.PDA_WATCH}
	assert pdas[1].overwrites == {people[2]: ops.PDA_ACCESS}  # nobody starts watching
	assert pdas[2].overwrites == {}
	report = permissions_report(result)
	assert "- **@Outsider**: removed from #bridge, removed from #pda-1" in report
	assert "- **@Controller**: corrected in #pda-1" in report
	assert "already" in permissions_report(run(*names))

	# A refusal is reported, and doesn't stop the rest.
	async def refuse(target, *, overwrite):
		raise discord.HTTPException(SimpleNamespace(status=500, reason="no"), "no")

	bridge.overwrites, bridge.set_permissions = {people[3]: stray}, refuse
	lobby.overwrites = {}
	result = run(*names)
	assert result.failed == [(people[3], "couldn't change #bridge")]
	assert people[2] in lobby.overwrites
	assert "refused 1" in permissions_report(result)

	# The channel list failing: nothing is done the first time, but once changes have
	# been made they're finished from the first list.
	answers = iter([True, False, False])

	async def flaky(guild):
		if next(answers):
			return dict(guild.made)
		raise discord.HTTPException(SimpleNamespace(status=500, reason="no"), "no")

	monkeypatch.setattr(ops, "fetch_channels", flaky)
	lobby.overwrites = {}
	run(*names)
	assert people[2] in lobby.overwrites
	answers = iter([False])
	with pytest.raises(UserError, match="nothing was changed"):
		run(*names)


def test_updatepermissions_uses_current_roles(monkeypatch):
	"""The option's member is a snapshot from when the command was sent."""
	from test_bot import load_cogs, make_bot

	bot = make_bot()
	asyncio.run(load_cogs(bot))
	cog = bot.get_cog("PlayerCommands")
	sent, current = SimpleNamespace(id=5), SimpleNamespace(id=5)
	checked = []

	async def nothing(*args, **kwargs):
		return None

	async def update(guild, galaxy, members, roles):
		checked.extend(members)
		return ops.PermissionsUpdate()

	used = type(cog)._watch.__globals__
	monkeypatch.setitem(used, "defer", nothing)
	monkeypatch.setitem(used, "reply", nothing)
	monkeypatch.setattr(used["ops"], "update_permissions", update)
	monkeypatch.setattr(cog.galaxies, "get", lambda id: Galaxy(1, state="in progress"))
	guild = SimpleNamespace(id=1, get_member=lambda id: current)
	interaction = SimpleNamespace(guild=guild)
	asyncio.run(cog.updatepermissions.callback(cog, interaction, sent))
	assert checked == [current] and checked[0] is current


def test_fetching_channels_skips_kinds_discord_py_does_not_know():
	def channel(id, type):
		allow = str(discord.Permissions(view_channel=True).value)
		return {
			"id": str(id),
			"type": type,
			"name": f"c{id}",
			"position": 0,
			"parent_id": None,
			"bitrate": 64000,
			"user_limit": 0,
			"permission_overwrites": [
				{"id": "9", "type": 1, "allow": allow, "deny": "0"}
			],
		}

	class Http:
		async def get_all_guild_channels(self, guild_id):
			kinds = enumerate((0, 2, 4, 20, 16, 15), start=1)
			return [channel(id, type) for id, type in kinds]

	guild = SimpleNamespace(id=1, _state=SimpleNamespace(http=Http()))
	found = asyncio.run(ops.fetch_channels(guild))
	assert list(found) == [1, 2, 3, 6]
	assert isinstance(found[6], discord.ForumChannel)
	assert isinstance(found[1], discord.TextChannel)
	assert isinstance(found[2], discord.VoiceChannel)
	for c in found.values():
		mine = c.overwrites_for(_watcher(9))
		assert mine == discord.PermissionOverwrite(view_channel=True)


def test_updatepermissions_corrects_roles_and_empties_lost_voice(monkeypatch):
	from adama.config import RolesConfig

	guild, g = _Guild(), Galaxy(1, state="in progress")
	guild.name, roles = "server", RolesConfig()
	crew, press = (
		SimpleNamespace(id=id, name=name)
		for id, name in ((3, "Aegis Crew"), (4, roles.PRESS))
	)
	guild.roles = [crew, press]
	g.ships["0100"] = Ship(id="0100", name="Aegis", coordinates="12903")
	g.discord.ship_channels["0100"] = {ch.SHIP_ROLE: 3, ch.SHIP_VC_BRIDGE: 30}
	voice = _watchable(30, "Bridge")
	guild.made = {30: voice}

	class Person:
		bot = False

		def __init__(self, id, roles, inside):
			self.id, self.roles, self.inside = id, roles, inside
			self.display_name = f"P{id}"
			self.voice = SimpleNamespace(channel=voice) if inside else None

		async def add_roles(self, role, reason):
			self.roles.append(role)

		async def remove_roles(self, role, reason):
			self.roles.remove(role)

		async def fetch_voice(self):
			return SimpleNamespace(channel=self.inside)

		async def move_to(self, channel):
			self.inside = channel

	# 1 is Aegis crew but has the Press role instead; 2 and 3 aren't players, and only 3
	# (a controller, by role) may be in the Bridge VC.
	player, outsider, control = (
		Person(1, [press], None),
		Person(2, [press], voice),
		Person(3, [], voice),
	)
	people = {p.id: p for p in (player, outsider, control)}
	guild.get_member = people.get
	g.players["0001"] = Player(id="0001", discord_user_id=1, crew_affiliations=["0100"])
	voice.overwrites = {outsider: discord.PermissionOverwrite(connect=True)}
	voice.permissions_for = lambda m: SimpleNamespace(
		view_channel=True, connect=m is control or m in voice.overwrites
	)
	monkeypatch.setattr(ops, "is_gm", lambda member, roles: member is control)

	async def fetch_channels(guild):
		return dict(guild.made)

	monkeypatch.setattr(ops, "fetch_channels", fetch_channels)
	result = asyncio.run(ops.update_permissions(guild, g, list(people.values()), roles))
	assert player.roles == [crew] and outsider.roles == [press]  # not a player
	assert outsider.inside is None and control.inside is voice
	assert not result.failed
	assert [what for m, what in result.changed if m is player] == [
		"given the Aegis Crew role",
		"lost the Press role",
	]
	assert (outsider, "disconnected from Bridge") in result.changed

	# Two roles with an office's name: a holder needs only one, others get neither.
	press2 = SimpleNamespace(id=5, name=roles.PRESS)
	guild.roles.append(press2)
	player.roles = [crew, press2]
	g.players["0001"].press = True
	run = lambda: asyncio.run(ops.update_permissions(guild, g, [player], roles))  # noqa: E731
	assert not run().changed and player.roles == [crew, press2]
	g.players["0001"].press = False
	player.roles = [crew, press, press2]
	run()
	assert player.roles == [crew]

	# Refused at first, but through by the end: reported as a change, not a refusal.
	voice.overwrites = {player: discord.PermissionOverwrite(connect=True)}
	works, tries = voice.set_permissions, iter([False, False, True])

	async def slow(target, *, overwrite):
		if not next(tries):
			raise discord.HTTPException(SimpleNamespace(status=500, reason="no"), "no")
		await works(target, overwrite=overwrite)

	voice.set_permissions = slow
	result = run()
	assert not result.failed and result.changed == [(player, "removed from #Bridge")]

	# A player whose update keeps failing is reported, not passed over.
	async def broken(guild, galaxy, player, **kwargs):
		raise discord.HTTPException(SimpleNamespace(status=500, reason="no"), "no")

	monkeypatch.setattr(ops, "sync_player", broken)
	result = asyncio.run(ops.update_permissions(guild, g, [player], roles))
	assert result.failed == [(player, "couldn't be fully updated")]


def test_status_of_one_station(monkeypatch):
	from test_bot import full_galaxy, load_cogs, make_bot

	from adama.status import bridge_status

	bot = make_bot()
	asyncio.run(load_cogs(bot))
	cog = bot.get_cog("GeneralCommands")
	replies = []

	async def reply(interaction, text, **kwargs):
		replies.append((text, kwargs))

	monkeypatch.setitem(type(cog).status.callback.__globals__, "reply", reply)
	g = full_galaxy()
	ship = g.ships["0800"]
	player = Player(id="0001", discord_user_id=1, location=ship.id)
	player.crew_affiliations = [ship.id]
	g.players = {player.id: player}
	g.state = "in progress"
	g.discord.ship_channels = {ship.id: {ch.SHIP_HANGAR: 30, ch.SHIP_BRIDGE: 31}}
	g.discord.pdas = {1: 32}
	monkeypatch.setattr(cog, "galaxy", lambda interaction: g)

	def run(channel, station):
		user = SimpleNamespace(id=1, roles=[])
		interaction = SimpleNamespace(channel_id=channel, user=user)
		asyncio.run(cog.status.callback(cog, interaction, station))
		text, options = replies.pop()
		assert options == {"ephemeral": True}
		return text

	drive = next(s for s in ship.stations.values() if s.name == "Jump Drive")
	effect = drive.damaged_description
	text = run(31, drive.id)
	assert run(31, "jump drive") == text
	assert "does: Allows jumping." in text and f"if damaged: {effect}" in text
	assert "repair: 1× engineer, 3 materials" in text
	assert effect not in bridge_status(g, ship)
	drive.damaged = True
	assert f"damage effect: {effect}" in bridge_status(g, ship)
	assert run(31, drive.id).count(effect) == 1
	assert run(31, "jump") == run(31, f"{drive.id} Jump Drive") == run(31, drive.id)
	# Every station with that name.
	assert run(31, "Laboratory").count("**Laboratory**") == 5
	with pytest.raises(UserError, match="no station"):
		run(31, "Sickbay")
	for elsewhere in (30, 32):
		with pytest.raises(UserError, match="bridge channel"):
			run(elsewhere, drive.id)
	player.crew_affiliations = []
	with pytest.raises(UserError, match="Only crew"):
		run(31, drive.id)

	def suggest(channel, typed):
		interaction = SimpleNamespace(channel_id=channel)
		found = asyncio.run(cog.status_station_autocomplete(interaction, typed))
		return [c.value for c in found]

	assert suggest(31, "jump") == [drive.id] and suggest(30, "jump") == []


def test_status_in_a_pregame_channel_shows_the_bridge(monkeypatch):
	from test_bot import load_cogs, make_bot

	from adama.status import bridge_status

	bot = make_bot()
	asyncio.run(load_cogs(bot))
	cog = bot.get_cog("GeneralCommands")
	replies = []

	async def reply(interaction, text, **kwargs):
		replies.append((text, kwargs))

	monkeypatch.setitem(type(cog).status.callback.__globals__, "reply", reply)
	g = Galaxy(1, state="initializing")
	ship = g.ships["0100"] = Ship(id="0100", name="Aegis", coordinates="12903")
	g.discord.ship_channels["0100"] = {ch.SHIP_PREGAME: 30, ch.SHIP_BRIDGE: 31}
	monkeypatch.setattr(cog, "galaxy", lambda interaction: g)

	def run(channel):
		user = SimpleNamespace(id=1, roles=[])
		interaction = SimpleNamespace(channel_id=channel, user=user)
		asyncio.run(cog.status.callback(cog, interaction))
		return replies.pop()

	# Before /startgame, anyone who can see the channel (it needs the crew role).
	assert run(30) == (bridge_status(g, ship), {"ephemeral": True})
	with pytest.raises(UserError, match="hasn't started"):
		run(31)
	# After it, the same people as on the bridge.
	g.state = "in progress"
	with pytest.raises(UserError, match="no character yet"):
		run(30)
	player = Player(id="0001", discord_user_id=1, location="0100")
	g.players["0001"] = player
	with pytest.raises(UserError, match="Only crew"):
		run(30)
	player.crew_affiliations = ["0100"]
	assert run(30) == run(31)
	player.location = "0200"
	with pytest.raises(UserError, match="aren't aboard"):
		run(30)


def test_help_falls_back_when_the_dm_fails(monkeypatch):
	from test_bot import load_cogs, make_bot

	bot = make_bot()
	asyncio.run(load_cogs(bot))
	cog = bot.get_cog("GeneralCommands")
	replies = []

	async def nothing(*args, **kwargs):
		return None

	async def reply(interaction, text, **kwargs):
		replies.append(text)

	async def fail(*args, **kwargs):
		raise discord.HTTPException(
			SimpleNamespace(status=400, reason="no"), "too fast"
		)

	used = type(cog).help.callback.__globals__
	monkeypatch.setitem(used, "defer", nothing)
	monkeypatch.setitem(used, "reply", reply)
	monkeypatch.setattr(used["ops"], "send_long", fail)
	monkeypatch.setattr(cog, "galaxy", lambda interaction: Galaxy(1))
	interaction = SimpleNamespace(guild=object(), user=SimpleNamespace(id=1, roles=[]))
	asyncio.run(cog.help.callback(cog, interaction))
	assert "/travel" in replies[0]


def test_nobody_can_ping_everyone_with_their_name():
	from adama.names import plain_name

	for name in ("everyone", "here"):
		assert f"@{name}" not in plain_name(SimpleNamespace(display_name=name))


def test_long_calls_can_still_be_saluted():
	"""Whatever the length, the saluted message has the PDA's link and the hint."""
	link = "[#pda-zoe](https://discord.com/channels/1/50)"
	for length in (10, 1850, 1880, 1900, 1930, 1950, 1990, 2100, 3950, 5000):
		for text in (
			f"Control: summons from <#50>:\n> {'word ' * (length // 5)}",
			f"{'word ' * (length // 5)}\n📍 <#50>",
		):
			guild, g = _Guild(), Galaxy(1)
			guild.id = 1
			guild.get_member = lambda id: None
			pda = _Channel(50, "pda-zoe")
			pda.permissions_for = lambda m: SimpleNamespace(view_channel=False)
			guild.made, g.discord.pdas = {50: pda}, {7: 50}
			sent, saluted = [], []

			async def send(content, *, allowed_mentions):
				assert 0 < len(content) <= 2000
				sent.append(content)

				async def add_reaction(emoji):
					saluted.append(content)

				return SimpleNamespace(id=1, add_reaction=add_reaction)

			chat = SimpleNamespace(guild=guild, members=["gm"], send=send)
			asyncio.run(ops.send_call(chat, g, text))
			assert saluted == [sent[-1]]
			assert link in sent[-1] and sent[-1].endswith(ops.WATCH_HINT.strip())
			assert "".join(sent).count("word") == length // 5
			assert sum(ops.WATCH_HINT.strip() in c for c in sent) == 1


def test_calls_about_many_pdas_always_fit():
	for count in (2, 18, 19, 20, 21, 22, 40, 60):
		guild, g = _Guild(), Galaxy(1)
		guild.id = 10**18
		guild.get_member = lambda id: None
		for n in range(count):
			pda = _Channel(10**18 + n, f"pda-player-{n}")
			pda.permissions_for = lambda m: SimpleNamespace(view_channel=False)
			guild.made[pda.id] = pda
			g.discord.pdas[n] = pda.id
		sent = []

		async def nothing(*args):
			return None

		async def send(content, *, allowed_mentions):
			assert 0 < len(content) <= 2000
			sent.append(content)
			return SimpleNamespace(id=1, add_reaction=nothing)

		chat = SimpleNamespace(guild=guild, members=["gm"], send=send)
		text = "Lockdown.\n📍 " + " ".join(f"<#{id}>" for id in guild.made)
		asyncio.run(ops.send_call(chat, g, text))
		assert sent[-1].endswith(ops.WATCH_HINT.strip())
		assert sent[-1].count("/channels/") >= min(count, 15)


def test_a_servers_own_tabloid_is_opened_when_picked_up(monkeypatch):
	from dataclasses import replace

	from adama.config import RolesConfig

	async def nothing(*args):
		return None

	monkeypatch.setattr(ops, "grant_gm_commands", nothing)
	monkeypatch.setattr(ch, "CATEGORIES", [])
	monkeypatch.setattr(ch, "CHANNELS", [replace(ch.SPECS[ch.TABLOID], category=None)])
	guild, g = _Guild(), Galaxy(1)
	guild.get_role = lambda id: None
	roles = RolesConfig()
	names = [roles.CONTROL, *ops.office_role_names(roles)]
	guild.roles = [SimpleNamespace(name=name) for name in names]
	theirs = _text_channel(70, "tabloid")
	hidden = discord.PermissionOverwrite(view_channel=False)
	theirs.overwrites = {guild.default_role: hidden}
	theirs.overwrites_for = theirs.overwrites.get
	guild.channels, guild.made = [theirs], {70: theirs}
	asyncio.run(ops.ensure_server(guild, g, roles))
	assert g.discord.channels[ch.TABLOID] == 70
	assert theirs.overwrites[guild.default_role].send_messages
	# Later start-ups leave it as the server has it.
	theirs.overwrites[guild.default_role] = hidden
	asyncio.run(ops.ensure_server(guild, g, roles))
	assert theirs.overwrites[guild.default_role] == hidden


def test_summoning_control_from_your_pda_leaves_a_copy_there(monkeypatch):
	from test_bot import load_cogs, make_bot

	bot = make_bot()
	asyncio.run(load_cogs(bot))
	cog = bot.get_cog("GeneralCommands")
	calls, copies = [], []

	async def nothing(*args, **kwargs):
		return None

	async def send_call(chat, galaxy, text, **kwargs):
		calls.append(text)

	async def send(text, **kwargs):
		copies.append(text)

	monkeypatch.setitem(cog.control.callback.__globals__, "reply", nothing)
	monkeypatch.setattr(ops, "send_call", send_call)
	monkeypatch.setattr(ops, "get_text", lambda *args: None)
	guild, g = _Guild(), Galaxy(1)
	guild.id, guild.get_member, guild.roles = 1, lambda id: None, []
	monkeypatch.setattr(cog.galaxies, "get", lambda id: g)
	pda, hangar = _text_channel(50, "pda-p1"), _text_channel(60, "aegis-hangar")
	pda.send = hangar.send = send
	g.discord.pdas = {1: 50}

	def summon(user, channel, message, controller="all"):
		interaction = SimpleNamespace(guild=guild, user=_Holder(user), channel=channel)
		asyncio.run(cog.control.callback(cog, interaction, controller, message))

	summon(1, pda, "Can I bribe them?")
	summon(1, pda, None)
	assert copies == [
		"You summoned control:\n> Can I bribe them?",
		"You summoned control.",
	]
	# Not from elsewhere, nor for a controller in someone else's PDA.
	summon(1, hangar, "Help")
	summon(2, pda, "Help")
	assert len(copies) == 2 and len(calls) == 4
	# A controller must be picked: "all", or one from the list.
	for missing in ("", "  ", "Bob"):
		with pytest.raises(UserError, match="(?i)pick a controller"):
			summon(1, pda, "Help", missing)
	assert len(calls) == 4


def test_combat_notices_ping_first_responders():
	from adama.config import RolesConfig
	from adama.rules import COMBAT, Notice

	guild, g = _Guild(), Galaxy(1)
	roles = RolesConfig()
	role = SimpleNamespace(id=5, name=roles.FIRST_RESPONDER, mention="<@&5>")
	guild.roles, guild.get_member = [role], lambda id: None
	combat = _text_channel(70, "combat-12903")
	guild.made = {70: combat}
	g.get_or_create_coordinates("12903").combat_text_channel_id = 70
	sent = []

	async def send(text, *, allowed_mentions):
		sent.append((text, allowed_mentions.roles))

	combat.send = send
	notice = Notice(COMBAT, "The Aegis has arrived.", "12903", ping=True)
	asyncio.run(ops.post_notices(guild, g, [notice], roles))
	assert sent == [("<@&5> The Aegis has arrived.", [role])]


def test_sickbay_patient_option(monkeypatch):
	"""Suggested for Sickbays only, and refused before the player picks any crew."""
	from test_bot import load_cogs, make_bot

	from adama.models.station import Station
	from adama.models.unit import Unit
	from adama.rules import GameError

	bot = make_bot()
	asyncio.run(load_cogs(bot))
	cog = bot.get_cog("ShipCommands")
	ship = Ship(id="0100", name="Aegis", coordinates="12903")
	for id, name in (("0110", "Sickbay"), ("0111", "Workshop")):
		ship.stations[id] = Station(id=id, name=name)
		ship.stations[id].input.crew_amount = 1
	ship.units["0170"] = Unit("0170", "Work Team", "0100", damaged=True)
	ship.units["0171"] = Unit("0171", "Work Team", "0100")
	monkeypatch.setattr(cog, "gm", lambda interaction: False)
	monkeypatch.setattr(cog, "galaxy", lambda interaction: Galaxy(1))
	monkeypatch.setattr(cog, "channel_ship", lambda interaction: ship)
	# The loaded extension is its own copy of the module, so patch what the cog uses.
	used = type(cog)._with_crew.__globals__
	monkeypatch.setitem(used, "ship_here", lambda *args, **kwargs: ship)

	def suggested(station):
		interaction = SimpleNamespace(namespace=SimpleNamespace(station=station))
		found = asyncio.run(cog.patient_autocomplete(interaction, ""))
		return [choice.value for choice in found]

	assert suggested("0110") == ["0170"]
	assert suggested("0111") == suggested(None) == []
	# No followup on this interaction: showing the crew list would fail.
	with pytest.raises(GameError, match="needs a damaged unit"):
		asyncio.run(
			cog.activate.callback(cog, SimpleNamespace(), "0110", choose_crew=True)
		)


def test_only_control_can_force_a_jump(monkeypatch):
	from test_bot import load_cogs, make_bot

	bot = make_bot()
	asyncio.run(load_cogs(bot))
	cog = bot.get_cog("TravelCommands")
	monkeypatch.setattr(cog, "gm", lambda interaction: False)
	interaction = SimpleNamespace(guild=SimpleNamespace(id=1))
	with pytest.raises(UserError, match="Only control"):
		asyncio.run(cog.jump.callback(cog, interaction, force=True))


def test_jump_countdown_starts_even_if_a_message_fails(monkeypatch):
	from test_bot import load_cogs, make_bot

	bot = make_bot()
	asyncio.run(load_cogs(bot))
	cog = bot.get_cog("TravelCommands")
	g = Galaxy(1, state="in progress")
	ship = Ship(id="0100", name="Aegis", coordinates="12903")
	ship.next_coordinates = "55555"
	g.ships[ship.id] = ship
	started = []

	async def fail(*args, **kwargs):
		raise discord.HTTPException(SimpleNamespace(status=500, reason=""), "down")

	def start_countdown(coroutine):
		coroutine.close()
		started.append(ship.jumping)

	code = cog.jump.callback.__globals__
	monkeypatch.setitem(code, "ship_here", lambda *args, **kwargs: ship)
	monkeypatch.setattr(cog, "gm", lambda interaction: True)
	monkeypatch.setattr(cog, "galaxy", lambda interaction: g)
	monkeypatch.setattr(cog, "finish", fail)
	monkeypatch.setattr(cog, "start_countdown", start_countdown)
	interaction = SimpleNamespace(guild=SimpleNamespace(id=1))
	with pytest.raises(discord.HTTPException):
		asyncio.run(cog.jump.callback(cog, interaction, force=True))
	assert started == [True]


def test_loadship_adds_a_ship_to_a_running_game(monkeypatch):
	from test_bot import load_cogs, make_bot

	from adama.rules import players as player_rules
	from adama.rules import turns

	bot = make_bot()
	asyncio.run(load_cogs(bot))
	cog = bot.get_cog("GameCommands")
	path = Path(__file__).parent.parent / "shipdefs"
	g = Galaxy(1, state="in progress", turn_number=3)
	ships, _ = validate_ship_files(
		[ShipFile("aegis.json", (path / "aegis.json").read_bytes())], g
	)
	g.add_ship(ships[0])
	player = Player(id="0001", discord_user_id=1, location="0100")
	g.players["0001"] = player

	guild = _Guild()
	guild.id, control = 1, guild.control
	posted, replies, refreshed = [], [], []

	class Setup:
		async def send(self, text, **kwargs):
			posted.append(text)

	async def nothing(*args, **kwargs):
		return None

	async def reply(interaction, text, **kwargs):
		replies.append(text)

	async def send_long(channel, text, **kwargs):
		posted.append(text)

	async def refresh(guild, galaxy):
		refreshed.append(galaxy)

	used = type(cog).loadship.callback.__globals__
	monkeypatch.setitem(used, "defer", nothing)
	monkeypatch.setitem(used, "reply", reply)
	shared = used["ops"]
	guild.crew.name = ch.crew_role_name("Dione")
	monkeypatch.setattr(shared, "_create", guild.create)
	monkeypatch.setattr(shared, "get_control_role", lambda guild, roles: control)
	monkeypatch.setattr(shared, "get_text", lambda guild, galaxy, key: Setup())
	monkeypatch.setattr(shared, "send_long", send_long)
	monkeypatch.setattr(shared, "update_fleet_status", refresh)
	monkeypatch.setattr(cog.galaxies, "get", lambda id: g)
	monkeypatch.setattr(cog.galaxies, "save", lambda galaxy: None)

	content = (path / "dione.json").read_bytes()

	async def read():
		return content

	file = SimpleNamespace(filename="dione.json", size=len(content), read=read)
	interaction = SimpleNamespace(guild=guild)
	asyncio.run(cog.loadship.callback(cog, interaction, file))

	dione = g.ship_by_name("Dione")
	assert dione is not None and g.council_chambers_ship is not None
	assert g.players == {"0001": player} and g.turn_number == 3  # the game carries on
	created = g.discord.ship_channels[dione.id]
	assert {ch.SHIP_HANGAR, ch.SHIP_BRIDGE, ch.SHIP_ROLE} <= created.keys()
	assert ch.SHIP_PREGAME not in created
	assert replies == ["Loaded Dione."] and refreshed == [g]
	# It's a ship like any other: it can be crewed, and takes part in the next turn.
	player_rules.add_team(g, player, dione)
	g.end_turn_warned = True
	assert turns.end_turn(g).ended

	# The same file again is refused, and changes nothing.
	with pytest.raises(UserError, match="already loaded"):
		asyncio.run(cog.loadship.callback(cog, interaction, file))
	assert len(g.ships) == 2


class _Forum(_Channel, discord.ForumChannel):
	overwrites = category = None  # plain attributes, not Discord's properties


def test_control_notes_becomes_a_forum_or_stays_text(monkeypatch):
	from dataclasses import replace

	from adama.config import RolesConfig

	async def nothing(*args):
		return None

	monkeypatch.setattr(ops, "grant_gm_commands", nothing)
	monkeypatch.setattr(ch, "CATEGORIES", [])
	spec = replace(ch.SPECS[ch.CONTROL_NOTES], category=None)
	monkeypatch.setattr(ch, "CHANNELS", [spec])
	monkeypatch.setattr(ops, "_no_forums", set())
	roles = RolesConfig()
	for forums in (True, False):
		guild, g = _Guild(), Galaxy(1)
		guild.id, guild.name = 1, "Galactica"
		guild.get_role = lambda id: None
		names = [roles.CONTROL, *ops.office_role_names(roles)]
		guild.roles = [SimpleNamespace(name=name) for name in names]
		old = _text_channel(70, "control-notes")
		old.position = 3
		guild.channels, guild.made = [old], {70: old}
		g.discord.channels[ch.CONTROL_NOTES] = 70
		tries = []

		async def create_forum(name, **kwargs):
			tries.append(name)
			if not forums:
				raise discord.HTTPException(SimpleNamespace(status=400, reason=""), "")
			forum = _Forum(71, name)
			guild.channels.append(forum)
			guild.made[71] = forum
			return forum

		guild.create_forum = create_forum
		for _ in range(2):
			asyncio.run(ops.ensure_server(guild, g, roles))
		# Made once, then reused; without forums the text channel stays, tried once.
		assert tries == ["control-notes"]
		assert g.discord.channels[ch.CONTROL_NOTES] == (71 if forums else 70)
		assert not old.deleted


def test_ship_delete_keeps_the_pregame_channel_and_restore_reuses_it(monkeypatch):
	guild, g, made = _ship_channels(monkeypatch, "initializing")
	pregame = _text_channel(made.id, made.name)  # a real text channel, as Discord's
	guild.made[made.id] = pregame
	guild.categories = []

	async def create_category(name, *, overwrites):
		category = _Category(900 + len(guild.categories), name, overwrites)
		guild.categories.append(category)
		return category

	guild.create_category = create_category
	g.state = "in progress"
	old = dict(g.discord.ship_channels["0100"])
	pregame.overwrites = {guild.default_role: "hidden", "player": "read"}
	asyncio.run(ops.remove_ship_channels(guild, g, "0100"))
	assert not pregame.deleted
	# Moved to the archive with its own permissions, so its players still read it.
	assert pregame.category.name == ch.ARCHIVE_CATEGORY
	assert pregame.overwrites["player"] == "read"
	assert all(
		guild.made[id].deleted
		for kind, id in old.items()
		if kind not in (ch.SHIP_PREGAME, ch.SHIP_ROLE)
	)
	assert g.discord.ship_channels["0100"] == {
		ch.SHIP_ROLE: old[ch.SHIP_ROLE],
		ch.SHIP_PREGAME: pregame.id,
	}
	assert g.discord.channels_deleted("0100")
	asyncio.run(
		ops.create_ship_channels(
			guild, g, g.ships["0100"], guild.control, old[ch.SHIP_ROLE]
		)
	)
	restored = g.discord.ship_channels["0100"]
	assert restored[ch.SHIP_PREGAME] == pregame.id
	assert pregame.category is guild.made[restored[ch.SHIP_CATEGORY]]
	assert sum("pregame" in c.name for c in guild.made.values()) == 1

	# Deleted again, then a new game: the archived channel is never deleted, but
	# becomes admins-only like everything else in the archive.
	asyncio.run(ops.remove_ship_channels(guild, g, "0100"))
	assert pregame.category.name == ch.ARCHIVE_CATEGORY
	asyncio.run(ops.delete_ship_channels(guild, g, "0100", delete_role=False))
	assert not pregame.deleted and "player" not in pregame.overwrites
	assert pregame.overwrites[guild.default_role].view_channel is False
	assert "0100" not in g.discord.ship_channels


def test_everyone_notices_mention_everyone():
	from adama.rules import Notice

	guild, g = _Guild(), Galaxy(1)
	guild.get_member = lambda id: None
	hangar = _text_channel(71, "hangar")
	guild.made = {71: hangar}
	g.ships["0100"] = Ship(id="0100", name="Aegis", coordinates="12903")
	g.discord.ship_channels["0100"] = {ch.SHIP_HANGAR: 71}
	sent = []

	async def send(text, *, allowed_mentions):
		sent.append((text, allowed_mentions.everyone))

	hangar.send = send
	notice = Notice(HANGAR, "12903 is in lockdown.", "0100", everyone=True)
	asyncio.run(ops.post_notices(guild, g, [notice]))
	assert sent == [("@everyone 12903 is in lockdown.", True)]


def test_user_notices_ping_that_user_in_control_calls(monkeypatch):
	from adama.rules import CONTROL, Notice

	guild, g = _Guild(), Galaxy(1)
	guild.id = 1
	guild.get_member = {7: SimpleNamespace(id=7, display_name="Starbuck")}.get

	class _Chat(_Text):
		members: list = []  # a plain attribute, not Discord's property

	chat = _Chat(80, "control-calls")
	guild.made = {80: chat}
	g.discord.channels[ch.CONTROL_CALLS] = 80
	sent, calls = [], []

	async def send(text, *, allowed_mentions):
		sent.append((text, allowed_mentions.users))

	async def send_call(chat, galaxy, text, *, allowed_mentions, pinged):
		calls.append((text, pinged))

	chat.send = send
	monkeypatch.setattr(ops, "send_call", send_call)
	notices = [
		Notice(CONTROL, "<@7> damaged it.", user=7),
		Notice(CONTROL, "Call.", claim=True, user=7),
		Notice(CONTROL, "Both.", ping=True, claim=True, user=7),
	]
	control = SimpleNamespace(id=2, name=ROLES.CONTROL, mention="<@&2>")
	guild.roles = [control]
	asyncio.run(ops.post_notices(guild, g, notices, ROLES))
	[(text, users)] = sent
	assert text == "<@7> <@7> damaged it." and [u.id for u in users] == [7]
	assert calls == [("<@7> Call.", 7), ("<@&2> <@7> Both.", 7)]


def test_role_group_notices_mention_every_crew_role_or_councillors():
	from adama.rules import COUNCILLORS, CREWS, HANGAR, Notice

	guild, g = _Guild(), Galaxy(1)
	guild.get_member = lambda id: None
	crews = [SimpleNamespace(id=n, name="Crew", mention=f"<@&{n}>") for n in (11, 12)]
	councillor = SimpleNamespace(id=13, name=ROLES.COUNCILLOR, mention="<@&13>")
	guild.roles = [*crews, councillor]
	hangar = _text_channel(71, "hangar")
	guild.made = {71: hangar}
	g.discord.ship_channels = {
		"0100": {ch.SHIP_HANGAR: 71, ch.SHIP_ROLE: 11},
		"0200": {ch.SHIP_ROLE: 12},
	}
	sent = []

	async def send(text, *, allowed_mentions):
		sent.append((text, allowed_mentions.roles))

	hangar.send = send
	notices = [
		Notice(HANGAR, "Lockdown.", "0100", roles=CREWS),
		Notice(HANGAR, "Council.", "0100", roles=COUNCILLORS),
	]
	asyncio.run(ops.post_notices(guild, g, notices, ROLES))
	assert sent == [
		("<@&11> <@&12> Lockdown.", crews),
		("<@&13> Council.", [councillor]),
	]


def test_newscasts_is_opened_to_everyone_unless_the_game_ended(monkeypatch):
	from adama.config import RolesConfig
	from adama.models.galaxy import STATE_ENDED

	async def nothing(*args):
		return None

	monkeypatch.setattr(ops, "grant_gm_commands", nothing)
	monkeypatch.setattr(ch, "CATEGORIES", [ch.SPECS[ch.CAT_FLEET]])
	monkeypatch.setattr(ch, "CHANNELS", [ch.SPECS[ch.NEWSCASTS]])
	guild, g = _Guild(), Galaxy(1)
	guild.get_role = lambda id: None
	roles = RolesConfig()
	names = [roles.CONTROL, *ops.office_role_names(roles)]
	guild.roles = [SimpleNamespace(name=name) for name in names]
	fleet = _Category(60, "Fleet")
	news = _text_channel(70, "newscasts")
	hidden = discord.PermissionOverwrite(view_channel=False)
	news.overwrites = {guild.default_role: hidden}
	news.overwrites_for = news.overwrites.get
	guild.channels, guild.made = [fleet, news], {60: fleet, 70: news}
	g.discord.channels = {ch.CAT_FLEET: 60, ch.NEWSCASTS: 70}
	g.state = STATE_ENDED  # /endgame opened it: left alone
	asyncio.run(ops.ensure_server(guild, g, roles))
	assert news.overwrites[guild.default_role] == hidden
	g.state = "in progress"
	asyncio.run(ops.ensure_server(guild, g, roles))
	public = news.overwrites[guild.default_role]
	assert public.view_channel and public.read_message_history
	assert not public.send_messages
