"""The fleet record: what happened each turn, posted to #fleet-status at /endgame."""

import asyncio
from types import SimpleNamespace

import pytest
from test_ship_rules import galaxy
from test_travel_rules import aboard

from adama import discord_ops as ops
from adama.models import Galaxy
from adama.models.galaxy import STATE_INITIALIZING
from adama.rules import cards, characters, combat, turns
from adama.status import round_record

AEGIS = "0100"


def end_turn(g):
	g.end_turn_warned = True
	assert turns.end_turn(g).ended


def test_events_are_recorded_and_kept_with_the_turn():
	g = galaxy()
	p = aboard(g, AEGIS)
	p.action_cards["0141"] = g.ships[AEGIS].action_cards.pop("0141")
	characters.wound(g, p)
	cards.play(g, p, "0141", "on the Dione")
	combat.lockdown(g, g.ships[AEGIS].coordinates, g.ships[AEGIS])
	combat.end_lockdown(g, g.ships[AEGIS].coordinates)
	characters.brig(g, aboard(g, AEGIS, "0002"))
	characters.kill(g, aboard(g, AEGIS, "0003"))
	events = list(g.turn_events)
	assert len(events) == 6
	assert "was wounded" in events[0] and "on the Dione" in events[1]
	assert events[2].startswith("Lockdown at") and "ended" in events[3]
	assert "brig" in events[4] and "died" in events[5]

	end_turn(g)
	assert g.turn_events == [] and len(g.history) == 1
	entry = g.history[0]
	assert entry.startswith("# Turn 1\n")
	assert all(e in entry for e in events)
	assert "Aegis" in entry  # the fleet overview

	end_turn(g)
	assert g.history[1].startswith("# Turn 2\n") and g.history[1].endswith("none")


def test_nothing_is_recorded_outside_a_game():
	g = galaxy()
	g.state = STATE_INITIALIZING
	characters.wound(g, aboard(g, AEGIS))
	assert g.turn_events == []


def test_the_record_is_saved_with_the_game():
	g = galaxy()
	g.turn_events, g.history = ["x"], ["# Turn 1"]
	g.discord.fleet_record_message_ids, g.discord.fleet_record_posted = [5], 1
	again = Galaxy.from_dict(1, g.to_dict(), g.ships, g.players)
	assert again.turn_events == ["x"] and again.history == ["# Turn 1"]
	assert again.discord.fleet_record_message_ids == [5]
	assert again.discord.fleet_record_posted == 1
	old = g.to_dict()
	for key in ("history", "turn_events"):
		del old[key]
	del old["discord"]["fleet_record_message_ids"]
	del old["discord"]["fleet_record_posted"]
	old = Galaxy.from_dict(1, old, g.ships, g.players)
	assert old.history == [] and old.discord.fleet_record_posted == 0


class _Channel:
	def __init__(self, fail_at: int | None = None):
		self.sent: list[str] = []
		self.fail_at = fail_at

	async def send(self, text, allowed_mentions=None):
		if len(self.sent) == self.fail_at:
			raise RuntimeError("Discord fell over")
		self.sent.append(text)
		return SimpleNamespace(id=len(self.sent))


def test_posting_the_record_picks_up_where_it_left_off(monkeypatch):
	g = galaxy()
	long = "\n".join(f"- event {n} " + "x" * 80 for n in range(30))  # two messages
	g.history = [round_record(g, "Turn 1"), "# Turn 2\n" + long]
	channel = _Channel(fail_at=3)  # partway through turn 2
	monkeypatch.setattr(ops, "get_text", lambda *_: channel)
	with pytest.raises(RuntimeError):
		asyncio.run(ops.post_fleet_record(None, g))
	assert g.discord.fleet_record_posted == 3
	channel.fail_at = None
	asyncio.run(ops.post_fleet_record(None, g))
	assert channel.sent[0].startswith("# Fleet record")
	assert channel.sent[1].startswith("# Turn 1") and channel.sent[2].startswith(
		"# Turn 2"
	)
	assert len(channel.sent) == 4 and len(set(channel.sent)) == 4  # nothing twice
	assert g.discord.fleet_record_message_ids == [1, 2, 3, 4]
	asyncio.run(ops.post_fleet_record(None, g))  # already posted: nothing more
	assert len(channel.sent) == 4


def test_the_record_names_players(monkeypatch):
	g = galaxy()
	g.history = ["# Turn 1\n- <@5> died (Aegis)."]
	channel = _Channel()
	monkeypatch.setattr(ops, "get_text", lambda *_: channel)
	member = SimpleNamespace(id=5, display_name="Starbuck")
	guild = SimpleNamespace(get_member=lambda id: member if id == 5 else None)
	asyncio.run(ops.post_fleet_record(guild, g))
	assert "**@Starbuck** died" in channel.sent[1]


def test_a_retry_posts_the_record_as_first_written(monkeypatch):
	g = galaxy()
	g.history = ["# Turn 1\n- <@5> died (Aegis).", "# Turn 2\n- <@5> was brigged."]
	channel = _Channel(fail_at=2)
	monkeypatch.setattr(ops, "get_text", lambda *_: channel)
	member = SimpleNamespace(id=5, display_name="Starbuck")
	guild = SimpleNamespace(get_member=lambda id: member if id == 5 else None)
	with pytest.raises(RuntimeError):
		asyncio.run(ops.post_fleet_record(guild, g))
	again = Galaxy.from_dict(1, g.to_dict(), g.ships, g.players)
	channel.fail_at = None
	gone = SimpleNamespace(get_member=lambda id: None)  # Starbuck left in between
	asyncio.run(ops.post_fleet_record(gone, again))
	assert "**@Starbuck** was brigged" in channel.sent[2]
