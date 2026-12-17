"""Accessibility contract: the host renders, the engine specifies.

Every instrument and decision carries machine-readable requirements so a host
can comply — and the engine refuses to serve an instrument to a surface that
declares it cannot meet them. The refusal is the point: a silent downgrade (a
decision served to a screen that cannot read it aloud) is worse than an
abstention, because the learner never learns why nothing worked.

The contract is nine fields (ADR-001 §4). A surface declares them once; the
engine compares the declaration against the requirement and names every missing
field, not just the first. "Cannot serve" with no list is a support ticket.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Final

#: The nine contract fields, with the type each declaration must have.
CONTRACT_FIELDS: Final = {
    "response_modes": tuple,
    "reading_level": int,
    "instruction_audio_required": bool,
    "time_limit_adjustable": bool,
    "max_targets_per_screen": int,
    "distraction_constraints": tuple,
    "memory_demand": str,
    "symbol_support": bool,
    "resumable": bool,
}

RESPONSE_MODES: Final = ("touch", "keyboard", "audio", "switch", "symbol", "partner")
MEMORY_DEMANDS: Final = ("none", "low")
READING_LEVELS: Final = (1, 2, 3, 4, 5)

#: What the engine needs from a surface to serve each action. Requirements are
#: a *subset* of the declaration: an extra capability the surface has (bigger
#: text, an extra response mode) is never a problem.
REQUIREMENTS: Final[dict[str, dict[str, Any]]] = {
    "next_item_difficulty": {
        "response_modes": ("touch", "keyboard"),
        "reading_level": 3,
        "max_targets_per_screen": 6,
        "time_limit_adjustable": True,
        "resumable": True,
    },
    "spaced_review": {
        "response_modes": ("touch", "keyboard"),
        "reading_level": 3,
        "max_targets_per_screen": 6,
        "time_limit_adjustable": True,
        "resumable": True,
    },
    "worked_example": {
        "response_modes": ("touch", "keyboard"),
        "reading_level": 3,
        "instruction_audio_required": True,
        "max_targets_per_screen": 6,
        "time_limit_adjustable": True,
        "resumable": True,
    },
    # A consistency check across the decision, used before we know the action:
    # the strictest requirement of the closed action set.
    "decide": {
        "response_modes": ("touch", "keyboard"),
        "reading_level": 3,
        "instruction_audio_required": False,
        "max_targets_per_screen": 6,
        "time_limit_adjustable": True,
        "resumable": True,
    },
    # ADR-001 §4: an instrument for this profile always offers audio and symbol
    # support and never depends on memory.
    "probe": {
        "response_modes": ("touch", "audio"),
        "reading_level": 3,
        "instruction_audio_required": True,
        "max_targets_per_screen": 4,
        "time_limit_adjustable": True,
        "memory_demand": "low",
        "symbol_support": True,
        "resumable": True,
    },
}


@dataclass(frozen=True, slots=True)
class Surface:
    """A host's declaration, validated once at the boundary."""

    surface_id: str
    capabilities: dict[str, Any]

    def as_dict(self) -> dict[str, Any]:
        return {"surface_id": self.surface_id, "capabilities": dict(self.capabilities)}


@dataclass(frozen=True, slots=True)
class Match:
    """The answer, with *every* missing field rather than the first failure."""

    ok: bool
    missing: tuple[str, ...]
    requirement: str

    def as_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "missing": list(self.missing), "requirement": self.requirement}


class InvalidContract(ValueError):
    """A declaration that is not a contract at all."""

    def __init__(self, message: str, *, field: str) -> None:
        super().__init__(message)
        self.field = field


def validate_declaration(capabilities: dict[str, Any]) -> dict[str, Any]:
    """Normalise and type-check a declaration; unknown fields are refused.

    Unknown fields are refused rather than ignored: a host that declares
    `text_scale` believing it means something should be told it does not, not
    have it silently dropped from a compliance story.
    """
    if not isinstance(capabilities, dict):
        raise InvalidContract("capabilities must be an object", field="capabilities")
    unknown = sorted(set(capabilities) - set(CONTRACT_FIELDS))
    if unknown:
        raise InvalidContract(f"unknown contract field {unknown[0]!r}", field=unknown[0])
    cleaned: dict[str, Any] = {}
    for name, expected in CONTRACT_FIELDS.items():
        if name not in capabilities:
            continue
        value = capabilities[name]
        if expected is tuple:
            if not isinstance(value, (list, tuple)) or not all(
                isinstance(item, str) for item in value
            ):
                raise InvalidContract(f"{name} must be a list of strings", field=name)
            unknown_modes = (
                sorted(set(value) - set(RESPONSE_MODES)) if name == "response_modes" else []
            )
            if unknown_modes:
                raise InvalidContract(f"{name} contains unknown {unknown_modes[0]!r}", field=name)
            cleaned[name] = tuple(value)
            continue
        if expected is int and isinstance(value, bool):
            raise InvalidContract(f"{name} must be an integer", field=name)
        if not isinstance(value, expected):
            raise InvalidContract(f"{name} must be {expected.__name__}", field=name)
        cleaned[name] = value
    if "reading_level" in cleaned and cleaned["reading_level"] not in READING_LEVELS:
        raise InvalidContract("reading_level must be 1-5", field="reading_level")
    if "memory_demand" in cleaned and cleaned["memory_demand"] not in MEMORY_DEMANDS:
        raise InvalidContract("memory_demand must be none or low", field="memory_demand")
    if "max_targets_per_screen" in cleaned and not 1 <= cleaned["max_targets_per_screen"] <= 12:
        raise InvalidContract("max_targets_per_screen must be 1-12", field="max_targets_per_screen")
    return cleaned


def match_contract(requirement: str, declared: dict[str, Any] | None) -> Match:
    """Compare what an action needs with what the surface says it can do.

    ``declared is None`` means the host has not declared a surface. That is not
    silently a pass: it is reported as a match with an empty requirement list,
    and the *caller* decides. `evaluate` skips the check for a host that has
    never declared one, because refusing every existing integration on upgrade
    day would be a breaking change dressed as accessibility.
    """
    needed = REQUIREMENTS.get(requirement)
    if needed is None:
        raise LookupError(requirement)
    if declared is None:
        return Match(ok=True, missing=(), requirement="undeclared")

    missing: list[str] = []
    for field, required in needed.items():
        if field not in declared:
            missing.append(field)
            continue
        value = declared[field]
        if field == "response_modes":
            if not set(required) <= set(value):
                missing.append(field)
        elif field == "reading_level":
            # A lower number is simpler text. The surface must render text at
            # least as simple as the requirement.
            if int(value) > int(required):
                missing.append(field)
        elif field == "max_targets_per_screen":
            # The surface's limit is how many it can show; it must be able to
            # show no more than the requirement asks for, else the screen is
            # busier than the instrument allows.
            if int(value) > int(required):
                missing.append(field)
        elif field == "memory_demand":
            order = {"none": 0, "low": 1}
            if order.get(str(value), 9) > order.get(str(required), 0):
                missing.append(field)
        elif isinstance(required, bool) and bool(value) is not required:
            missing.append(field)
    return Match(ok=not missing, missing=tuple(missing), requirement=requirement)


def probe_start_allowed(declared: dict[str, Any] | None) -> Match:
    """`POST /v1/probes/start` runs the same check as serving a decision."""
    return match_contract("probe", declared)
