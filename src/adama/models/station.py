from dataclasses import dataclass, field
from typing import Any, ClassVar, Self

from adama.models.renaming import Renamable
from adama.models.resources import ResourcesContainer, StationCost


@dataclass
class StationMode:
	"""One choice of output for a station (e.g. Mining Facility "ore")."""

	name: str
	input: ResourcesContainer = field(default_factory=ResourcesContainer)
	output: ResourcesContainer = field(default_factory=ResourcesContainer)
	morale_modifier: int = 0

	def to_dict(self) -> dict[str, Any]:
		return {
			"name": self.name,
			"input": self.input.to_dict(),
			"output": self.output.to_dict(),
			"morale_modifier": self.morale_modifier,
		}

	@classmethod
	def from_dict(cls, data: dict[str, Any]) -> Self:
		return cls(
			name=data["name"],
			input=ResourcesContainer.from_dict(data["input"]),
			output=ResourcesContainer.from_dict(data["output"]),
			morale_modifier=data["morale_modifier"],
		)


# The Sickbay card before the bot healed its patients itself.
OLD_SICKBAY_DESCRIPTION = "Heal 1 wounded crew (call control)"
SICKBAY_DESCRIPTION = "Heal 1 wounded crew at the end of the turn"


@dataclass
class Station(Renamable):
	SPECIAL_NAMES: ClassVar[frozenset[str]] = frozenset(
		{
			"brig",
			"cells",
			"council chamber",
			"fuel storage",
			"guard quarters",
			"jump drive",
			"sickbay",
		}
	)

	id: str
	name: str
	description: str = ""
	usable: bool = True
	reusable: bool = False
	startofturn: bool = False
	exhausted: bool = False
	# Set by /activate (or control's /exhauststation) until /endturn. Not the same as
	# exhausted: repairs and dispersals exhaust a station too.
	activated: bool = False
	damaged: bool = False
	damaged_description: str = ""
	alert_gm_on_use: bool = False
	alert_gm_on_damage: bool = False
	riot: bool = False
	input: StationCost = field(default_factory=lambda: StationCost(crew_keyword="team"))
	output: ResourcesContainer = field(default_factory=ResourcesContainer)
	repair_cost: StationCost = field(default_factory=StationCost)
	modes: list[StationMode] = field(default_factory=list)
	units_used_this_turn: list[str] = field(default_factory=list)
	# Units a Sickbay heals at /endturn (also listed in units_used_this_turn).
	patients: list[str] = field(default_factory=list)
	# See Renamable.
	original_name: str = ""

	def to_dict(self) -> dict[str, Any]:
		return {
			"name": self.name,
			"description": self.description,
			"usable": self.usable,
			"reusable": self.reusable,
			"startofturn": self.startofturn,
			"exhausted": self.exhausted,
			"activated": self.activated,
			"damaged": self.damaged,
			"damaged_description": self.damaged_description,
			"alert_gm_on_use": self.alert_gm_on_use,
			"alert_gm_on_damage": self.alert_gm_on_damage,
			"riot": self.riot,
			"input": self.input.to_dict(),
			"output": self.output.to_dict(),
			"repair_cost": self.repair_cost.to_dict(),
			"modes": [mode.to_dict() for mode in self.modes],
			"units_used_this_turn": list(self.units_used_this_turn),
			**({"patients": list(self.patients)} if self.patients else {}),
			**({"original_name": self.original_name} if self.original_name else {}),
		}

	@classmethod
	def from_dict(cls, id: str, data: dict[str, Any]) -> Self:
		if data["description"] == OLD_SICKBAY_DESCRIPTION:
			# Saved before then: control no longer needs calling.
			data = {
				**data,
				"description": SICKBAY_DESCRIPTION,
				"alert_gm_on_use": False,
			}
		return cls(
			id=id,
			name=data["name"],
			description=data["description"],
			usable=data["usable"],
			reusable=data["reusable"],
			startofturn=data["startofturn"],
			exhausted=data["exhausted"],
			# Games saved before the field existed: an exhausted station, or a reusable
			# one with units used this turn, was (most likely) activated.
			activated=data.get(
				"activated",
				data["exhausted"]
				or (data["reusable"] and bool(data["units_used_this_turn"])),
			),
			damaged=data["damaged"],
			damaged_description=data["damaged_description"],
			alert_gm_on_use=data["alert_gm_on_use"],
			alert_gm_on_damage=data["alert_gm_on_damage"],
			riot=data["riot"],
			input=StationCost.from_dict(data["input"]),
			output=ResourcesContainer.from_dict(data["output"]),
			repair_cost=StationCost.from_dict(data["repair_cost"]),
			modes=[StationMode.from_dict(mode) for mode in data["modes"]],
			units_used_this_turn=list(data["units_used_this_turn"]),
			patients=list(data.get("patients", [])),
			original_name=data.get("original_name", ""),
		)
