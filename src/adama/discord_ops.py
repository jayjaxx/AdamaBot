"""Discord side effects: permanent channels, ship channels, PDAs and the pregame lobby.

Game rules live in the models; this module only mirrors the game state onto a server.
The bot needs the Administrator permission.
"""

import asyncio
from collections.abc import Coroutine
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any
import logging
import re

import discord

from adama import channels as ch
from adama.access import Access, managed_channels, player_access
from adama.rules.players import current_ship
from adama.config import RolesConfig
from adama.models.galaxy import STATE_ENDED, Galaxy
from adama.models.player import Player
from adama.models.ship import Ship
from adama.rules import (
	BRIDGE,
	BRIG,
	BROADCAST,
	COMBAT,
	CONTROL,
	COUNCIL,
	COUNCILLORS,
	CREWS,
	HANGAR,
	PDA,
	Notice,
)
from adama.names import plain_name, with_names
from adama.perms import GM_COMMAND_PERMISSION, UserError, is_gm
from adama.status import fleet_status, split_message

logger = logging.getLogger(__name__)

NO_MENTIONS = discord.AllowedMentions.none()

GuildChannel = (
	discord.TextChannel
	| discord.VoiceChannel
	| discord.StageChannel
	| discord.ForumChannel
	| discord.CategoryChannel
)


def get_channel(guild: discord.Guild, galaxy: Galaxy, key: str) -> GuildChannel | None:
	channel_id = galaxy.discord.channels.get(key)
	return guild.get_channel(channel_id) if channel_id is not None else None


def get_text(guild: discord.Guild, galaxy: Galaxy, key: str) -> discord.TextChannel:
	channel = get_channel(guild, galaxy, key)
	if not isinstance(channel, discord.TextChannel):
		raise UserError(
			f"The #{ch.SPECS[key].name} channel is missing. Run /startinitialization to recreate it."
		)
	return channel


def get_control_role(guild: discord.Guild, roles: RolesConfig) -> discord.Role | None:
	return discord.utils.get(guild.roles, name=roles.CONTROL)


def check_bot_permissions(guild: discord.Guild) -> None:
	if not guild.me.guild_permissions.administrator:
		raise UserError("ADAMA needs the Administrator permission on this server.")


def _overwrites(
	guild: discord.Guild, visibility: str, control: discord.Role
) -> dict[Any, discord.PermissionOverwrite]:
	everyone = _everyone_overwrite(visibility)
	if everyone is None:
		return {}
	if visibility in (ch.PUBLIC_READ, ch.PUBLIC_POST):
		return {
			guild.default_role: everyone,
			control: discord.PermissionOverwrite(view_channel=True, send_messages=True),
		}
	return {
		guild.default_role: everyone,
		control: discord.PermissionOverwrite(view_channel=True),
	}


def _everyone_overwrite(visibility: str) -> discord.PermissionOverwrite | None:
	"""What @everyone may do in a channel of this visibility (None: the bot sets
	nothing)."""
	if visibility == ch.SERVER_DEFAULT:
		return None
	if visibility == ch.PUBLIC_READ:
		return discord.PermissionOverwrite(
			view_channel=True,
			send_messages=False,
			add_reactions=False,
			read_message_history=True,
		)
	if visibility == ch.PUBLIC_POST:
		return discord.PermissionOverwrite(
			view_channel=True, send_messages=True, read_message_history=True
		)
	return discord.PermissionOverwrite(view_channel=False)


async def _create(
	guild: discord.Guild,
	kind: str,
	name: str,
	category: discord.CategoryChannel | None,
	overwrites: dict | None = None,
) -> GuildChannel:
	kwargs: dict = {"overwrites": overwrites} if overwrites is not None else {}
	if kind == "category":
		return await guild.create_category(name, **kwargs)
	if kind == ch.FORUM:
		try:
			return await guild.create_forum(name, category=category, **kwargs)
		except discord.HTTPException:
			logger.info("Could not create forum %s; using a text channel", name)
		return await guild.create_text_channel(name, category=category, **kwargs)
	if kind == ch.TEXT:
		return await guild.create_text_channel(name, category=category, **kwargs)
	if kind == ch.STAGE:
		try:
			return await guild.create_stage_channel(name, category=category, **kwargs)
		except discord.HTTPException:
			# Stage channels need a Community server.
			logger.info(
				"Could not create stage channel %s; using a voice channel", name
			)
	return await guild.create_voice_channel(name, category=category, **kwargs)


# Servers where Discord refused a forum this run, so a text channel stands in.
_no_forums: set[int] = set()


def _matches(channel: GuildChannel, kind: str) -> bool:
	return {
		"category": isinstance(channel, discord.CategoryChannel),
		ch.TEXT: isinstance(channel, discord.TextChannel),
		# A text channel stands in where the server can't have forums.
		ch.FORUM: isinstance(channel, (discord.ForumChannel, discord.TextChannel)),
		ch.VOICE: isinstance(channel, (discord.VoiceChannel, discord.StageChannel)),
		ch.STAGE: isinstance(channel, (discord.VoiceChannel, discord.StageChannel)),
	}[kind]


def _normalise(name: str, kind: str) -> str:
	# Discord lowercases text channel names and replaces spaces with hyphens.
	return name.lower().replace(" ", "-") if kind in (ch.TEXT, ch.FORUM) else name


async def grant_gm_commands(role: discord.Role) -> None:
	"""Gives the role the permission that shows the control commands (see perms.py)."""
	if role.permissions >= GM_COMMAND_PERMISSION:
		return
	try:
		await role.edit(
			permissions=role.permissions | GM_COMMAND_PERMISSION,
			reason="ADAMA: lets this role see the control commands",
		)
	except discord.Forbidden:
		logger.warning(
			"Can't edit the %s role in %s: move ADAMA's role above it, or players "
			"with it won't see the control commands",
			role.name,
			role.guild.name,
		)


async def ensure_server(
	guild: discord.Guild, galaxy: Galaxy, roles: RolesConfig
) -> discord.Role:
	"""Finds or creates the control role, the office roles and every permanent
	channel, storing the channel IDs."""
	control = get_control_role(guild, roles)
	if control is None:
		control = await guild.create_role(
			name=roles.CONTROL, reason="ADAMA control role"
		)
	# Office roles exist from the start, so control can hand them out in the lobby.
	for name in office_role_names(roles):
		if discord.utils.get(guild.roles, name=name) is None:
			await guild.create_role(name=name, reason="ADAMA office role")
	await grant_gm_commands(control)
	starter = discord.utils.get(guild.roles, name=roles.GAME_STARTER)
	if starter is not None:
		await grant_gm_commands(starter)

	for spec in [*ch.CATEGORIES, *ch.CHANNELS]:
		existing = get_channel(guild, galaxy, spec.key)
		if (
			existing is None
			or not _matches(existing, spec.kind)
			or is_archived(existing)
		):
			existing = next(
				(
					c
					for c in guild.channels
					if c.name == _normalise(spec.name, spec.kind)
					and _matches(c, spec.kind)
					and not is_archived(c)
				),
				None,
			)
			if existing is not None and spec.visibility == ch.PUBLIC_POST:
				# The server's own channel, which may have been hidden.
				await _close_to_everyone(guild, existing, spec.visibility)
		if (
			existing is not None
			and spec.kind == ch.FORUM
			and not isinstance(existing, discord.ForumChannel)
		):
			# A text channel from before it was a forum, or from a server that couldn't
			# have forums then: try a forum again, leaving the text channel as it is.
			forum = next(
				(
					c
					for c in guild.channels
					if c.name == _normalise(spec.name, spec.kind)
					and isinstance(c, discord.ForumChannel)
					and not is_archived(c)
				),
				None,
			)
			if forum is None and guild.id not in _no_forums:
				try:
					forum = await guild.create_forum(
						spec.name,
						category=existing.category,
						overwrites=existing.overwrites,
						position=existing.position,
						reason="ADAMA: #control-notes is a forum now",
					)
					logger.info("Created forum #%s in %s", spec.name, guild.name)
				except discord.HTTPException:
					_no_forums.add(guild.id)
					logger.info(
						"%s can't have forums: keeping #%s", guild.name, spec.name
					)
			if forum is not None:
				existing = forum
		if (
			existing is not None
			and spec.visibility == ch.PUBLIC_READ
			and spec.category is not None
			and ch.SPECS[spec.category].visibility != ch.SERVER_DEFAULT
			and galaxy.state != STATE_ENDED  # /endgame opened it to posting
		):
			# A game channel made public after it was created (e.g. #newscasts).
			await _close_to_everyone(guild, existing, spec.visibility)
		if existing is None:
			category: discord.CategoryChannel | None = None
			overwrites: dict | None = _overwrites(guild, spec.visibility, control)
			if spec.category is not None:
				parent = get_channel(guild, galaxy, spec.category)
				assert isinstance(parent, discord.CategoryChannel)
				category = parent
				# Inherit the category's permissions when they're the same.
				if ch.SPECS[spec.category].visibility == spec.visibility:
					overwrites = None
			existing = await _create(guild, spec.kind, spec.name, category, overwrites)
			logger.info("Created #%s in %s", spec.name, guild.name)
		elif (
			spec.category is not None
			and ch.SPECS[spec.category].visibility == ch.SERVER_DEFAULT
			and isinstance(existing, discord.TextChannel)
			and existing.permissions_synced
		):
			# Older setups had this channel copy its category's permissions; give it its
			# own so the category's other channels are left to the server.
			for target, overwrite in _overwrites(
				guild, spec.visibility, control
			).items():
				await existing.set_permissions(
					target,
					overwrite=overwrite,
					reason="ADAMA: #starting-games keeps its own permissions",
				)
		galaxy.discord.channels[spec.key] = existing.id
	return control


# /startinitialization safemode

ARCHIVE_IF_ACTIVE_WITHIN = timedelta(hours=48)
GAME_OVER = (
	"**The game is over!** Thank you for playing. Every channel is now open to "
	"everyone: gather in Fleet Announcements for the debrief."
)
PDA_GREETING = "this is your PDA: your private notebook. Control can message you here."


# Channels archived by each server's latest setup, until Discord's own list catches up.
_just_archived: dict[int, set[int]] = {}
# Renames still being made, kept here so they aren't garbage collected.
_archive_renames: set[asyncio.Task] = set()


def is_archived(channel: GuildChannel) -> bool:
	"""Whether the channel is in the archive, so must never be reused or deleted."""
	category = getattr(channel, "category", None)
	if category is not None and category.name == ch.ARCHIVE_CATEGORY:
		return True
	return any(channel.id in ids for ids in _just_archived.values())


def check_archive_room(guild: discord.Guild, ships: list[Ship]) -> None:
	"""Refuses a safemode setup that could hit Discord's channel limit part-way: at worst
	it keeps every channel there is."""
	now = len(guild.channels)
	needed = (
		sum(len(ch.ship_channel_names(ship.name)) for ship in ships)
		+ sum(spec.cleared_on_init for spec in ch.CHANNELS)
		+ now // ch.CATEGORY_CHANNEL_LIMIT
		+ 1
	)
	if now + needed > ch.SERVER_CHANNEL_LIMIT:
		raise UserError(
			f"This server has {now} channels, and with safemode a new game could need "
			f"{needed} more: Discord allows {ch.SERVER_CHANNEL_LIMIT}. Nothing was "
			f"changed. Delete at least {now + needed - ch.SERVER_CHANNEL_LIMIT} channels "
			f"(old ones in {ch.ARCHIVE_CATEGORY}, for example), or run this without "
			"safemode."
		)


class Archive:
	"""Keeps channels used in the last 48 hours, which a new game would delete, in a
	category only the server's admins can see."""

	def __init__(self, guild: discord.Guild):
		self.guild = guild
		self.archived: list[str] = []
		self._since = discord.utils.utcnow() - ARCHIVE_IF_ACTIVE_WITHIN
		# Free places per category, as Discord's own list lags behind our moves.
		self._room = {
			c: ch.CATEGORY_CHANNEL_LIMIT - len(c.channels)
			for c in guild.categories
			if c.name == ch.ARCHIVE_CATEGORY
		}

	def _is_recent(self, message_id: int | None) -> bool:
		return (
			message_id is not None
			and discord.utils.snowflake_time(message_id) >= self._since
		)

	async def is_active(self, channel: GuildChannel) -> bool:
		"""Whether anything was posted in time, in the channel or its threads. The bot's
		messages count, except those it puts in every channel or PDA by itself."""
		if any(
			self._is_recent(t.last_message_id or t.id)
			for t in getattr(channel, "threads", ())
		):
			return True
		try:
			if not self._is_recent(getattr(channel, "last_message_id", None)):
				return await self._has_recent_closed_thread(channel)
			if not isinstance(
				channel,
				(discord.TextChannel, discord.VoiceChannel, discord.StageChannel),
			):
				return True
			async for message in channel.history(
				limit=None, after=self._since, oldest_first=False
			):
				automatic = message.author == self.guild.me and (
					message.content == GAME_OVER
					or message.content.endswith(PDA_GREETING)
				)
				if not automatic:
					return True
			return await self._has_recent_closed_thread(channel)
		except discord.HTTPException:
			logger.warning("Couldn't read #%s: archiving it to be safe", channel.name)
			return True

	async def _has_recent_closed_thread(self, channel: GuildChannel) -> bool:
		"""Discord closes quiet threads (after an hour at the least), and only lists
		those on request, the latest closed first."""
		if isinstance(channel, discord.TextChannel):
			closed = [
				channel.archived_threads(private=private, limit=None)
				for private in (False, True)
			]
		elif isinstance(channel, discord.ForumChannel):
			closed = [channel.archived_threads(limit=None)]
		else:
			return False
		for threads in closed:
			async for thread in threads:
				if thread.archive_timestamp < self._since:
					break  # closed before then, so last used before then
				if self._is_recent(thread.last_message_id or thread.id):
					return True
		return False

	async def category(self) -> discord.CategoryChannel:
		"""An archive category with room for one more channel."""
		category = next((c for c, room in self._room.items() if room > 0), None)
		if category is None:
			category = await self.guild.create_category(
				ch.ARCHIVE_CATEGORY, overwrites=self.admins_only()
			)
			self._room[category] = ch.CATEGORY_CHANNEL_LIMIT
		self._room[category] -= 1
		return category

	def admins_only(self) -> dict[Any, discord.PermissionOverwrite]:
		# Administrators see every channel, whatever its permissions.
		return {
			self.guild.default_role: discord.PermissionOverwrite(view_channel=False)
		}

	async def keep(self, channel: GuildChannel) -> bool:
		"""Archives the channel if it's active. Returns whether it did."""
		if isinstance(channel, discord.CategoryChannel):
			return False
		if not await self.is_active(channel):
			return False
		date = f"-{discord.utils.utcnow():%Y-%m-%d}"
		name = channel.name[: ch.MAX_CHANNEL_NAME - len(date)] + date
		await channel.edit(
			category=await self.category(),
			overwrites=self.admins_only(),
			reason="ADAMA: archived by /startinitialization safemode",
		)
		# It's archived now: nothing below may fail, or the caller wouldn't know.
		_just_archived.setdefault(self.guild.id, set()).add(channel.id)
		self.archived.append(name)
		# Discord allows two renames per channel every ten minutes, so this may have to
		# wait: setup doesn't.
		rename = asyncio.create_task(self._rename(channel, name))
		_archive_renames.add(rename)
		rename.add_done_callback(_archive_renames.discard)
		if isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
			for member in list(channel.members):  # deleting it would have dropped them
				try:
					await member.move_to(None, reason="ADAMA: channel archived")
				except discord.HTTPException:
					logger.info("%s had already left voice", member)
		return True

	async def _rename(self, channel: GuildChannel, name: str) -> None:
		try:
			await channel.edit(name=name, reason="ADAMA: date archived")
		except discord.HTTPException:
			logger.warning("Couldn't rename the archived #%s", channel.name)


async def _remove(channel: GuildChannel, archive: Archive | None, reason: str) -> None:
	"""Deletes a channel, or archives it if `archive` is given and it's active. Leaves
	one that's already in the archive (e.g. by a setup that failed part-way)."""
	if is_archived(channel):
		return
	if archive is None or not await archive.keep(channel):
		await channel.delete(reason=reason)


async def clear_channel(
	guild: discord.Guild, galaxy: Galaxy, key: str, archive: Archive | None = None
) -> None:
	"""Empties a channel by replacing it with a copy (much faster than deleting messages)."""
	channel = get_channel(guild, galaxy, key)
	if not isinstance(
		channel,
		(
			discord.TextChannel,
			discord.ForumChannel,
			discord.VoiceChannel,
			discord.StageChannel,
		),
	):
		return
	copy = await channel.clone(
		category=channel.category, reason="ADAMA: clearing for a new game"
	)
	await copy.edit(position=channel.position)
	await _remove(channel, archive, "ADAMA: clearing for a new game")
	galaxy.discord.channels[key] = copy.id


async def _move(channel: GuildChannel | None, category: GuildChannel | None) -> None:
	if not isinstance(
		channel, (discord.TextChannel, discord.VoiceChannel, discord.StageChannel)
	):
		return
	if not isinstance(category, discord.CategoryChannel):
		return
	if channel.category_id != category.id:
		await channel.edit(category=category, sync_permissions=False)


async def place_council_and_brig(guild: discord.Guild, galaxy: Galaxy) -> None:
	"""Puts the council chambers channels and the brig channels in their ships' categories, or back in
	the Fleet category when no ship holds them."""
	home = get_channel(guild, galaxy, ch.CAT_FLEET)

	def category_of(ship_id: str | None) -> GuildChannel | None:
		if ship_id is None:
			return home
		category_id = galaxy.discord.ship_channels.get(ship_id, {}).get(
			ch.SHIP_CATEGORY
		)
		category = guild.get_channel(category_id) if category_id else None
		return category or home

	council = category_of(galaxy.council_chambers_ship)
	brig = category_of(galaxy.brig_ship)
	await _move(get_channel(guild, galaxy, ch.COUNCIL_CHAMBERS), council)
	await _move(get_channel(guild, galaxy, ch.VC_COUNCIL_CHAMBERS), council)
	await _move(get_channel(guild, galaxy, ch.BRIG), brig)
	await _move(get_channel(guild, galaxy, ch.VC_BRIG), brig)


def _pregame_crew_overwrite(*, post: bool) -> discord.PermissionOverwrite:
	"""What a ship's crew role may do in its pregame channel: plan together before the
	game (`post`), then only read what was said."""
	return discord.PermissionOverwrite(
		view_channel=True,
		read_message_history=True,
		send_messages=post,
		send_messages_in_threads=post,
		create_public_threads=post,
		create_private_threads=post,
	)


async def close_ship_pregame(guild: discord.Guild, galaxy: Galaxy) -> list[str]:
	"""/startgame: takes every ship's crew role off its pregame channel, so joining a
	crew later never shows it. Players are given their own pregame channels, read-only,
	from `player.pregame_ships` (see access.py). Returns the names of the channels
	Discord wouldn't change."""
	failed: list[str] = []

	async def close(created: dict[str, int]) -> None:
		# Ships made after /startgame, or before these channels existed, have none.
		channel = guild.get_channel(created.get(ch.SHIP_PREGAME, 0))
		role = guild.get_role(created.get(ch.SHIP_ROLE, 0))
		if channel is None or role is None:
			return
		try:
			await _retry_server_errors(
				lambda: channel.set_permissions(role, overwrite=None)
			)
		except discord.HTTPException:
			logger.warning(
				"Could not take the crew role off #%s: its crew can still post there",
				channel.name,
			)
			failed.append(channel.name)

	await asyncio.gather(*(close(c) for c in galaxy.discord.ship_channels.values()))
	return failed


def _most_recent(channels: list[discord.TextChannel]) -> discord.TextChannel | None:
	"""The channel posted in last, i.e. the one people are really using."""
	return max(channels, key=lambda c: c.last_message_id or 0, default=None)


def stray_ship_pregames(
	guild: discord.Guild, galaxy: Galaxy, ship_name: str | None = None
) -> list[discord.TextChannel]:
	"""Pregame channels for `ship_name` (or any ship) that no ship in the game is using:
	made by hand, or left from an earlier setup."""
	used = {c.get(ch.SHIP_PREGAME) for c in galaxy.discord.ship_channels.values()}
	return [
		c
		for c in guild.text_channels
		if c.id not in used
		and ch.is_ship_pregame(c.name, ship_name)
		and not is_archived(c)
	]


async def strip_crew_roles(guild: discord.Guild, ships: list[Ship]) -> None:
	"""Takes these ships' crew roles from everyone: a role with the right name may be left
	from a game the bot has no record of."""
	names = {ch.crew_role_name(ship.name) for ship in ships}
	await asyncio.gather(
		*(
			member.remove_roles(role, reason="ADAMA: new game")
			for role in guild.roles
			if role.name in names
			for member in role.members
		)
	)


async def adopt_chat(
	guild: discord.Guild, galaxy: Galaxy, control: discord.Role, key: str
) -> list[discord.TextChannel]:
	"""Makes the server's own version of a permanent text channel the bot's: in its usual
	category with its usual permissions, and its messages kept. The one the bot was using
	is deleted if nobody ever posted in it. Returns any others."""
	spec = ch.SPECS[key]
	assert spec.category is not None
	current = get_channel(guild, galaxy, key)
	found = [
		c
		for c in guild.text_channels
		if (c == current or ch.is_named_like(c.name, key)) and not is_archived(c)
	]
	chosen = _most_recent(found)
	category = get_channel(guild, galaxy, spec.category)
	if chosen is None or not isinstance(category, discord.CategoryChannel):
		return []
	# The standard name is how the bot finds it again, and ignores commands in
	# #pregame-chat.
	await chosen.edit(
		name=spec.name,
		category=category,
		overwrites=_overwrites(guild, spec.visibility, control),
		reason=f"ADAMA: using the existing {spec.name}",
	)
	galaxy.discord.channels[key] = chosen.id
	others = [c for c in found if c != chosen]
	for spare in others:
		if spare == current and spare.last_message_id is None:
			await spare.delete(reason=f"ADAMA: replaced by the existing {spec.name}")
			others.remove(spare)
			break
	return others


async def _reclaim_crew_role(
	guild: discord.Guild, galaxy: Galaxy, role_name: str
) -> discord.Role | None:
	"""The role that had this name until /ship rename changed it, with the name put back,
	so its members are this ship's crew. None if a ship in this game is using it."""
	role = guild.get_role(galaxy.discord.renamed_crew_roles.get(role_name, 0))
	in_use = {c.get(ch.SHIP_ROLE) for c in galaxy.discord.ship_channels.values()}
	if role is None or role.id in in_use:
		return None
	try:
		await role.edit(name=role_name, reason="ADAMA: its ship is back")
	except discord.HTTPException:
		logger.warning("Couldn't rename role %s to %s", role.name, role_name)
		return None
	del galaxy.discord.renamed_crew_roles[role_name]
	return role


async def create_ship_channels(
	guild: discord.Guild,
	galaxy: Galaxy,
	ship: Ship,
	control: discord.Role,
	role_id: int | None = None,
	*,
	adopt_pregame: bool = True,
) -> discord.TextChannel | None:
	"""Creates the ship's category, channels, VCs and crew role, as /ship conjure does.
	`role_id` is a crew role to reuse (as /ship restore does) if it still exists.

	Before the game, an existing pregame channel for the ship is moved in and used
	instead of making one (unless not `adopt_pregame`). Returns it, if there was one."""
	role_name = ch.crew_role_name(ship.name)
	role = guild.get_role(role_id) if role_id is not None else None
	if role is None:
		role = discord.utils.get(guild.roles, name=role_name)
	if role is None:
		role = await _reclaim_crew_role(guild, galaxy, role_name)
	if role is None:
		role = await guild.create_role(
			name=role_name, reason=f"ADAMA: crew of {ship.name}"
		)

	hidden = _overwrites(guild, ch.HIDDEN, control)
	special = {
		ch.SHIP_CATEGORY: hidden,
		ch.SHIP_PREGAME: {
			**hidden,
			role: _pregame_crew_overwrite(post=True),
			# Explicit, so a controller who is also crew can still post.
			control: OPEN_TEXT,
		},
	}
	created: dict[str, int] = {}
	category: discord.CategoryChannel | None = None
	# Kept by /ship delete, so /ship restore puts it back rather than making another.
	kept = guild.get_channel(
		galaxy.discord.ship_channels.get(ship.id, {}).get(ch.SHIP_PREGAME, 0)
	)
	adopted = (
		None
		if galaxy.started or not adopt_pregame
		else _most_recent(stray_ship_pregames(guild, galaxy, ship.name))
	)
	for kind, (channel_type, name) in ch.ship_channel_names(ship.name).items():
		if kind == ch.SHIP_PREGAME and isinstance(kept, discord.TextChannel):
			await kept.edit(
				category=category, reason=f"ADAMA: {ship.name}'s channels restored"
			)
			created[kind] = kept.id
			continue
		if kind == ch.SHIP_PREGAME and galaxy.started:
			continue  # only for planning before the game
		if kind == ch.SHIP_PREGAME and adopted is not None:
			await adopted.edit(
				category=category,
				overwrites=special[kind],
				reason=f"ADAMA: pregame channel of {ship.name}",
			)
			created[kind] = adopted.id
			continue
		# Channels with nothing special take their category's permissions.
		channel = await _create(guild, channel_type, name, category, special.get(kind))
		if isinstance(channel, discord.CategoryChannel):
			category = channel
		created[kind] = channel.id
	created[ch.SHIP_ROLE] = role.id
	galaxy.discord.ship_channels[ship.id] = created
	return adopted


async def rename_crew_role(
	guild: discord.Guild, galaxy: Galaxy, ship: Ship, name: str
) -> None:
	"""Renames the ship's crew role to go with its new name. The bot looks crews up by
	role name, so no other role may have it."""
	role = guild.get_role(
		galaxy.discord.ship_channels.get(ship.id, {}).get(ch.SHIP_ROLE, 0)
	)
	role_name = ch.crew_role_name(name)
	if any(r.name == role_name and r != role for r in guild.roles):
		raise UserError(
			f'There is already another role called "{role_name}": rename or delete it first.'
		)
	if role is None or role.name == role_name:
		return
	try:
		await role.edit(name=role_name, reason="ADAMA: /ship rename")
	except discord.HTTPException as error:
		raise UserError(
			f"Discord wouldn't rename the {role.name} role, so nothing was changed."
		) from error
	renamed = galaxy.discord.renamed_crew_roles
	if renamed.get(role_name) == role.id:
		del renamed[role_name]  # it has its first name again
	elif role.id not in renamed.values():
		renamed[ch.crew_role_name(ship.name)] = role.id


def _same_name(a: str, b: str, kind: str) -> bool:
	"""Whether Discord would give both names to the same channel: it drops most
	punctuation from text channel names."""
	if kind != ch.TEXT:
		return a == b

	def key(name: str) -> str:
		name = re.sub(r"[^\w-]", "", _normalise(name, kind))
		return re.sub(r"-+", "-", name).strip("-")

	return key(a) == key(b)


@dataclass
class _Rename:
	"""The renames under way for one channel, done one at a time."""

	lock: asyncio.Lock = field(default_factory=asyncio.Lock)
	waiting: int = 0
	# The name just given: the bot's copy of the channel may not show it yet.
	name: str | None = None


_renames: dict[int, _Rename] = {}


async def rename_ship_channels(
	guild: discord.Guild, galaxy: Galaxy, ship: Ship
) -> list[str]:
	"""Gives the ship's category, channels and VCs names that go with its own. Discord
	allows two renames per channel every ten minutes and discord.py waits for the next,
	so don't hold the game's lock. If the ship is renamed again meanwhile, the last name
	wins. Returns the channels Discord wouldn't rename."""
	created = galaxy.discord.ship_channels.get(ship.id, {})
	failed: list[str] = []

	async def rename(channel_id: int, kind: str) -> None:
		state = _renames.setdefault(channel_id, _Rename())
		state.waiting += 1
		try:
			async with state.lock:
				channel = guild.get_channel(channel_id)
				if channel is None:
					return
				# The ship's name now, not when this started waiting.
				channel_type, name = ch.ship_channel_names(ship.name)[kind]
				if _same_name(state.name or channel.name, name, channel_type):
					return
				try:
					await channel.edit(name=name, reason="ADAMA: /ship rename")
					state.name = name
				except discord.NotFound:
					pass  # deleted meanwhile
				except discord.HTTPException:
					logger.warning("Couldn't rename #%s to %s", channel.name, name)
					failed.append(channel.name)
		finally:
			state.waiting -= 1
			if not state.waiting:
				_renames.pop(channel_id, None)

	await asyncio.gather(
		*(
			rename(created[kind], kind)
			for kind in ch.ship_channel_names(ship.name)
			if kind in created
		)
	)
	return failed


async def delete_ship_channels(
	guild: discord.Guild,
	galaxy: Galaxy,
	ship_id: str,
	*,
	delete_role: bool,
	keep_pregame: bool = False,
	archive: Archive | None = None,
) -> None:
	"""Deletes a ship's channels and category. Move the council chambers and brig out first
	(see place_council_and_brig) or they are deleted with it."""
	created = galaxy.discord.ship_channels.get(ship_id, {})
	for kind, channel_id in list(created.items()):
		if kind in (ch.SHIP_CATEGORY, ch.SHIP_ROLE):
			continue
		channel = guild.get_channel(channel_id)
		if kind == ch.SHIP_PREGAME and channel is not None and is_archived(channel):
			# Kept by /ship delete: nothing deletes archived channels, so it stays
			# there for the server's admins only, like everything else archived.
			await channel.edit(
				overwrites=Archive(guild).admins_only(),
				reason="ADAMA: archived pregame channel of a deleted ship",
			)
			del created[kind]
			continue
		if kind == ch.SHIP_PREGAME and keep_pregame:
			continue
		if channel is not None:
			await _remove(channel, archive, "ADAMA: removing ship")
		# Forget each as it goes, in case a later one fails.
		del created[kind]
	category = guild.get_channel(created.get(ch.SHIP_CATEGORY, 0))
	if category is not None:
		await category.delete(reason="ADAMA: removing ship")
	if delete_role:
		role = guild.get_role(created.get(ch.SHIP_ROLE, 0))
		if role is not None:
			await role.delete(reason="ADAMA: removing ship")
	galaxy.discord.ship_channels.pop(ship_id, None)


async def remove_ship_channels(
	guild: discord.Guild, galaxy: Galaxy, ship_id: str
) -> None:
	"""/ship delete: deletes the ship's category, channels and VCs but keeps its crew
	role (and its record), so /ship restore can bring the channels back. Its pregame
	channel is kept too, moved to the archive category, so its players can still read
	it."""
	created = galaxy.discord.ship_channels.get(ship_id, {})
	kept = {
		kind: created[kind]
		for kind in (ch.SHIP_ROLE, ch.SHIP_PREGAME)
		if kind in created
	}
	await delete_ship_channels(
		guild, galaxy, ship_id, delete_role=False, keep_pregame=True
	)
	galaxy.discord.ship_channels[ship_id] = kept
	pregame = guild.get_channel(kept.get(ch.SHIP_PREGAME, 0))
	if isinstance(pregame, discord.TextChannel) and not is_archived(pregame):
		# Its own permissions stay, so its players can still read it there.
		await pregame.edit(
			category=await Archive(guild).category(),
			reason="ADAMA: /ship delete keeps the pregame channel",
		)


async def strip_member_overwrites(channel: GuildChannel) -> None:
	"""Removes every per-user permission, keeping the per-role ones."""
	kept = {
		target: o
		for target, o in channel.overwrites.items()
		if isinstance(target, discord.Role)
	}
	if len(kept) != len(channel.overwrites):
		await channel.edit(overwrites=kept)


PDA_CATEGORY_PATTERN = re.compile(rf"{ch.PDA_CATEGORY}( \d+)?")


def is_ship_category(name: str, text_channel_names: set[str]) -> bool:
	"""Whether a category looks like one ADAMA made for a ship: it holds that ship's
	hangar and bridge text channels."""
	return {
		_normalise(f"{name}-hangar", ch.TEXT),
		_normalise(f"{name}-bridge", ch.TEXT),
	} <= text_channel_names


def is_pda_category(name: str) -> bool:
	return PDA_CATEGORY_PATTERN.fullmatch(name) is not None


def _made_with(channel_id: int, category_id: int) -> bool:
	"""Whether the bot made this pregame channel along with its ship's category, rather
	than moving an existing one in. Discord's IDs go up with time, so an older channel
	has a lower ID than the category."""
	return channel_id > category_id


async def _delete_category(
	category: discord.CategoryChannel,
	*,
	keep_pregame: bool,
	archive: Archive | None = None,
) -> None:
	"""Deletes a category and its channels, except a ship's pregame channel if
	`keep_pregame` or the bot didn't make it."""
	for channel in category.channels:
		if (
			isinstance(channel, discord.TextChannel)
			and ch.is_ship_pregame(channel.name)
			and (keep_pregame or not _made_with(channel.id, category.id))
		):
			continue
		await _remove(channel, archive, "ADAMA: new game")
	await category.delete(reason="ADAMA: new game")


async def delete_untracked_leftovers(
	guild: discord.Guild,
	galaxy: Galaxy,
	*,
	keep_roles: bool = False,
	archive: Archive | None = None,
) -> list[str]:
	"""Deletes ship and PDA categories from an earlier game the bot no longer has a record
	of (e.g. after a restart with an in-memory database), and takes their crew roles from
	everyone unless `keep_roles`. Returns their names."""
	known = set(galaxy.discord.channels.values()) | set(galaxy.discord.pda_categories)
	known.update(
		c.get(ch.SHIP_CATEGORY, 0) for c in galaxy.discord.ship_channels.values()
	)
	removed: list[str] = []
	for category in guild.categories:
		if category.id in known:
			continue
		texts = {
			c.name for c in category.channels if isinstance(c, discord.TextChannel)
		}
		if is_ship_category(category.name, texts):
			role = discord.utils.get(guild.roles, name=ch.crew_role_name(category.name))
			if role is not None and not keep_roles:
				for member in role.members:
					await member.remove_roles(role, reason="ADAMA: new game")
		elif not is_pda_category(category.name):
			continue
		removed.append(category.name)
		await _delete_category(category, keep_pregame=keep_roles, archive=archive)
	return removed


async def reset_server(
	guild: discord.Guild,
	galaxy: Galaxy,
	roles: RolesConfig,
	*,
	keep_roles: bool = False,
	archive: Archive | None = None,
) -> None:
	"""Removes the previous game's ship channels, PDAs, combat channels, lobby message,
	individual permissions, crew roles and office roles (unless `keep_roles`), and empties
	the channels /startinitialization clears (except, with `keep_roles`, those in
	REUSED_CHATS). Ships' pregame channels are kept with `keep_roles`, or if the bot
	didn't make them. With `archive`, recently used channels are moved there instead."""
	_just_archived.pop(guild.id, None)
	council, brig = galaxy.council_chambers_ship, galaxy.brig_ship
	galaxy.council_chambers_ship = galaxy.brig_ship = None
	await place_council_and_brig(guild, galaxy)
	galaxy.council_chambers_ship, galaxy.brig_ship = council, brig

	for ship_id, created in list(galaxy.discord.ship_channels.items()):
		# Crew roles are kept, but nobody keeps last game's crew.
		role = guild.get_role(created.get(ch.SHIP_ROLE, 0))
		if role is not None and not keep_roles:
			for member in role.members:
				await member.remove_roles(role, reason="ADAMA: new game")
		made = _made_with(
			created.get(ch.SHIP_PREGAME, 0), created.get(ch.SHIP_CATEGORY, 0)
		)
		await delete_ship_channels(
			guild,
			galaxy,
			ship_id,
			delete_role=False,
			keep_pregame=keep_roles or not made,
			archive=archive,
		)
	# Offices are read from their roles at /startgame, so last game's must go too.
	for name in [] if keep_roles else office_role_names(roles):
		office = discord.utils.get(guild.roles, name=name)
		if office is not None:
			await asyncio.gather(
				*(
					m.remove_roles(office, reason="ADAMA: new game")
					for m in office.members
				)
			)
	leftovers = await delete_untracked_leftovers(
		guild, galaxy, keep_roles=keep_roles, archive=archive
	)
	if leftovers:
		logger.info(
			"Deleted untracked leftovers in %s: %s", guild.name, ", ".join(leftovers)
		)

	# Each is forgotten as it goes, in case a later one fails.
	for user_id, pda_id in list(galaxy.discord.pdas.items()):
		pda = guild.get_channel(pda_id)
		if pda is not None:
			await _remove(pda, archive, "ADAMA: new game")
		del galaxy.discord.pdas[user_id]
	for category_id in galaxy.discord.pda_categories:
		category = guild.get_channel(category_id)
		if category is not None:
			await category.delete(reason="ADAMA: new game")
	galaxy.discord.pda_categories.clear()

	for coords in galaxy.coordinates.values():
		for kind in ("combat_text_channel_id", "combat_voice_channel_id"):
			combat = guild.get_channel(getattr(coords, kind) or 0)
			if combat is not None:
				await _remove(combat, archive, "ADAMA: new game")
			setattr(coords, kind, None)

	await delete_start_message(guild, galaxy)
	for spec in ch.CHANNELS:
		if spec.cleared_on_init and not (keep_roles and spec.key in ch.REUSED_CHATS):
			await clear_channel(guild, galaxy, spec.key, archive)
		permanent = get_channel(guild, galaxy, spec.key)
		if permanent is not None:
			await strip_member_overwrites(permanent)
			await _close_to_everyone(guild, permanent, spec.visibility)
	galaxy.discord.fleet_status_message_ids.clear()
	_fleet_status_shown.pop(guild.id, None)


async def _close_to_everyone(
	guild: discord.Guild, channel: GuildChannel, visibility: str
) -> None:
	"""Gives @everyone what they should have in this channel, e.g. undoing /endgame
	opening it to them."""
	wanted = _everyone_overwrite(visibility)
	if wanted is not None and channel.overwrites_for(guild.default_role) != wanted:
		await channel.set_permissions(guild.default_role, overwrite=wanted)


# Combat channels, one text and one voice channel per locked-down set of coordinates.


async def create_combat_channels(
	guild: discord.Guild, galaxy: Galaxy, coordinates: str, control: discord.Role
) -> tuple[GuildChannel, GuildChannel]:
	category = get_channel(guild, galaxy, ch.CAT_FLEET)
	parent = category if isinstance(category, discord.CategoryChannel) else None
	overwrites = _overwrites(guild, ch.HIDDEN, control)
	return await asyncio.gather(
		_create(guild, ch.TEXT, f"combat-{coordinates}", parent, overwrites),
		_create(guild, ch.VOICE, f"Combat {coordinates}", parent, overwrites),
	)


async def delete_channels(guild: discord.Guild, channel_ids: list[int]) -> None:
	channels = [guild.get_channel(id) for id in channel_ids]
	await asyncio.gather(
		*(c.delete(reason="ADAMA: lockdown over") for c in channels if c is not None)
	)


# /endgame


OPEN_TEXT = discord.PermissionOverwrite(
	view_channel=True, send_messages=True, read_message_history=True
)
OPEN_VOICE = discord.PermissionOverwrite(view_channel=True, connect=True, speak=True)
READ_ONLY_TEXT = discord.PermissionOverwrite(
	view_channel=True, send_messages=False, read_message_history=True
)


def game_channels(guild: discord.Guild, galaxy: Galaxy) -> list[GuildChannel]:
	"""Every ship, fleet, council, brig and combat channel."""
	channels = [guild.get_channel(id) for id in managed_channels(galaxy)]
	return [c for c in channels if c is not None]


async def _retry_server_errors(make, attempts: int = 3) -> None:
	"""Runs `make()` (a coroutine factory), retrying Discord's transient 5xx errors."""
	for attempt in range(attempts):
		try:
			await make()
			return
		except discord.DiscordServerError:
			if attempt == attempts - 1:
				raise
			await asyncio.sleep(2**attempt)


async def open_to_everyone(guild: discord.Guild, galaxy: Galaxy) -> list[str]:
	"""/endgame: everyone can read and post in every game channel and read
	#fleet-status. Undone by the next /startinitialization. Returns the names of the
	channels Discord wouldn't change (the rest are still opened)."""
	everyone = guild.default_role
	targets: list[tuple[GuildChannel, discord.PermissionOverwrite]] = [
		(
			channel,
			OPEN_VOICE
			if isinstance(channel, (discord.VoiceChannel, discord.StageChannel))
			else OPEN_TEXT,
		)
		for channel in game_channels(guild, galaxy)
	]
	fleet_status = get_channel(guild, galaxy, ch.FLEET_STATUS)
	if fleet_status is not None:
		targets.append((fleet_status, READ_ONLY_TEXT))
	crew_roles = {c.get(ch.SHIP_ROLE) for c in galaxy.discord.ship_channels.values()}
	failed: list[str] = []

	async def open_one(
		channel: GuildChannel, overwrite: discord.PermissionOverwrite
	) -> None:
		# Players' own overwrites (e.g. no speaking, no history) would beat @everyone's,
		# so they go too, and so do crew roles' (read-only in their pregame channel);
		# other role overwrites (control, press...) are kept.
		wanted: dict[
			discord.Role | discord.Member | discord.Object, discord.PermissionOverwrite
		] = {
			target: o
			for target, o in channel.overwrites.items()
			if isinstance(target, discord.Role) and target.id not in crew_roles
		}
		wanted[everyone] = overwrite
		if channel.overwrites == wanted:
			return
		try:
			await _retry_server_errors(lambda: channel.edit(overwrites=wanted))
		except discord.HTTPException:
			logger.warning("Could not open #%s to everyone", channel.name)
			failed.append(channel.name)

	await asyncio.gather(*(open_one(c, o) for c, o in targets))
	return failed


async def announce_everywhere(guild: discord.Guild, galaxy: Galaxy, text: str) -> None:
	"""Posts in every game text channel and every PDA."""
	targets = [
		c for c in game_channels(guild, galaxy) if isinstance(c, discord.TextChannel)
	]
	for channel_id in galaxy.discord.pdas.values():
		pda = guild.get_channel(channel_id)
		if isinstance(pda, discord.TextChannel):
			targets.append(pda)

	async def send(channel: discord.TextChannel) -> None:
		try:
			await channel.send(text, allowed_mentions=NO_MENTIONS)
		except discord.HTTPException:
			logger.warning("Could not post the game-over message in #%s", channel.name)

	await asyncio.gather(*(send(channel) for channel in targets))


async def reset_control(
	control: discord.Role, *, keep: discord.Member, keep_others: bool = False
) -> None:
	"""Makes `keep` a controller, and the only one unless `keep_others`, so nobody else
	can claim control with /gm before they approve it."""
	for member in [] if keep_others else control.members:
		if member.id != keep.id:
			await member.remove_roles(control, reason="ADAMA: new game")
	if control not in keep.roles:
		await keep.add_roles(control, reason="ADAMA: ran /startinitialization")


async def delete_start_message(guild: discord.Guild, galaxy: Galaxy) -> None:
	message_id = galaxy.discord.start_message_id
	galaxy.discord.start_message_id = None
	channel = get_channel(guild, galaxy, ch.STARTING_GAMES)
	if message_id is None or not isinstance(channel, discord.TextChannel):
		return
	try:
		await channel.get_partial_message(message_id).delete()
	except discord.NotFound:
		pass


async def send_long(
	channel: discord.abc.Messageable, text: str, **kwargs
) -> discord.Message:
	"""Sends text split into Discord-sized messages, without pinging anyone unless
	`allowed_mentions` says otherwise. Returns the first."""
	kwargs.setdefault("allowed_mentions", NO_MENTIONS)
	messages = [await channel.send(chunk, **kwargs) for chunk in split_message(text)]
	return messages[0]


# #fleet-status is refreshed this long after the last change, so a burst of commands
# makes one edit instead of one each.
FLEET_STATUS_DELAY = 2.0
_fleet_status_pending: dict[int, asyncio.Task] = {}
# What each server's #fleet-status currently shows, so unchanged messages aren't edited.
_fleet_status_shown: dict[int, list[str]] = {}


async def update_fleet_status(guild: discord.Guild, galaxy: Galaxy) -> None:
	"""Schedules a #fleet-status refresh (returns at once)."""
	pending = _fleet_status_pending.get(guild.id)
	if pending is not None and not pending.done():
		pending.cancel()
	_fleet_status_pending[guild.id] = asyncio.create_task(
		_refresh_fleet_status_later(guild, galaxy)
	)


def cancel_fleet_status_refresh(guild: discord.Guild) -> None:
	"""Drops a scheduled refresh, so it can't run while the fleet record is posted."""
	pending = _fleet_status_pending.pop(guild.id, None)
	if pending is not None and not pending.done():
		pending.cancel()


async def _refresh_fleet_status_later(guild: discord.Guild, galaxy: Galaxy) -> None:
	await asyncio.sleep(FLEET_STATUS_DELAY)
	try:
		await refresh_fleet_status(guild, galaxy)
	except discord.HTTPException:
		logger.exception("Couldn't refresh #fleet-status in %s", guild.name)


async def refresh_fleet_status(guild: discord.Guild, galaxy: Galaxy) -> None:
	channel = get_channel(guild, galaxy, ch.FLEET_STATUS)
	if not isinstance(channel, discord.TextChannel):
		return
	chunks = split_message(fleet_status(galaxy))
	old = galaxy.discord.fleet_status_message_ids
	shown = _fleet_status_shown.get(guild.id, [])
	if len(old) == len(chunks):
		try:
			for n, (message_id, chunk) in enumerate(zip(old, chunks)):
				if n < len(shown) and shown[n] == chunk:
					continue
				await channel.get_partial_message(message_id).edit(content=chunk)
			_fleet_status_shown[guild.id] = chunks
			return
		except discord.NotFound:
			pass
	# Start again. The old messages are deleted by ID, as the fleet record can push
	# them out of reach of the purge, which catches any whose IDs were never saved
	# (the refresh runs after the command that triggered it has saved).
	for message_id in old:
		try:
			await channel.get_partial_message(message_id).delete()
		except discord.NotFound:
			pass
	record = galaxy.discord.fleet_record_message_ids
	await channel.purge(
		limit=50, check=lambda m: m.author == guild.me and m.id not in record
	)
	_fleet_status_shown[guild.id] = chunks
	galaxy.discord.fleet_status_message_ids = [
		(await channel.send(chunk, allowed_mentions=NO_MENTIONS)).id for chunk in chunks
	]


async def post_fleet_record(guild: discord.Guild, galaxy: Galaxy) -> None:
	"""/endgame: the fleet as it stood at the end of each turn, and what happened in it.
	Picks up where it left off if an earlier attempt failed part-way. Mentions are
	written out as names, so players who later leave the server stay readable."""
	if not galaxy.history:
		return
	channel = get_text(guild, galaxy, ch.FLEET_STATUS)
	state = galaxy.discord
	if not state.fleet_record_chunks:
		state.fleet_record_chunks = _fleet_record_chunks(guild, galaxy)
	for chunk in state.fleet_record_chunks[state.fleet_record_posted :]:
		message = await channel.send(chunk, allowed_mentions=NO_MENTIONS)
		state.fleet_record_message_ids.append(message.id)
		state.fleet_record_posted += 1


def _fleet_record_chunks(guild: discord.Guild, galaxy: Galaxy) -> list[str]:
	parts = [
		f"# Fleet record\nThe fleet at the end of each turn, and what happened "
		f"during it ({len(galaxy.history)} turns).",
		*galaxy.history,
	]
	return [c for text in parts for c in split_message(with_names(guild, text))]


# Pregame lobby

LOBBY_ACCESS = {
	ch.PREGAME_CHAT: discord.PermissionOverwrite(
		view_channel=True, send_messages=True, read_message_history=True
	),
	ch.ROLE_SELECT: discord.PermissionOverwrite(
		view_channel=True, send_messages=True, read_message_history=True
	),
	ch.VC_PREGAME: discord.PermissionOverwrite(view_channel=True, connect=True),
}
PDA_ACCESS = discord.PermissionOverwrite(
	view_channel=True,
	send_messages=True,
	read_message_history=True,
	attach_files=True,
	pin_messages=True,
)


async def _pda_category(
	guild: discord.Guild, galaxy: Galaxy
) -> discord.CategoryChannel:
	for category_id in galaxy.discord.pda_categories:
		category = guild.get_channel(category_id)
		if (
			isinstance(category, discord.CategoryChannel)
			and len(category.channels) < ch.CATEGORY_CHANNEL_LIMIT
		):
			return category
	number = len(galaxy.discord.pda_categories) + 1
	name = ch.PDA_CATEGORY if number == 1 else f"{ch.PDA_CATEGORY} {number}"
	category = await guild.create_category(
		name,
		overwrites={
			guild.default_role: discord.PermissionOverwrite(view_channel=False)
		},
	)
	galaxy.discord.pda_categories.append(category.id)
	return category


def stale_pda_owner(galaxy: Galaxy) -> int | None:
	"""The owner of the oldest PDA whose owner has left the lobby, if any."""
	lobby = galaxy.discord
	for owner in lobby.pdas:
		if owner not in lobby.admitted and galaxy.player_by_user(owner) is None:
			return owner
	return None


async def give_pda(
	guild: discord.Guild, galaxy: Galaxy, member: discord.Member
) -> discord.TextChannel:
	"""Gives the member their PDA, creating it if needed. Control sees PDAs only via /watch."""
	existing = guild.get_channel(galaxy.discord.pdas.get(member.id, 0))
	if isinstance(existing, discord.TextChannel):
		await existing.set_permissions(member, overwrite=PDA_ACCESS)
		await rename_pda(guild, galaxy, member)
		return existing
	if len(galaxy.discord.pdas) >= ch.MAX_PDAS:
		stale = stale_pda_owner(galaxy)
		if stale is not None:
			old = guild.get_channel(galaxy.discord.pdas.pop(stale))
			if old is not None:
				await old.delete(reason="ADAMA: making room for a new PDA")
	category = await _pda_category(guild, galaxy)
	pda = await guild.create_text_channel(
		ch.pda_name(member.display_name, member.name),
		category=category,
		overwrites={
			guild.default_role: discord.PermissionOverwrite(view_channel=False),
			member: PDA_ACCESS,
		},
	)
	galaxy.discord.pdas[member.id] = pda.id
	await pda.send(f"{member.mention}, {PDA_GREETING}")
	return pda


async def rename_pda(
	guild: discord.Guild, galaxy: Galaxy, member: discord.Member
) -> None:
	"""Keeps a PDA's name in step with its owner's nickname. Discord allows two renames
	per channel every ten minutes, so a burst of nickname changes can be slow to show:
	the name is read again just before renaming, so the latest one wins."""
	pda = guild.get_channel(galaxy.discord.pdas.get(member.id, 0))
	if not isinstance(pda, discord.TextChannel):
		return
	current = guild.get_member(member.id) or member
	name = ch.pda_name(current.display_name, current.name)
	if pda.name == name:
		return
	try:
		await pda.edit(name=name, reason="ADAMA: PDA owner's nickname changed")
	except discord.HTTPException:
		logger.warning("Couldn't rename %s's PDA to %s", member, name)


async def admit_to_lobby(
	guild: discord.Guild, galaxy: Galaxy, member: discord.Member, *, pda: bool = True
) -> None:
	"""Gives pregame access. Mid-game joiners get no PDA until /addplayer."""
	for key, overwrite in LOBBY_ACCESS.items():
		channel = get_channel(guild, galaxy, key)
		if channel is not None:
			await channel.set_permissions(member, overwrite=overwrite)
	if pda:
		await give_pda(guild, galaxy, member)
	galaxy.discord.admitted.append(member.id)


# 32-character names, at most doubled by escaping, still fit in one message.
MENTIONS_PER_LINE = 25


async def admit_role_holders(
	guild: discord.Guild, galaxy: Galaxy, role_names: list[str]
) -> list[str]:
	"""Puts everyone with one of these roles in the pregame lobby with a PDA, whatever the
	player limit, without them reacting. Returns a report line per role."""
	holders: dict[int, discord.Member] = {}
	lines: list[str] = []
	lobby = galaxy.discord
	for name in role_names:
		# By name, as /startgame reads them.
		members = {
			m.id: m
			for role in guild.roles
			if role.name == name
			for m in role.members
			if not m.bot
		}
		holders |= members
		mentions = [plain_name(m) for m in members.values()]
		# Short enough lines that a message is never split inside a name.
		rows = [
			", ".join(mentions[n : n + MENTIONS_PER_LINE])
			for n in range(0, len(mentions), MENTIONS_PER_LINE)
		]
		lines.append(f"- {name} ({len(members)}): " + ("\n".join(rows) or "nobody"))
	new = [m for m in holders.values() if m.id not in lobby.admitted]
	if not new:
		return lines

	# One edit per lobby channel, rather than one per person.
	for key, overwrite in LOBBY_ACCESS.items():
		channel = get_channel(guild, galaxy, key)
		if channel is not None:
			overwrites = dict(channel.overwrites)
			overwrites.update({m: overwrite for m in new})
			await channel.edit(overwrites=overwrites)
	for member in new:
		lobby.admitted.append(member.id)
		if member.id in lobby.queue:
			lobby.queue.remove(member.id)  # they reacted, so they can un-react too
		else:
			lobby.admitted_by_role.add(member.id)
	for member in new:
		try:
			await give_pda(guild, galaxy, member)
		except discord.HTTPException:
			logger.exception("Couldn't give %s a PDA", member)
			lines.append(f"- Discord wouldn't make a PDA for {member.mention}.")
	return lines


async def leave_lobby_for_game(
	guild: discord.Guild, galaxy: Galaxy, user_id: int
) -> None:
	"""A lobby member who became a player loses pregame access (keeping their PDA)."""
	member = guild.get_member(user_id)
	for key in LOBBY_ACCESS:
		channel = get_channel(guild, galaxy, key)
		if channel is not None and member is not None:
			if not channel.overwrites_for(member).is_empty():
				await channel.set_permissions(member, overwrite=None)
	if user_id in galaxy.discord.admitted:
		galaxy.discord.admitted.remove(user_id)


async def remove_from_lobby(
	guild: discord.Guild, galaxy: Galaxy, member: discord.Member
) -> None:
	"""Strips pregame permissions and PDA access. The PDA is kept in case they come back."""
	for key in LOBBY_ACCESS:
		channel = get_channel(guild, galaxy, key)
		if channel is not None:
			await channel.set_permissions(member, overwrite=None)
	pda = guild.get_channel(galaxy.discord.pdas.get(member.id, 0))
	if pda is not None:
		await pda.set_permissions(member, overwrite=None)
	if member.id in galaxy.discord.admitted:
		galaxy.discord.admitted.remove(member.id)


def lobby_players(guild: discord.Guild, galaxy: Galaxy, roles: RolesConfig) -> int:
	"""Admitted users who count towards the player limit (GMs don't)."""
	count = 0
	for user_id in galaxy.discord.admitted:
		member = guild.get_member(user_id)
		if member is None or not is_gm(member, roles):
			count += 1
	return count


async def fill_lobby(guild: discord.Guild, galaxy: Galaxy, roles: RolesConfig) -> None:
	"""Admits users from the front of the queue while there is room under the limit."""
	while (
		galaxy.discord.queue
		and lobby_players(guild, galaxy, roles) < galaxy.player_limit
	):
		user_id = galaxy.discord.queue.pop(0)
		member = guild.get_member(user_id)
		if member is not None:
			await admit_to_lobby(guild, galaxy, member)


# Players in game: permissions, roles, voice and notices.


def _to_overwrite(
	channel: GuildChannel, access: Access | None
) -> discord.PermissionOverwrite:
	if access is None:
		return discord.PermissionOverwrite()
	if isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
		return discord.PermissionOverwrite(
			view_channel=True, connect=access.connect, speak=access.speak
		)
	if access.send:
		return discord.PermissionOverwrite(
			view_channel=True,
			send_messages=True,
			read_message_history=access.history,
		)
	# Read-only means no threads either, which the server's own permissions may allow.
	return discord.PermissionOverwrite(
		view_channel=True,
		send_messages=False,
		read_message_history=access.history,
		send_messages_in_threads=False,
		create_public_threads=False,
		create_private_threads=False,
	)


def ship_channel(
	guild: discord.Guild, galaxy: Galaxy, ship_id: str, kind: str
) -> GuildChannel | None:
	channel_id = galaxy.discord.ship_channels.get(ship_id, {}).get(kind)
	return guild.get_channel(channel_id) if channel_id is not None else None


async def sync_player(
	guild: discord.Guild, galaxy: Galaxy, player: Player, *, travelled: bool = False
) -> None:
	"""Makes the player's Discord access match the game state.

	If they are in a voice channel they may no longer use, a /travel moves them into
	their new ship's Hangar VC; any other move drops them and tells their PDA.

	Only overwrites that differ are sent, all at once (each channel has its own rate
	limit). New access is granted before old access is taken, so the player is never
	left with nothing and can be moved straight into their new voice channel.
	"""
	member = guild.get_member(player.discord_user_id)
	if member is None:
		return
	# After /endgame every game channel is open to everyone: players keep no overwrites
	# of their own (see open_to_everyone), and nobody is moved out of voice.
	ended = galaxy.state == STATE_ENDED
	desired = {} if ended else player_access(galaxy, player)
	managed = managed_channels(galaxy)
	grants: list[Coroutine[Any, Any, None]] = []
	revokes: list[Coroutine[Any, Any, None]] = []
	voice = member.voice.channel if member.voice else None
	speak_changed = False
	for channel_id in managed:
		channel = guild.get_channel(channel_id)
		if channel is None:
			continue
		want = _to_overwrite(channel, desired.get(channel_id))
		current = channel.overwrites_for(member)
		if current == want:
			continue
		if voice is not None and channel.id == voice.id and current.speak != want.speak:
			speak_changed = True
		change = channel.set_permissions(
			member, overwrite=None if want.is_empty() else want
		)
		(revokes if want.is_empty() else grants).append(change)
	pda = guild.get_channel(player.pda_channel_id or 0)
	if pda is not None and pda.overwrites_for(member) != PDA_ACCESS:
		grants.append(pda.set_permissions(member, overwrite=PDA_ACCESS))
	await asyncio.gather(*grants)
	if not ended:
		await _leave_lost_voice(guild, galaxy, player, member, desired, travelled, pda)
	await asyncio.gather(*revokes)
	still_there = voice is not None and (desired.get(voice.id) or Access()).connect
	if (
		speak_changed
		and still_there
		and not ended
		and isinstance(voice, discord.VoiceChannel)
	):
		await _rejoin_voice(guild, galaxy, player, member, voice, desired, pda)


async def _rejoin_voice(
	guild: discord.Guild,
	galaxy: Galaxy,
	player: Player,
	member: discord.Member,
	voice: discord.VoiceChannel,
	desired: dict[int, Access],
	pda: GuildChannel | None,
) -> None:
	"""Discord only re-checks Speak when someone joins a channel (moving them into the
	one they're in does nothing), so a new president, /permit or /gag wouldn't apply
	until they rejoined. Hop them through their ship's Hangar VC and back; with no
	hangar to hop through, disconnect them and ask them to rejoin."""
	ship = current_ship(galaxy, player)
	hop = ship_channel(guild, galaxy, ship.id, ch.SHIP_VC_HANGAR) if ship else None
	try:
		if (
			isinstance(hop, discord.VoiceChannel)
			and hop.id != voice.id
			and (desired.get(hop.id) or Access()).connect
		):
			await member.move_to(hop)
			await member.move_to(voice)
			return
		await member.move_to(None)
	except discord.HTTPException:
		logger.warning("Couldn't refresh %s's voice permissions", member)
		return
	if isinstance(pda, discord.TextChannel):
		await pda.send(
			f"Your permission to speak in {voice.name} changed: rejoin it to apply."
		)


async def _leave_lost_voice(
	guild: discord.Guild,
	galaxy: Galaxy,
	player: Player,
	member: discord.Member,
	desired: dict[int, Access],
	travelled: bool,
	pda: GuildChannel | None,
) -> None:
	voice = member.voice.channel if member.voice else None
	if voice is None or voice.id not in managed_channels(galaxy):
		return
	allowed = desired.get(voice.id)
	if allowed is not None and allowed.connect:
		return
	# Travelling moves you into your new hangar; being brigged, into the brig.
	if player.brigged:
		target = get_channel(guild, galaxy, ch.VC_BRIG)
	elif travelled:
		target = ship_channel(guild, galaxy, player.location, ch.SHIP_VC_HANGAR)
	else:
		target = None
	if isinstance(target, discord.VoiceChannel):
		await member.move_to(target)
		return
	await member.move_to(None)
	if isinstance(pda, discord.TextChannel):
		await pda.send(
			f"You were disconnected from {voice.name} because you are no longer there."
		)


async def sync_crew_roles(guild: discord.Guild, galaxy: Galaxy, player: Player) -> None:
	"""Gives the player exactly the crew roles of their crew affiliations."""
	member = guild.get_member(player.discord_user_id)
	if member is None:
		return
	for ship_id, created in galaxy.discord.ship_channels.items():
		role = guild.get_role(created.get(ch.SHIP_ROLE, 0))
		if role is None:
			continue
		crew = ship_id in player.crew_affiliations and not player.dead
		if crew and role not in member.roles:
			await member.add_roles(role, reason="ADAMA: crew")
		elif not crew and role in member.roles:
			await member.remove_roles(role, reason="ADAMA: crew")


def _role_group(
	guild: discord.Guild, galaxy: Galaxy, group: str, roles: RolesConfig | None
) -> list[discord.Role]:
	"""The roles a Notice.roles group means (see Notice)."""
	if group == CREWS:
		found = [
			guild.get_role(created.get(ch.SHIP_ROLE, 0))
			for created in galaxy.discord.ship_channels.values()
		]
		return [role for role in found if role is not None]
	if group == COUNCILLORS and roles is not None:
		councillor = discord.utils.get(guild.roles, name=roles.COUNCILLOR)
		return [councillor] if councillor else []
	return []


async def post_notices(
	guild: discord.Guild,
	galaxy: Galaxy,
	notices: list[Notice],
	roles: RolesConfig | None = None,
) -> None:
	"""Posts every notice. Different channels are posted to at the same time (each has
	its own rate limit); notices for the same channel keep their order. A notice with
	`ping` mentions the control role (found through `roles`), in a combat channel the
	first responder role (which only reaches those who can see it) or, in a PDA, its owner;
	one with `claim` is offered to control to take (see `take_call`)."""
	control = get_control_role(guild, roles) if roles else None
	responders = (
		discord.utils.get(guild.roles, name=roles.FIRST_RESPONDER) if roles else None
	)
	Queued = tuple[str, discord.AllowedMentions, bool, int | None]
	queues: dict[int, tuple[discord.TextChannel, list[Queued]]] = {}
	for notice in notices:
		channel = _notice_channel(guild, galaxy, notice)
		if isinstance(channel, discord.TextChannel):
			text, mentions = notice.text + link_line(guild, galaxy, notice), NO_MENTIONS
			owner = galaxy.players.get(notice.id) if notice.target == PDA else None
			pinged_role = responders if notice.target == COMBAT else control
			pinged = owner.discord_user_id if notice.ping and owner else None
			if notice.everyone:
				text = f"@everyone {text}"
				mentions = discord.AllowedMentions(
					everyone=True, users=False, roles=False
				)
			elif notice.roles:
				group = _role_group(guild, galaxy, notice.roles, roles)
				if group:
					text = " ".join(r.mention for r in group) + f" {text}"
					mentions = discord.AllowedMentions(
						roles=group, users=False, everyone=False
					)
			elif notice.user:
				# With `ping`, the role is pinged too.
				pinged = notice.user
				role = pinged_role if notice.ping else None
				text = f"<@{pinged}> {text}"
				if role is not None:
					text = f"{role.mention} {text}"
				mentions = discord.AllowedMentions(
					users=[discord.Object(pinged)],
					roles=[role] if role else False,
					everyone=False,
				)
			elif notice.ping and owner is not None:
				text = f"<@{owner.discord_user_id}> {text}"
				mentions = discord.AllowedMentions(
					users=[discord.Object(owner.discord_user_id)],
					roles=False,
					everyone=False,
				)
			elif notice.ping and pinged_role is not None:
				text = f"{pinged_role.mention} {text}"
				mentions = discord.AllowedMentions(
					roles=[pinged_role], users=False, everyone=False
				)
			if notice.target == CONTROL:
				# send_call does this itself.
				if not notice.claim:
					text = for_control(
						guild,
						galaxy,
						text,
						channel.members,
						pinged=pinged,
						claim=False,
					)
			else:
				text = with_names(guild, text, pinged=pinged)
			queues.setdefault(channel.id, (channel, []))[1].append(
				(text, mentions, notice.claim, pinged)
			)
		else:
			logger.warning(
				"Could not post notice to %s %s: %s",
				notice.target,
				notice.id,
				notice.text,
			)

	async def post_in_order(channel: discord.TextChannel, texts: list[Queued]) -> None:
		for text, mentions, claim, pinged in texts:
			if claim:
				await send_call(
					channel, galaxy, text, allowed_mentions=mentions, pinged=pinged
				)
			else:
				await send_long(channel, text, allowed_mentions=mentions)

	await asyncio.gather(*(post_in_order(c, texts) for c, texts in queues.values()))


# Calls for control: the bot salutes them, and the first controller to salute takes it.
CALL_EMOJI = "🫡"
TAKEN_BY = "🫡 **Taken by** "
_call_locks: dict[int, asyncio.Lock] = {}


async def send_call(
	chat: discord.TextChannel,
	galaxy: Galaxy,
	text: str,
	*,
	allowed_mentions: discord.AllowedMentions = NO_MENTIONS,
	pinged: int | None = None,
) -> None:
	"""Posts a call in #control-calls and salutes it. A long one takes several messages:
	the last is the one to salute, so it repeats any PDA link from the others."""
	guild = chat.guild
	full = for_control(guild, galaxy, text, chat.members, pinged=pinged)
	body = full.removesuffix(WATCH_HINT)
	hint = full[len(body) :]
	*before, last = split_message(body)
	links = list(
		dict.fromkeys(
			re.findall(
				rf"\[#[^\]]*\]\(https://discord\.com/channels/{guild.id}/\d+\)", body
			)
		)
	)

	def ending(missing: list[str], room: int) -> str:
		"""The missing links (as many as fit) and the hint."""
		line = "\n📍" if missing else ""
		for link in missing:
			if len(line) + 1 + len(link) + len(hint) <= room:
				line += f" {link}"
		return line + hint

	end = ending([link for link in links if link not in last], 10**6)
	if len(last) + len(end) > 2000:
		before.append(last)
		last, end = "", ending(links, 2000).removeprefix("\n")
	for chunk in before:
		await chat.send(chunk, allowed_mentions=allowed_mentions)
	message = await chat.send(last + end, allowed_mentions=allowed_mentions)
	try:
		await message.add_reaction(CALL_EMOJI)
	except discord.HTTPException:
		logger.warning("Could not salute call %s", message.id)


def is_open_call(message: discord.Message, bot_id: int) -> bool:
	"""The bot's own message, saluted by the bot, and not yet taken."""
	saluted = any(r.me and str(r.emoji) == CALL_EMOJI for r in message.reactions)
	# Other embeds are only Discord's previews of links in the call.
	taken = TAKEN_BY in message.content or any(
		(e.description or "").startswith(TAKEN_BY) for e in message.embeds
	)
	return message.author.id == bot_id and saluted and not taken


async def take_call(
	channel: discord.TextChannel,
	message_id: int,
	member: discord.Member,
	galaxy: Galaxy,
) -> None:
	"""Marks the call as taken by `member`, who starts watching any PDA it's about,
	unless someone already took it."""
	async with _call_locks.setdefault(channel.id, asyncio.Lock()):
		try:
			message = await channel.fetch_message(message_id)
		except discord.HTTPException:
			return
		if not is_open_call(message, channel.guild.me.id):
			return
		taken = TAKEN_BY + plain_name(member)
		call = message.content.replace(WATCH_HINT, "")
		content = f"{call}\n{taken}"
		if len(content) <= 2000:
			await message.edit(content=content, allowed_mentions=NO_MENTIONS)
		else:  # no room in the text: an embed has its own limit
			await message.edit(
				content=call,
				embed=discord.Embed(description=taken),
				allowed_mentions=NO_MENTIONS,
			)
	await watch_linked_pdas(channel.guild, galaxy, message.content, member)


def _notice_channel(
	guild: discord.Guild, galaxy: Galaxy, notice: Notice
) -> GuildChannel | None:
	return target_channel(guild, galaxy, notice.target, notice.id)


def target_channel(
	guild: discord.Guild, galaxy: Galaxy, target: str, id: str
) -> GuildChannel | None:
	"""The channel a notice target (and ID) means; see Notice."""
	if target == HANGAR:
		return ship_channel(guild, galaxy, id, ch.SHIP_HANGAR)
	if target == BRIDGE:
		return ship_channel(guild, galaxy, id, ch.SHIP_BRIDGE)
	if target == PDA:
		player = galaxy.players.get(id)
		return guild.get_channel(player.pda_channel_id or 0) if player else None
	if target == CONTROL:
		return get_channel(guild, galaxy, ch.CONTROL_CALLS)
	if target == BROADCAST:
		return get_channel(guild, galaxy, ch.CONTROL_BROADCASTS)
	if target == BRIG:
		return get_channel(guild, galaxy, ch.BRIG)
	if target == COUNCIL:
		return get_channel(guild, galaxy, ch.COUNCIL_CHAMBERS)
	if target == COMBAT:
		coords = galaxy.coordinates.get(id)
		channel_id = coords.combat_text_channel_id if coords else None
		return guild.get_channel(channel_id) if channel_id else None
	return None


# Under a call about a PDA its reader may not be able to open.
WATCH_HINT = "\n-# Salute to take this and open the PDA."


def for_control(
	guild: discord.Guild,
	galaxy: Galaxy,
	text: str,
	readers: list[discord.Member],
	*,
	pinged: int | None = None,
	claim: bool = True,
) -> str:
	"""Text for control's channels, with names written out (see names.py) and links to
	PDAs that show the PDA's name: Discord shows an ordinary link as "No Access" to
	controllers not watching it. `readers` are those who can see the channel. `claim`
	says the message is a call to be saluted."""
	pdas = set(galaxy.discord.pdas.values())
	hidden = False

	def channel(match: re.Match[str]) -> str:
		nonlocal hidden
		pda = guild.get_channel(int(match[1]))
		if pda is None or pda.id not in pdas:
			return match[0]
		if not all(pda.permissions_for(m).view_channel for m in readers):
			hidden = True
		# take_call reads the PDA's ID back from this link.
		return f"[#{pda.name}](https://discord.com/channels/{guild.id}/{pda.id})"

	text = re.sub(r"<#(\d+)>", channel, with_names(guild, text, pinged=pinged))
	return text + WATCH_HINT if hidden and claim else text


PDA_WATCH = discord.PermissionOverwrite(
	view_channel=True, send_messages=True, read_message_history=True, pin_messages=True
)


def crew_user_ids(guild: discord.Guild, galaxy: Galaxy, ship: Ship) -> set[int]:
	"""The Discord users in a ship's crew: before /startgame, those with its crew role."""
	if galaxy.started:
		return {
			p.discord_user_id
			for p in galaxy.players.values()
			if ship.id in p.crew_affiliations
		}
	name = ch.crew_role_name(ship.name)
	return {m.id for role in guild.roles if role.name == name for m in role.members}


async def stop_watching(
	guild: discord.Guild, galaxy: Galaxy, gm: discord.Member
) -> None:
	"""Ends all of an ex-controller's PDA watching (but not access to their own PDA)."""

	async def stop(pda: GuildChannel) -> None:
		try:
			await pda.set_permissions(gm, overwrite=None)
		except discord.HTTPException:
			logger.warning("Couldn't stop %s watching #%s", gm, pda.name)

	others = [
		guild.get_channel(c) for u, c in galaxy.discord.pdas.items() if u != gm.id
	]
	await asyncio.gather(
		*(
			stop(pda)
			for pda in others
			if pda is not None and not pda.overwrites_for(gm).is_empty()
		)
	)


async def watch_linked_pdas(
	guild: discord.Guild, galaxy: Galaxy, text: str, gm: discord.Member
) -> None:
	"""Starts the controller watching every PDA the call links to, as /watch does."""
	pdas = set(galaxy.discord.pdas.values())
	linked = {int(id) for id in re.findall(rf"(?:<#|/channels/{guild.id}/)(\d+)", text)}

	async def watch(pda: GuildChannel) -> None:
		try:
			await pda.set_permissions(gm, overwrite=PDA_WATCH)
		except discord.HTTPException:
			logger.warning("Couldn't let %s watch #%s", gm, pda.name)

	found = [guild.get_channel(id) for id in linked & pdas]
	await asyncio.gather(
		*(
			watch(pda)
			for pda in found
			if pda is not None and not pda.permissions_for(gm).view_channel
		)
	)


def channel_link(channel: object) -> str:
	"""The same link line for one channel (e.g. where a command was run), or ""."""
	mention = getattr(channel, "mention", None)
	return f"\n📍 {mention}" if mention else ""


def link_line(guild: discord.Guild, galaxy: Galaxy, notice: Notice) -> str:
	"""A line of clickable channel links for the notice's `links`, or ""."""
	channels = [target_channel(guild, galaxy, t, id) for t, id in notice.links]
	mentions = [c.mention for c in channels if c is not None]
	return "\n📍 " + " ".join(dict.fromkeys(mentions)) if mentions else ""


def office_role_names(roles: RolesConfig) -> list[str]:
	"""The roles /startgame reads offices from (the Press included)."""
	return [roles.PRESIDENT, roles.COUNCILLOR, roles.FIRST_RESPONDER, roles.PRESS]


def game_role_names(galaxy: Galaxy, roles: RolesConfig) -> set[str]:
	"""Every role the game gives: crews, offices and the Press."""
	names = {ch.crew_role_name(ship.name) for ship in galaxy.ships.values()}
	return names | set(office_role_names(roles))


async def strip_game_roles(
	guild: discord.Guild, galaxy: Galaxy, player: Player, roles: RolesConfig
) -> list[str]:
	"""Removes the player's game roles in one call; returns the names removed."""
	member = guild.get_member(player.discord_user_id)
	if member is None:
		return []
	names = game_role_names(galaxy, roles)
	removed = [role for role in member.roles if role.name in names]
	if removed:
		await member.remove_roles(*removed, reason="ADAMA: died")
	return [role.name for role in removed]


async def give_roles(guild: discord.Guild, player: Player, names: list[str]) -> None:
	member = guild.get_member(player.discord_user_id)
	if member is None:
		return
	wanted = [r for r in guild.roles if r.name in names and r not in member.roles]
	if wanted:
		await member.add_roles(*wanted, reason="ADAMA")


async def set_role(
	guild: discord.Guild, player: Player, name: str, given: bool
) -> None:
	"""Gives or removes one role by name (e.g. President when elected or deposed)."""
	member = guild.get_member(player.discord_user_id)
	if member is not None:
		await set_member_role(member, name, given)


async def set_member_role(member: discord.Member, name: str, given: bool) -> None:
	role = discord.utils.get(member.guild.roles, name=name)
	if role is None:
		return
	if given and role not in member.roles:
		await member.add_roles(role, reason="ADAMA")
	elif not given and role in member.roles:
		await member.remove_roles(role, reason="ADAMA")


async def restore_player(
	guild: discord.Guild, galaxy: Galaxy, player: Player, roles: RolesConfig
) -> None:
	"""A player who left the server and rejoined: Discord dropped their roles and
	permissions, so give back their crew and office roles, and their channels."""
	if player.dead:
		await sync_player(guild, galaxy, player)
		return
	await sync_crew_roles(guild, galaxy, player)
	offices = [name for name, held in office_roles(player, roles).items() if held]
	await give_roles(guild, player, offices)
	await sync_player(guild, galaxy, player)


async def verify_channel_access(
	guild: discord.Guild, galaxy: Galaxy, keys: tuple[str, ...]
) -> None:
	"""Re-reads the channels' permissions from Discord (not the cache) and corrects
	any player whose access doesn't match the game, logging each fix. A safety net
	after moving channels, e.g. /relocate."""
	for key in keys:
		cached = get_channel(guild, galaxy, key)
		if cached is None:
			continue
		try:
			fresh = await guild.fetch_channel(cached.id)
		except discord.HTTPException:
			logger.warning("Couldn't fetch #%s to check its access", cached.name)
			continue
		if not isinstance(fresh, (discord.TextChannel, discord.VoiceChannel)):
			continue
		for player in galaxy.players.values():
			member = guild.get_member(player.discord_user_id)
			if member is None:
				continue
			want = _to_overwrite(fresh, player_access(galaxy, player).get(fresh.id))
			if fresh.overwrites_for(member) == want:
				continue
			logger.warning(
				"Fixing %s's access to #%s: it didn't match the game",
				member,
				fresh.name,
			)
			await fresh.set_permissions(
				member, overwrite=None if want.is_empty() else want
			)


async def sync_players(
	guild: discord.Guild, galaxy: Galaxy, players: list[Player]
) -> None:
	"""sync_player for several players at once."""
	await asyncio.gather(*(sync_player(guild, galaxy, p) for p in players))


def wanted_overwrites(
	guild: discord.Guild, galaxy: Galaxy, member: discord.Member
) -> dict[int, discord.PermissionOverwrite]:
	"""Channel ID -> the member's own permissions, for every channel where the bot gives
	them person by person: game channels, the pregame lobby and their own PDA. Empty
	permissions mean they should have none. Other people's PDAs: see audit_permissions."""
	empty = discord.PermissionOverwrite()
	player = galaxy.player_by_user(member.id)
	access = player_access(galaxy, player) if player is not None else {}
	wanted = {}
	for channel_id in managed_channels(galaxy):
		channel = guild.get_channel(channel_id)
		if channel is not None:
			wanted[channel_id] = _to_overwrite(channel, access.get(channel_id))
	in_lobby = member.id in galaxy.discord.admitted
	for key, overwrite in LOBBY_ACCESS.items():
		if key in galaxy.discord.channels:
			wanted[galaxy.discord.channels[key]] = overwrite if in_lobby else empty
	own = galaxy.discord.pdas.get(member.id)
	if own is not None:
		wanted[own] = PDA_ACCESS if player is not None or in_lobby else empty
	return wanted


@dataclass
class WrongPermission:
	channel: GuildChannel
	member: discord.Member
	want: discord.PermissionOverwrite


# The kinds of channel the bot makes.
CHANNEL_CLASSES: dict[int, Any] = {
	discord.ChannelType.text.value: discord.TextChannel,
	discord.ChannelType.news.value: discord.TextChannel,
	discord.ChannelType.voice.value: discord.VoiceChannel,
	discord.ChannelType.stage_voice.value: discord.StageChannel,
	discord.ChannelType.category.value: discord.CategoryChannel,
	discord.ChannelType.forum.value: discord.ForumChannel,
}


async def fetch_channels(guild: discord.Guild) -> dict[int, GuildChannel]:
	"""The server's channels by ID, read from Discord itself rather than the bot's cache.
	Other kinds are skipped: guild.fetch_channels() fails outright if the server has one
	discord.py doesn't know (e.g. type 20)."""
	state = guild._state
	channels = [
		CHANNEL_CLASSES[data["type"]](state=state, guild=guild, data=data)
		for data in await state.http.get_all_guild_channels(guild.id)
		if data["type"] in CHANNEL_CLASSES
	]
	return {channel.id: channel for channel in channels}


async def audit_permissions(
	guild: discord.Guild,
	galaxy: Galaxy,
	members: list[discord.Member],
	roles: RolesConfig,
) -> list[WrongPermission]:
	"""Every channel where one of these members' own permissions aren't what they should
	be, read from Discord itself rather than the bot's cache."""
	channels = await fetch_channels(guild)
	pdas = set(galaxy.discord.pdas.values())
	wrong = []
	for member in members:
		wanted = wanted_overwrites(guild, galaxy, member)
		# In anyone else's PDA: watching if they're a controller, nothing if not.
		for pda_id in pdas - wanted.keys():
			pda = channels.get(pda_id)
			if pda is not None and not pda.overwrites_for(member).is_empty():
				watching = is_gm(member, roles)
				wanted[pda_id] = (
					PDA_WATCH if watching else discord.PermissionOverwrite()
				)
		for channel_id, want in wanted.items():
			channel = channels.get(channel_id)
			if channel is not None and channel.overwrites_for(member) != want:
				wrong.append(WrongPermission(channel, member, want))
	return wrong


@dataclass
class PermissionsUpdate:
	"""What /updatepermissions did: (member, what) for each change, and for each thing
	Discord refused."""

	changed: list[tuple[discord.Member, str]] = field(default_factory=list)
	failed: list[tuple[discord.Member, str]] = field(default_factory=list)


def office_roles(player: Player, roles: RolesConfig) -> dict[str, bool]:
	"""Each office role's name, and whether the player should have it."""
	offices = {
		roles.PRESIDENT: player.president,
		roles.COUNCILLOR: player.councillor,
		roles.FIRST_RESPONDER: player.first_responder,
		roles.PRESS: player.press,
	}
	return {name: held and not player.dead for name, held in offices.items()}


async def _correct_roles(
	guild: discord.Guild,
	galaxy: Galaxy,
	player: Player,
	member: discord.Member,
	roles: RolesConfig,
	result: PermissionsUpdate,
) -> None:
	"""Gives the player exactly the crew and office roles the game says they have."""
	wrong: list[tuple[discord.Role, bool]] = []  # and whether they should have it
	for ship_id, created in galaxy.discord.ship_channels.items():
		role = guild.get_role(created.get(ch.SHIP_ROLE, 0))
		crew = ship_id in player.crew_affiliations and not player.dead
		if role is not None and crew != (role in member.roles):
			wrong.append((role, crew))
	for name, holds_office in office_roles(player, roles).items():
		# Offices go by role name, and a server can have several roles with one name:
		# any of them will do for a holder, and nobody else may have any.
		named = [r for r in guild.roles if r.name == name]
		has = [r for r in named if r in member.roles]
		if not holds_office:
			wrong += [(r, False) for r in has]
		elif named and not has:
			wrong.append((named[0], True))
	for role, held in wrong:
		try:
			if held:
				await member.add_roles(role, reason="ADAMA: /updatepermissions")
			else:
				await member.remove_roles(role, reason="ADAMA: /updatepermissions")
		except discord.HTTPException:
			logger.warning("Couldn't correct %s's %s role", member, role.name)
			verb = "give" if held else "remove"
			result.failed.append((member, f"couldn't {verb} the {role.name} role"))
		else:
			verb = "given" if held else "lost"
			result.changed.append((member, f"{verb} the {role.name} role"))


async def _clear_lost_voice(
	guild: discord.Guild,
	galaxy: Galaxy,
	members: list[discord.Member],
	result: PermissionsUpdate,
) -> None:
	"""Disconnects anyone still in a game or lobby voice channel they can't join: Discord
	leaves people connected when their permissions change."""
	checked = managed_channels(galaxy) | {
		galaxy.discord.channels[key]
		for key in LOBBY_ACCESS
		if key in galaxy.discord.channels
	}
	inside = [
		m
		for m in members
		if m.voice and m.voice.channel and m.voice.channel.id in checked
	]
	if not inside:
		return
	try:
		channels = await fetch_channels(guild)
	except discord.HTTPException:
		logger.warning("Couldn't check who should leave voice in %s", guild.name)
		result.failed += [(m, "couldn't check their voice channel") for m in inside]
		return

	async def check(member: discord.Member) -> None:
		try:
			# Asked afresh: they may only just have been moved (e.g. into the brig).
			now = (await member.fetch_voice()).channel
			channel = channels.get(now.id) if now and now.id in checked else None
			if channel is None:
				return
			allowed = channel.permissions_for(member)
			if allowed.view_channel and allowed.connect:
				return
			await member.move_to(None)
		except discord.NotFound:
			return  # they've left voice
		except discord.HTTPException:
			logger.warning("Couldn't take %s out of voice", member)
			result.failed.append((member, "couldn't check their voice channel"))
		else:
			result.changed.append((member, f"disconnected from {channel.name}"))

	await asyncio.gather(*(check(m) for m in inside))


async def update_permissions(
	guild: discord.Guild,
	galaxy: Galaxy,
	members: list[discord.Member],
	roles: RolesConfig,
) -> PermissionsUpdate:
	"""/updatepermissions: corrects these members' channel permissions (and, once the game
	has started, players' crew and office roles), then disconnects anyone left in a voice
	channel they've lost. One refusal from Discord doesn't stop the rest."""
	try:
		wrong = await audit_permissions(guild, galaxy, members, roles)
	except discord.HTTPException as error:
		raise UserError(
			"Discord wouldn't list the channels, so nothing was changed. Try again."
		) from error
	result = PermissionsUpdate()
	players = [
		(m, p) for m in members if (p := galaxy.player_by_user(m.id)) is not None
	]
	if galaxy.started:
		await asyncio.gather(
			*(_correct_roles(guild, galaxy, p, m, roles, result) for m, p in players)
		)

	async def sync(member: discord.Member, player: Player) -> bool:
		try:
			await sync_player(guild, galaxy, player)
		except discord.HTTPException:
			logger.warning("Couldn't sync %s", member)
			return False
		return True

	# Players first, the usual way: it also moves them out of voice channels they've lost.
	synced = await asyncio.gather(*(sync(m, p) for m, p in players))

	refused: dict[tuple[int, int], WrongPermission] = {}

	async def fix(item: WrongPermission) -> None:
		want = item.want
		if want == PDA_WATCH and not is_gm(item.member, roles):
			want = discord.PermissionOverwrite()  # /ungm was run in the meantime
		try:
			await item.channel.set_permissions(
				item.member, overwrite=None if want.is_empty() else want
			)
		except discord.HTTPException:
			logger.warning(
				"Couldn't fix %s's access to #%s", item.member, item.channel.name
			)
			refused[item.member.id, item.channel.id] = item

	if wrong:
		# Whatever that left: non-players, lobby channels, other people's PDAs, and
		# anything the bot's cache had wrong.
		try:
			left = await audit_permissions(guild, galaxy, members, roles)
		except discord.HTTPException:
			left = wrong  # setting some of them twice does no harm
		await asyncio.gather(*(fix(item) for item in left))
	for (member, player), done in zip(players, synced):
		if not done and not await sync(member, player):
			result.failed.append((member, "couldn't be fully updated"))
	if refused:
		# That second try may have got some of them through.
		try:
			last = await audit_permissions(guild, galaxy, members, roles)
		except discord.HTTPException:
			logger.warning("Couldn't check what is still wrong in %s", guild.name)
		else:
			still = {(item.member.id, item.channel.id) for item in last}
			refused = {key: item for key, item in refused.items() if key in still}
	for item in refused.values():
		result.failed.append((item.member, f"couldn't change #{item.channel.name}"))
	for item in wrong:
		if (item.member.id, item.channel.id) not in refused:
			verb = "removed from" if item.want.is_empty() else "corrected in"
			result.changed.append((item.member, f"{verb} #{item.channel.name}"))
	await _clear_lost_voice(guild, galaxy, members, result)
	return result


JOIN_EMOJI = "✅"
IN_PROGRESS_MESSAGE = (
	f"A game of **Den of Wolves** is in progress. React with {JOIN_EMOJI} to join "
	"the pregame lobby: control can add you to the game from there."
)


async def keep_lobby_open(
	guild: discord.Guild, galaxy: Galaxy, players: list[Player]
) -> list[int]:
	"""/startgame: the new players leave the pregame lobby; everyone else stays, and
	anyone still queued is let in (there is no limit once the game is running). The
	start message stays, so people can still react to join. Returns the user IDs left
	in the lobby."""
	for player in players:
		await leave_lobby_for_game(guild, galaxy, player.discord_user_id)
	for user_id in list(galaxy.discord.queue):
		member = guild.get_member(user_id)
		if member is not None:
			await admit_to_lobby(guild, galaxy, member, pda=False)
	galaxy.discord.queue.clear()
	channel = get_channel(guild, galaxy, ch.STARTING_GAMES)
	message_id = galaxy.discord.start_message_id
	if message_id is not None and isinstance(channel, discord.TextChannel):
		try:
			await channel.get_partial_message(message_id).edit(
				content=IN_PROGRESS_MESSAGE
			)
		except discord.HTTPException:
			logger.warning("Couldn't edit the start message in %s", guild.name)
	return list(galaxy.discord.admitted)


async def set_role_permissions(
	guild: discord.Guild, galaxy: Galaxy, roles: RolesConfig
) -> None:
	"""Role-wide permissions for the game: the press posts news, and control can see,
	post and speak in every fleet channel."""
	control = get_control_role(guild, roles)
	press = discord.utils.get(guild.roles, name=roles.PRESS)
	newscasts = get_channel(guild, galaxy, ch.NEWSCASTS)
	if press is not None and newscasts is not None:
		await newscasts.set_permissions(press, view_channel=True, send_messages=True)
	if control is None:
		return
	for key in (
		ch.LAWS,
		ch.SECRET_LAWS,
		ch.COUNCIL_NOTES,
		ch.NEWSCASTS,
		ch.CONTROL_BROADCASTS,
		ch.COUNCIL_CHAMBERS,
		ch.BRIG,
	):
		channel = get_channel(guild, galaxy, key)
		if channel is not None:
			await channel.set_permissions(
				control,
				view_channel=True,
				send_messages=True,
				read_message_history=True,
			)
	for key in (
		ch.VC_FLEET_ANNOUNCEMENTS,
		ch.VC_NEWS_BROADCASTS,
		ch.VC_COUNCIL_CHAMBERS,
		ch.VC_BRIG,
	):
		channel = get_channel(guild, galaxy, key)
		if channel is not None:
			await channel.set_permissions(
				control, view_channel=True, connect=True, speak=True
			)


async def delete_pda(guild: discord.Guild, galaxy: Galaxy, user_id: int) -> None:
	channel = guild.get_channel(galaxy.discord.pdas.pop(user_id, 0))
	if channel is not None:
		await channel.delete(reason="ADAMA: no game role")
