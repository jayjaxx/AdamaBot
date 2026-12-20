"""Wounds, death, the brig, action cards and the council."""

import pytest
from test_ship_rules import galaxy
from test_travel_rules import aboard

from adama import channels as ch
from adama.access import IMPERMANENT, IMPERMANENT_READ_ONLY, player_access
from adama.models.player import LOCATION_BRIG
from adama.rules import BRIG, CONTROL, HANGAR, PDA, GameError
from adama.rules import cards
from adama.rules import characters as chars
from adama.rules import council
from adama.rules import players as pl
from adama.rules import shuttles as sh

# Health


def test_wound_blocks_travel_and_calls_control_without_a_sickbay():
	g = galaxy()
	p = aboard(g, "0100")  # the Aegis has a Sickbay
	notices = chars.wound(g, p)
	assert [n.target for n in notices] == [PDA]
	assert "healed at the end of the turn" in notices[0].text
	with pytest.raises(GameError, match="wounded"):
		pl.travel(g, p, "Dione")
	with pytest.raises(GameError, match="already wounded"):
		chars.wound(g, p)
	chars.heal(p)
	assert not p.wounded

	far = aboard(g, "0600", "0002")  # the Lucas has none
	g.ships["0100"].stations[
		next(s.id for s in g.ships["0100"].stations.values() if s.name == "Sickbay")
	].riot = True  # a riot doesn't stop a Sickbay
	notices = chars.wound(g, far)
	pda = next(n for n in notices if n.target == PDA)
	call = next(n for n in notices if n.target == CONTROL)
	assert "Control has been alerted" in pda.text and "/control" in pda.text
	assert call.claim and "<@2>" in call.text and "Aegis, Dione" in call.text


def test_endturn_heals_in_the_brig_ship_sickbay():
	from adama.rules import turns

	g = galaxy()
	prisoner = aboard(g, "0200")
	chars.brig(g, prisoner)  # the brig is on the Aegis, which has a Sickbay
	notices = chars.wound(g, prisoner)
	assert not any(n.target == CONTROL for n in notices)
	turns.end_turn(g)
	turns.end_turn(g)  # the first is refused: no morale rolls
	assert not prisoner.wounded


def test_kill_and_resurrect_restore_everything():
	g = galaxy()
	p = aboard(g, "0100")
	p.president = p.first_responder = True
	p.action_cards["0140"] = g.ships["0100"].action_cards.pop("0140")
	sh.launch(g, p, g.ships["0100"], "Cyclops", "Dione")
	notices = chars.kill(g, p)
	assert p.dead and not p.president and not p.crew_affiliations
	assert p.location == "" and not g.launches
	assert "0140" in p.action_cards  # the ghost keeps the cards
	assert player_access(g, p) == {}
	assert any(n.target == PDA and "died" in n.text for n in notices)
	p.stored_state["roles"] = ["Aegis Crew", "President"]  # filled in by the cog

	with pytest.raises(GameError, match="already dead|is dead"):
		chars.kill(g, p)
	chars.resurrect(g, p, None)
	assert not p.dead and p.president and p.first_responder
	assert p.crew_affiliations == ["0100"] and p.location == "0100"
	assert chars.stored_roles(p) == ["Aegis Crew", "President"]


def test_resurrect_somewhere_else_or_without_a_crew():
	g = galaxy()
	p = aboard(g, "0100", crew=False)
	chars.kill(g, p)
	with pytest.raises(GameError, match="choose where"):
		chars.resurrect(g, p, None)
	chars.resurrect(g, p, g.ships["0200"])
	assert p.location == "0200"


def test_brig_and_unbrig():
	g = galaxy()
	p = aboard(g, "0200")
	p.clearances.append("0101")
	notices = chars.brig(g, p)
	assert p.brigged and p.location == LOCATION_BRIG and not p.clearances
	assert {n.target for n in notices} == {HANGAR, PDA, BRIG}
	assert pl.current_ship(g, p).id == "0100"  # the brig is on the Aegis
	chars.move_brig(g, g.ships["0200"])
	assert pl.current_ship(g, p).id == "0200"  # brigged players move with it
	chars.unbrig(g, p)
	assert not p.brigged and p.location == "0200"
	g.brig_ship = None
	with pytest.raises(GameError, match="no brig"):
		chars.brig(g, p)


# Action cards


def test_take_leave_and_give_cards():
	g = galaxy()
	aegis = g.ships["0100"]
	crew, visitor = aboard(g, "0100"), aboard(g, "0100", "0002", crew=False)
	with pytest.raises(GameError, match="Only crew"):
		cards.take(g, visitor, aegis, "0140")
	cards.take(g, crew, aegis, "0140")
	assert "0140" in crew.action_cards and "0140" not in aegis.action_cards
	with pytest.raises(GameError, match="only be given to crew"):
		cards.give(g, crew, "0140", visitor)  # affiliation restricted
	crew.action_cards["0140"].affiliation_restricted = False
	notices = cards.give(g, crew, "0140", visitor)
	assert "0140" in visitor.action_cards and len(notices) == 2
	cards.leave(visitor, aegis, "0140")
	assert "0140" in aegis.action_cards
	elsewhere = aboard(g, "0200", "0003")
	cards.take(g, crew, aegis, "0141")
	with pytest.raises(GameError, match="same ship"):
		cards.give(g, crew, "0141", elsewhere)


def test_playing_cards():
	g = galaxy()
	p = aboard(g, "0100")
	single = g.ships["0100"].action_cards.pop("0141")  # not retained
	kept = g.ships["0100"].action_cards.pop("0140")  # retained
	once = g.ships["0800"].action_cards.pop("0840")  # once per turn
	for card in (single, kept, once):
		p.action_cards[card.id] = card
	notices = cards.play(g, p, "0141", "on the Dione")
	assert notices[0].target == CONTROL and notices[0].ping
	assert "on the Dione" in notices[0].text and "0141" not in p.action_cards
	assert not notices[0].user  # the Aegis has no primary controller
	g.ships["0100"].primary_controller = 7
	notices = cards.play(g, p, "0140", None)
	assert notices[0].user == 7 and not notices[0].ping and notices[0].claim
	assert "0140" in p.action_cards and not kept.exhausted
	cards.play(g, p, "0840", None)
	assert once.exhausted
	with pytest.raises(GameError, match="already been used"):
		cards.play(g, p, "0840", None)


def test_status_shows_card_details():
	from adama.status import bridge_status, pda_status

	g = galaxy()
	p = aboard(g, "0100")
	aegis = g.ships["0100"]
	card = aegis.action_cards["0140"]
	card.description = "Reroll one die."
	card.retained, card.once_per_turn = True, True
	assert "`0140` **" in bridge_status(
		g, aegis
	) and "(once per turn; restricted to Aegis crew): Reroll one die." in bridge_status(
		g, aegis
	)
	cards.take(g, p, aegis, "0140")
	card.affiliation_restricted, card.once_per_turn = False, False
	assert "(reusable): Reroll one die." in pda_status(g, p)
	card.retained = False
	assert "(single use)" in pda_status(g, p)


def test_control_card_commands():
	g = galaxy()
	p = aboard(g, "0100")
	card, notices = cards.conjure(g, "Lucky Break", p, None)
	assert card.id == "9940" and card.affiliation == "0100" and notices
	assert card.id in p.action_cards
	cards.set_description(g, card.id, "Reroll one die.")
	cards.set_retain(g, card.id, "once")
	assert card.retained and card.once_per_turn
	cards.set_affiliation(g, card.id, g.ships["0200"], False)
	assert card.affiliation == "0200" and not card.affiliation_restricted
	cards.transfer(g, card.id, None, g.ships["0300"])
	assert card.id in g.ships["0300"].action_cards
	with pytest.raises(GameError, match="one of them"):
		cards.transfer(g, card.id, p, g.ships["0300"])
	cards.destroy(g, card.id)
	with pytest.raises(GameError, match="no action card"):
		cards.destroy(g, card.id)


# The council


def test_president_chambers_commands():
	g = galaxy()
	president = aboard(g, "0200", crew=False)
	president.president = True
	councillor = aboard(g, "0300", "0002")
	councillor.councillor = True
	guest = aboard(g, "0200", "0003")
	summoned = council.summon(g, president)
	assert {n.id for n in summoned if n.target == PDA} == {president.id, "0002"}
	assert any(n.target == CONTROL and n.claim for n in summoned)

	chambers_text = 77
	g.discord.channels[ch.COUNCIL_CHAMBERS] = chambers_text
	assert player_access(g, guest)[chambers_text] == IMPERMANENT_READ_ONLY
	assert player_access(g, president)[chambers_text] == IMPERMANENT
	change = council.seal(g, president)
	assert g.council_sealed and guest in change.resync
	assert chambers_text not in player_access(g, guest)
	council.permit(g, president, guest)
	assert guest.permitted
	with pytest.raises(GameError, match="always speak"):
		council.permit(g, president, councillor)
	council.gag(g, president, guest)
	assert not guest.permitted
	council.unseal(g, president)

	president.location = "0100"
	with pytest.raises(GameError, match="aboard the Dione"):
		council.seal(g, president)
	change = council.relocate(g, president, g.ships["0100"])
	assert g.council_chambers_ship == "0100" and guest in change.resync
	with pytest.raises(GameError, match="Only the president"):
		council.summon(g, guest)


def test_elections():
	g = galaxy()
	p = aboard(g, "0100")
	p.permitted = True
	change = council.elect(p, council.COUNCILLOR)
	assert (
		p.councillor and not p.permitted and change.roles == [(p, "councillor", True)]
	)
	council.elect(p, council.PRESIDENT)
	with pytest.raises(GameError, match="already president"):
		council.elect(p, council.PRESIDENT)
	change = council.depose(p, None)
	assert not p.president and not p.councillor and len(change.roles) == 2
	with pytest.raises(GameError, match="doesn't hold"):
		council.depose(p, council.PRESIDENT)


def test_wolves_are_secret():
	from adama.models.galaxy import STATE_INITIALIZING
	from adama.status import pda_status

	g = galaxy()
	p = aboard(g, "0100")
	assert "wolf" not in pda_status(g, p)
	chars.set_wolf(p, True)
	assert p.wolf and "You are a wolf" in pda_status(g, p)
	with pytest.raises(GameError, match="already a wolf"):
		chars.set_wolf(p, True)
	assert "<@1>: Aegis" in chars.wolves_list(g)
	chars.set_wolf(p, False)
	assert chars.wolves_list(g).endswith("none")

	g.state = STATE_INITIALIZING
	with pytest.raises(GameError, match="pregame lobby"):
		chars.set_lobby_wolf(g, 42, True)
	g.discord.admitted.append(42)
	chars.set_lobby_wolf(g, 42, True)
	assert g.lobby_wolves == {42} and "(pregame lobby)" in chars.wolves_list(g)
	from adama.config import RolesConfig

	g.players.clear()
	players, _, _ = pl.start_game(
		g, [pl.LobbyMember(42, frozenset({"Aegis Crew"}))], RolesConfig()
	)
	assert players[0].wolf and not g.lobby_wolves


def test_control_can_stand_in_for_the_president():
	g = galaxy()
	guest = aboard(g, "0300", "0002")  # anywhere: control needn't be in the chambers
	g.ships["0300"].coordinates = g.ships[g.council_chambers_ship].coordinates
	guest.location = g.council_chambers_ship
	assert not any(n.target == CONTROL for n in council.summon(g, None))
	change = council.seal(g, None)
	assert g.council_sealed and "Control sealed" in change.notices[0].text
	council.permit(g, None, guest)
	assert guest.permitted
	council.gag(g, None, guest)
	assert not guest.permitted
	council.unseal(g, None)
	council.relocate(g, None, g.ships["0100"])
	assert g.council_chambers_ship == "0100"


def test_people_aboard_the_brig_ship_can_use_the_brig():
	from adama.access import IMPERMANENT, POST, VOICE

	g = galaxy()
	g.discord.channels[ch.BRIG], g.discord.channels[ch.VC_BRIG] = 61, 62
	guard = aboard(g, "0100")  # the brig is on the Aegis
	visitor = aboard(g, "0100", "0002", crew=False)
	elsewhere = aboard(g, "0200", "0003")
	assert player_access(g, guard)[61] == IMPERMANENT
	assert player_access(g, visitor)[62] == VOICE
	assert 61 not in player_access(g, elsewhere)
	prisoner = aboard(g, "0200", "0004")
	chars.brig(g, prisoner)
	assert player_access(g, prisoner)[61] == POST  # prisoners keep the history
	chars.move_brig(g, g.ships["0200"])
	assert 61 not in player_access(g, guard) and 61 in player_access(g, elsewhere)


def test_brig_status_lists_prisoners():
	from adama.status import brig_status

	g = galaxy()
	assert "aboard the Aegis" in brig_status(g) and "nobody" in brig_status(g)
	chars.brig(g, aboard(g, "0200", "0007"))
	assert "**Currently brigged:** <@7>" in brig_status(g)


def test_brig_refuses_players_at_other_coordinates():
	g = galaxy()  # the brig is on the Aegis
	g.ships["0200"].coordinates = "99999"
	far = aboard(g, "0200")
	with pytest.raises(GameError, match="/movebrig"):
		chars.brig(g, far)
	assert not far.brigged


def test_moving_the_chambers_only_tells_control():
	g = galaxy()
	president = aboard(g, "0100")
	president.president = True
	other = next(s for s in g.ships.values() if s.id != g.council_chambers_ship)
	change = council.relocate(g, president, other)
	assert [n.target for n in change.notices] == [CONTROL]


def test_notes_go_to_players_aboard_ships_at_the_same_coordinates():
	g = galaxy()
	sender, friend = aboard(g, "0100"), aboard(g, "0100", "0002")
	far = aboard(g, "0200", "0003")  # the Dione, at the Aegis's coordinates
	readback, [notice] = pl.note(g, sender, friend, "Meet me\nin the hangar")
	assert notice.target == PDA and notice.id == friend.id and notice.ping
	assert notice.text == "**Note from <@1>:**\n> Meet me\n> in the hangar"
	assert readback.startswith("Note sent to <@2>:")
	_, [notice] = pl.note(g, sender, far, "Over here")
	assert notice.text.startswith("**Note from <@1> (aboard the Aegis):**")
	g.ships["0200"].isolated = True  # isolation and lockdowns don't stop notes
	g.get_or_create_coordinates("12903").locked_down = True
	pl.note(g, sender, far, "Still here")
	g.ships["0200"].coordinates = "55555"
	with pytest.raises(GameError, match="isn't aboard a ship at 12903"):
		pl.note(g, sender, far, "hi")
	with pytest.raises(GameError, match="yourself"):
		pl.note(g, sender, sender, "hi")
	_, [notice] = pl.note(g, None, far, "From above")  # control: anyone, anywhere
	assert notice.text.startswith("**Note from Control:**")
	sender.location = LOCATION_BRIG
	with pytest.raises(GameError, match="aboard a ship"):
		pl.note(g, sender, friend, "hi")


def test_press_permit_and_gag_news_broadcasts():
	g = galaxy()
	press = aboard(g, "0100")
	council.elect(press, council.PRESS)
	guest = aboard(g, "0600", "0002")
	assert council.permit_where(press, None) == council.BROADCASTS
	council.permit_broadcast(press, guest)
	assert guest.broadcast_permitted and not guest.permitted
	with pytest.raises(GameError, match="already permitted"):
		council.permit_broadcast(None, guest)  # control stands in
	with pytest.raises(GameError, match="always speak"):
		council.permit_broadcast(press, press)
	with pytest.raises(GameError, match="Only the press"):
		council.permit_broadcast(guest, press)
	council.gag_broadcast(press, guest)
	assert not guest.broadcast_permitted
	with pytest.raises(GameError, match="isn't permitted"):
		council.gag_broadcast(press, guest)

	# Control, and anyone who is both, must choose; anyone else can't.
	with pytest.raises(GameError, match="Choose where"):
		council.permit_where(None, None)
	press.president = True
	with pytest.raises(GameError, match="president and press"):
		council.permit_where(press, None)
	assert council.permit_where(press, council.CHAMBERS) == council.CHAMBERS
	with pytest.raises(GameError, match="president or the press"):
		council.permit_where(guest, None)

	change = council.depose(press, None)
	assert not press.press and not press.president
	assert (press, council.PRESS, False) in change.roles


def test_press_is_kept_through_death():
	g = galaxy()
	p = aboard(g, "0100")
	p.press = p.broadcast_permitted = True
	chars.kill(g, p)
	assert not p.press
	chars.resurrect(g, p, g.ships["0100"])
	assert p.press and p.broadcast_permitted


def test_press_can_post_in_newscasts():
	g = galaxy()
	g.discord.channels[ch.NEWSCASTS] = 555
	p = aboard(g, "0100")
	assert not player_access(g, p)[555].send
	p.press = True
	assert player_access(g, p)[555].send


def test_permits_stored_at_death_wear_off_at_endturn():
	from adama.rules import turns

	g = galaxy()
	p = aboard(g, "0100")
	p.permitted = p.broadcast_permitted = True
	chars.kill(g, p)
	turns.end_turn(g)
	turns.end_turn(g)  # the first is refused: no morale rolls
	chars.resurrect(g, p, g.ships["0100"])
	assert not p.permitted and not p.broadcast_permitted


def test_brig_cant_move_to_a_destroyed_ship():
	g = galaxy()
	g.ships["0200"].destroyed = True
	with pytest.raises(GameError, match="destroyed"):
		chars.move_brig(g, g.ships["0200"])


def test_players_in_combat_are_where_they_fight():
	"""The commanding ship jumped away and left its first responder fighting."""
	from adama.models.player import LOCATION_COMBAT

	g = galaxy()
	fighter = aboard(g, "0100")
	g.ships["0100"].coordinates = "55555"  # the Aegis (with a Sickbay) jumped away
	fighter.location = LOCATION_COMBAT
	fighter.combat_origin_ship = "0100"
	fighter.combat_coordinates = "12903"
	other = aboard(g, "0200", "0002")
	assert "aboard the Dione" in pl.locate(g, fighter, other)
	assert pl.player_coordinates(g, fighter) == "12903"
	chars.wound(g, fighter)
	assert g.ships["0100"] not in chars.sickbays_near(g, fighter)
