"""People's names as plain text in the bot's messages.

The bot's mentions rarely ping, and Discord shows one that doesn't as @unknown-user to
anyone whose app hasn't come across that person yet. A written name always shows.
"""

import re

import discord


def plain_name(member: discord.Member | discord.User) -> str:
	name = discord.utils.escape_markdown(member.display_name)
	# Someone called "everyone" or "here" mustn't make it a real ping.
	return f"**{discord.utils.escape_mentions(f'@{name}')}**"


def with_names(
	guild: discord.Guild | None, text: str, *, pinged: int | None = None
) -> str:
	"""The text with every mention of a member written out. `pinged` is a user whose
	mention is a real ping, so it's left alone."""
	if guild is None:
		return text

	def name(match: re.Match[str]) -> str:
		member = guild.get_member(int(match[1]))
		if member is None or member.id == pinged:
			return match[0]
		return plain_name(member)

	return re.sub(r"<@!?(\d+)>", name, text)
