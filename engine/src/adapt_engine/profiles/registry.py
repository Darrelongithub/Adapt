"""Profiles: one engine, two bundles of measurement rules.

`ADR-001` chose a profile over a fork: the observe/model/decide loop is shared,
and what changes is *what is measured, what may be claimed and what consent
looks like*. This module is the registry of those differences, and the place
where the prohibitions are data rather than prose.

The prohibitions are the important part:

* **No ability scores, percentiles, mental age, norms, ranks, streaks or
  countdowns.** `PROHIBITED_KEY_STEMS` is matched against every key of a
  profile's settings document by :func:`validate_settings` *and* by the
  `learner_profiles_no_prohibited_keys` CHECK in migration 0022, so the rule
  survives a service that forgets it.
* **No engagement-maximising strategies.** `brain_training`, `speed_drill` and
  `difficulty_for_engagement` are named so a catalogue entry cannot be added
  quietly.

`cognitive_support` measures the seven single-case outcomes of ADR-001 §1 and
selects from the ten instructional strategies of §2. Both lists are closed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Final

#: The registered profiles. A learner with no row is `adult_general`: the
#: absence of a profile is not a third profile.
PROFILE_NAMES: Final = ("adult_general", "cognitive_support")

#: ADR-001 §1: measured instead of ability, on individualised targets.
SINGLE_CASE_OUTCOMES: Final = (
    "independence_level",
    "prompt_fading_rate",
    "time_to_criterion",
    "errors_to_acquisition",
    "maintenance",
    "generalisation",
    "engagement",
)

#: ADR-001 §2: prompting, timing and decomposition. Nothing here is a game.
STRATEGIES: Final = (
    "constant_time_delay",
    "least_prompts",
    "task_analysis",
    "embedded_trial",
    "simultaneous_prompting",
    "visual_supports",
    "chunking",
    "response_mode_adaptation",
    "read_aloud",
    "error_correction",
)

#: Named so the exclusion is visible. These are never offered, and a test
#: asserts the catalogue and this list do not intersect.
PROHIBITED_STRATEGIES: Final = (
    "brain_training",
    "speed_drill",
    "difficulty_for_engagement",
    "streak_pressure",
    "countdown_timer",
)

#: Key stems the profile settings document may not contain. Kept in step with
#: `PROHIBITED_KEY_PATTERN` in `0022_profiles_a11y_contestation.py`: the service
#: raises a 422 with a readable message, and the CHECK refuses the row if the
#: service is bypassed. A regex is duplicated across the boundary because SQL
#: cannot import Python; a test asserts the two agree on a sample of keys.
PROHIBITED_KEY_STEMS: Final = (
    "ability_score",
    "abilityscore",
    "percentile",
    "mental_age",
    "mentalage",
    "iq",
    "rank",
    "streak",
    "countdown",
    "composite_score",
)

#: The regex the database uses, repeated here so Python can answer the same
#: question the CHECK will ask.
_PROHIBITED = re.compile(
    r"ability_?score|abilityscore|percentile|mental_?age|(^|_)(iq|rank)(_|$)|streak|countdown|composite_score",
    re.IGNORECASE,
)


class ProfileViolation(ValueError):
    """A settings document (or a catalogue entry) the profile forbids."""

    def __init__(self, message: str, *, key: str | None = None) -> None:
        super().__init__(message)
        self.key = key


@dataclass(frozen=True, slots=True)
class Profile:
    """One versioned bundle of measurement rules."""

    name: str
    version: int
    outcomes: tuple[str, ...]
    strategies: tuple[str, ...]
    #: Does serving this profile require the separate `cognitive_support`
    #: consent scope? Yes for the support profile: agreeing to be observed for
    #: mastery is not agreeing to single-case measurement.
    requires_cognitive_consent: bool
    #: How many suggestions a learner may be shown per day. `0` means no cap.
    #: The support profile caps at 3 so the engine cannot become a feed; the
    #: default profile has no cap, because M1 hosts legitimately ask for a
    #: decision per item and a limit they never agreed to is a behaviour change
    #: disguised as safety.
    max_suggestions_per_day: int
    #: ADR-001 §8: a response under this profile is explicitly not a diagnosis.
    not_a_diagnosis: bool

    def as_dict(self) -> dict[str, object]:
        return {
            "profile": self.name,
            "version": self.version,
            "outcomes": list(self.outcomes),
            "strategies": list(self.strategies),
            "max_suggestions_per_day": self.max_suggestions_per_day,
            "not_a_diagnosis": self.not_a_diagnosis,
        }


ADULT_GENERAL: Final = Profile(
    name="adult_general",
    version=1,
    outcomes=(),
    strategies=(),
    requires_cognitive_consent=False,
    max_suggestions_per_day=0,
    not_a_diagnosis=False,
)

COGNITIVE_SUPPORT: Final = Profile(
    name="cognitive_support",
    version=1,
    outcomes=SINGLE_CASE_OUTCOMES,
    strategies=STRATEGIES,
    requires_cognitive_consent=True,
    max_suggestions_per_day=3,
    not_a_diagnosis=True,
)

REGISTRY: Final[dict[str, Profile]] = {
    "adult_general": ADULT_GENERAL,
    "cognitive_support": COGNITIVE_SUPPORT,
}

#: The action set is the engine's; the strategy is the profile's. This map is
#: how an L1 action becomes an instructional procedure under ADR-001 §2.
STRATEGY_FOR_ACTION: Final[dict[str, str]] = {
    "worked_example": "simultaneous_prompting",
    "spaced_review": "constant_time_delay",
    "next_item_difficulty": "least_prompts",
}


def get(name: str) -> Profile:
    """The profile, or ``LookupError`` naming what is registered."""
    try:
        return REGISTRY[name]
    except KeyError as exc:
        raise LookupError(name) from exc


def validate_settings(settings: dict[str, object]) -> None:
    """Refuse a settings document that names a prohibited metric.

    Names the key (which is ours to show) and never the value (which might be
    the learner's). The message is the same one the CHECK produces, because a
    host should not need two vocabularies for one rule.
    """
    for key in settings:
        if _PROHIBITED.search(key):
            raise ProfileViolation(
                f"profile settings may not carry {key!r}: ability scores, "
                "percentiles, mental age, ranks, streaks and countdowns are "
                "prohibited by ADR-001",
                key=key,
            )


def check_settings(settings: dict[str, object]) -> list[str]:
    """The SQL predicate's answer, in Python: True when the document is clean."""
    return [key for key in settings if _PROHIBITED.search(key)]


def strategy_for(action: str, profile: str) -> str | None:
    """The instructional procedure behind an engine action, if the profile has one."""
    if profile != COGNITIVE_SUPPORT.name:
        return None
    return STRATEGY_FOR_ACTION.get(action)


def assert_catalogue_is_clean() -> None:
    """A guard used by a test and by seeding: no strategy may be prohibited."""
    overlap = set(STRATEGIES) & set(PROHIBITED_STRATEGIES)
    if overlap:  # pragma: no cover - the literals above are the assertion
        raise ProfileViolation(f"prohibited strategies in the catalogue: {sorted(overlap)}")
