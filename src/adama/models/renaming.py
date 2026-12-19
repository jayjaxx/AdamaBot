"""Names that special rules go by, kept when control renames the thing that has them."""

from typing import ClassVar


class Renamable:
	"""A ship, station or action card. Some have rules that go by name (the Aegis, a
	Sickbay, Prisoner Labour...): those keep them, whatever they are renamed to."""

	SPECIAL_NAMES: ClassVar[frozenset[str]] = frozenset()

	name: str
	original_name: str  # "" unless it was renamed and its old name has rules

	@property
	def rules_name(self) -> str:
		"""The name to check for special rules. For showing it to people, use `name`."""
		return self.original_name or self.name

	def has_rules_of(self, name: str) -> bool:
		"""Whether it works as the thing with this name (exact, but in any case)."""
		return self.rules_name.casefold() == name.casefold()

	def rename(self, name: str) -> None:
		"""Anything without special rules just takes the new name, and any rules that
		go with it (so a mistyped "Sickbey" can be put right). Renamed back to its rules'
		name, in any case, it has no other name to remember."""
		special = self.rules_name.casefold() in self.SPECIAL_NAMES
		same = name.casefold() == self.rules_name.casefold()
		self.original_name = self.rules_name if special and not same else ""
		self.name = name
