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
	assert any(n.target == BROADCAST for n in notices)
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
	player.dead = True
	assert player_access(galaxy, player) == {}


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
	crew = pregame.overwrites[guild.crew]
	assert crew.view_channel and crew.read_message_history
	assert crew.send_messages is False and crew.send_messages_in_threads is False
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
	assert lines[0] == "- Aegis Crew (2): <@1>, <@2>" and "nobody" in lines[2]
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
	people = [_Holder(10**18 + n) for n in range(120)]
	guild.roles = [_RoleWithMembers("Press", people)]
	g.discord.admitted = [p.id for p in people]
	report = "\n".join(asyncio.run(ops.admit_role_holders(guild, g, ["Press"])))
	chunks = ops.split_message(report)
	assert len(chunks) > 1
	assert all(any(p.mention in c for c in chunks) for p in people)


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

		async def clone(self, *, reason):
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
