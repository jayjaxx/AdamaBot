from dataclasses import dataclass
from typing import Any, Self

# On-foot units and squadrons must never contain "team", or they could be spent as crew.
NON_CREW_UNIT_WORDS = ("marine", "security", "fighter")


def is_misleading_team_name(name: str) -> bool:
	"""An on-foot unit or squadron named like a team (e.g. "Marine Team")."""
	folded = name.casefold()
	return "team" in folded and any(word in folded for word in NON_CREW_UNIT_WORDS)


@dataclass
class Unit:
	"""A team, on-foot unit or squadron. Its location is whichever ship or shuttle holds it."""

	id: str
	name: str
	affiliation: str
	damaged: bool = False
	exhausted: bool = False

	def to_dict(self) -> dict[str, Any]:
		return {
			"name": self.name,
			"affiliation": self.affiliation,
			"damaged": self.damaged,
			"exhausted": self.exhausted,
		}

	@classmethod
	def from_dict(cls, id: str, data: dict[str, Any]) -> Self:
		return cls(
			id=id,
			name=data["name"],
			affiliation=data["affiliation"],
			damaged=data["damaged"],
			exhausted=data["exhausted"],
		)
