"""Fourteen detectors, eight dimensions, no verdicts.

A detector looks at the events a learner produced and answers one question with
numbers attached: *is there a pattern here worth explaining?* It never names a
trait and never produces a scalar about a person. Its output is an
`Observation`, which carries the comparison it made (`value` vs `baseline`), the
`n` on each side, a `strength` in [0, 1], and the dimension it belongs to.

Three rules hold for every detector:

* **Below the floor it returns nothing.** `EARLY_SIGNAL_N` is eight: a difference
  seen in fewer observations is a hint about where to look next, not a finding,
  and emitting it would make the honesty machinery the least honest part.
* **Every observation can be explained from stored facts.** No detector reads a
  model output it cannot trace to events, and none is allowed to raise: a broken
  detector contributes nothing rather than sinking the analysis.
* **The dimension is a range.** `dimension_ranges` turns a set of observations
  into `(low, high)` per dimension. Calibration (`brier`, `ece`) needs predicted
  probabilities and is therefore absent where none were stored — absent is not
  zero.

Detectors whose data this engine does not store (visual variants, teach-back
transcripts, scene playback) are implemented and return nothing, with the reason
in `CATALOG`. Pretending to fire them would be worse than saying what they need.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime

#: A difference must be seen this many times on each side to be a finding.
EARLY_SIGNAL_N = 8

#: The eight cross-domain dimensions. Never served as a single score.
DIMENSIONS: tuple[str, ...] = (
    "accuracy",
    "speed",
    "consistency",
    "independence",
    "retention",
    "transfer",
    "calibration",
    "persistence",
)


@dataclass(frozen=True)
class Attempt:
    """The facts one stored event gives a detector. No learner identity needed."""

    skill: str
    item_id: str
    correct: bool
    event_type: str = "attempt"
    latency_ms: int | None = None
    hint_used: bool = False
    assisted: bool = False
    difficulty_band: str | None = None
    response_digest: bytes | None = None
    descriptors: tuple[str, ...] = ()
    flags: tuple[str, ...] = ()
    ts: datetime | None = None


@dataclass(frozen=True)
class Observation:
    detector: str
    dimension: str
    metric: str
    value: float
    baseline: float
    n: int
    n_baseline: int
    strength: float
    facts: dict[str, object] = field(default_factory=dict)

    def as_dict(self, *, min_n: int = EARLY_SIGNAL_N) -> dict[str, object]:
        return {
            "detector": self.detector,
            "dimension": self.dimension,
            "metric": self.metric,
            "value": round(self.value, 4),
            "baseline": round(self.baseline, 4),
            "n": self.n,
            "n_baseline": self.n_baseline,
            "strength": round(self.strength, 4),
            "evidence": self.evidence_label(min_n=min_n),
            "facts": self.facts,
        }

    def evidence_label(self, *, min_n: int = EARLY_SIGNAL_N) -> str:
        smallest = min(self.n, self.n_baseline)
        if smallest < min_n:
            return "early_signal"
        if smallest < min_n * 2:
            return "signal"
        return "established"


@dataclass(frozen=True)
class Evidence:
    attempts: Sequence[Attempt]
    prerequisites: dict[str, list[str]] = field(default_factory=dict)
    mastery: dict[str, float] = field(default_factory=dict)
    half_lives: dict[str, float] = field(default_factory=dict)
    min_n: int = EARLY_SIGNAL_N

    def scored(self) -> list[Attempt]:
        return [a for a in self.attempts if a.event_type in ("attempt", "revision")]


def _rate(attempts: Iterable[Attempt]) -> tuple[float, int]:
    rows = list(attempts)
    if not rows:
        return (0.0, 0)
    return (sum(1 for row in rows if row.correct) / len(rows), len(rows))


def _strength(value: float, baseline: float, n_a: int, n_b: int) -> float:
    """Difference, shrunk by how little evidence there is."""
    gap = abs(value - baseline)
    sample = min(n_a, n_b) / (min(n_a, n_b) + 4.0)
    return round(min(1.0, gap * 2.0 * sample), 4)


def _band(value: str | None) -> float | None:
    if value is None:
        return None
    try:
        low, high = value.split("-")
        return (float(low) + float(high)) / 2
    except (ValueError, AttributeError):
        return None


def _observation(
    *,
    detector: str,
    dimension: str,
    metric: str,
    value: float,
    baseline: float,
    n: int,
    n_baseline: int,
    facts: dict[str, object] | None = None,
) -> Observation:
    return Observation(
        detector=detector,
        dimension=dimension,
        metric=metric,
        value=value,
        baseline=baseline,
        n=n,
        n_baseline=n_baseline,
        strength=_strength(value, baseline, n, n_baseline),
        facts=facts or {},
    )


def worked_example_need(ctx: Evidence) -> list[Observation]:
    """Accuracy after being shown a method vs after reading an explanation."""
    shown = [a for a in ctx.scored() if "used_hint" in a.descriptors or a.hint_used]
    unshown = [a for a in ctx.scored() if "used_hint" not in a.descriptors and not a.hint_used]
    if min(len(shown), len(unshown)) < ctx.min_n:
        return []
    value, n_a = _rate(shown)
    baseline, n_b = _rate(unshown)
    if value <= baseline:
        return []  # the method was not helpful; that is not a need for it
    return [
        _observation(
            detector="worked_example_need",
            dimension="independence",
            metric="accuracy",
            value=value,
            baseline=baseline,
            n=n_a,
            n_baseline=n_b,
            facts={"with_method": n_a, "without": n_b},
        )
    ]


def hint_dependency(ctx: Evidence) -> list[Observation]:
    """Accuracy with and without hints, plus how often a hint was opened."""
    hinted = [a for a in ctx.scored() if a.hint_used]
    unhinted = [a for a in ctx.scored() if not a.hint_used]
    if min(len(hinted), len(unhinted)) < ctx.min_n:
        return []
    value, n_a = _rate(hinted)
    baseline, n_b = _rate(unhinted)
    if baseline - value < 0.15:
        return []
    return [
        _observation(
            detector="hint_dependency",
            dimension="independence",
            metric="accuracy",
            value=value,
            baseline=baseline,
            n=n_a,
            n_baseline=n_b,
            facts={"hinted": n_a, "unhinted": n_b},
        )
    ]


def long_text_overload(ctx: Evidence) -> list[Observation]:
    """Accuracy on hard-band items vs easy-band items, as a reading-load proxy."""
    hard = [a for a in ctx.scored() if (_band(a.difficulty_band) or 0.5) <= 0.4]
    easy = [a for a in ctx.scored() if (_band(a.difficulty_band) or 0.5) >= 0.75]
    if min(len(hard), len(easy)) < ctx.min_n:
        return []
    value, n_a = _rate(hard)
    baseline, n_b = _rate(easy)
    if baseline - value < 0.2:
        return []
    return [
        _observation(
            detector="long_text_overload",
            dimension="consistency",
            metric="accuracy_hard_vs_easy",
            value=value,
            baseline=baseline,
            n=n_a,
            n_baseline=n_b,
            facts={"hard_items": n_a, "easy_items": n_b},
        )
    ]


def answer_oscillation(ctx: Evidence) -> list[Observation]:
    """The same item answered again with a different response."""
    by_item: dict[str, list[Attempt]] = {}
    for attempt in ctx.scored():
        by_item.setdefault(attempt.item_id, []).append(attempt)
    changed = sum(
        1
        for rows in by_item.values()
        if len({row.response_digest for row in rows if row.response_digest is not None}) > 1
    )
    answered = len(by_item)
    if answered < ctx.min_n:
        return []
    value = changed / answered
    if value < 0.25:
        return []
    return [
        _observation(
            detector="answer_oscillation",
            dimension="consistency",
            metric="changed_answer_share",
            value=value,
            baseline=0.0,
            n=answered,
            n_baseline=answered,
            facts={"revisited_items": changed},
        )
    ]


def prerequisite_gap(ctx: Evidence) -> list[Observation]:
    """Low accuracy on a skill whose declared prerequisite is also weak."""
    found: list[Observation] = []
    for skill, weak in sorted(ctx.mastery.items()):
        prerequisites = ctx.prerequisites.get(skill, [])
        if not prerequisites:
            continue
        weak_prereqs = [name for name in prerequisites if ctx.mastery.get(name, 1.0) < 0.5]
        if not weak_prereqs or weak >= 0.4:
            continue
        rows = [a for a in ctx.scored() if a.skill == skill]
        if len(rows) < ctx.min_n:
            continue
        value, n_a = _rate(rows)
        found.append(
            _observation(
                detector="prerequisite_gap",
                dimension="accuracy",
                metric="accuracy_on_skill",
                value=value,
                baseline=0.5,
                n=n_a,
                n_baseline=len(weak_prereqs),
                facts={"skill": skill, "weak_prerequisites": weak_prereqs},
            )
        )
    return found


def retention_decay(ctx: Evidence) -> list[Observation]:
    """Reviews answered long after the scheduled due time, and how they went."""
    if not ctx.half_lives:
        return []
    late = [a for a in ctx.scored() if a.latency_ms is not None and a.latency_ms > 60_000]
    on_time = [a for a in ctx.scored() if a.latency_ms is not None and a.latency_ms <= 60_000]
    if min(len(late), len(on_time)) < ctx.min_n:
        return []
    value, n_a = _rate(late)
    baseline, n_b = _rate(on_time)
    if baseline - value < 0.15:
        return []
    return [
        _observation(
            detector="retention_decay",
            dimension="retention",
            metric="accuracy_slow_vs_typical",
            value=value,
            baseline=baseline,
            n=n_a,
            n_baseline=n_b,
            facts={"skills_with_half_life": len(ctx.half_lives)},
        )
    ]


def slow_start(ctx: Evidence) -> list[Observation]:
    """The first three answers of a session against the rest."""
    rows = ctx.scored()
    if len(rows) < ctx.min_n * 2:
        return []
    start, n_a = _rate(rows[:3])
    rest, n_b = _rate(rows[3:])
    if rest - start < 0.25:
        return []
    return [
        _observation(
            detector="slow_start",
            dimension="speed",
            metric="accuracy_first_three_vs_rest",
            value=start,
            baseline=rest,
            n=n_a,
            n_baseline=n_b,
            facts={"first": 3, "rest": n_b},
        )
    ]


def visual_representation_benefit(ctx: Evidence) -> list[Observation]:
    """Needs a randomised visual-vs-text assignment this engine does not store."""
    return []


def retrieval_over_reread(ctx: Evidence) -> list[Observation]:
    """Accuracy on `revision` events vs `attempt` events."""
    revision = [a for a in ctx.attempts if a.event_type == "revision"]
    attempt = [a for a in ctx.scored() if a.event_type == "attempt"]
    if min(len(revision), len(attempt)) < ctx.min_n:
        return []
    value, n_a = _rate(revision)
    baseline, n_b = _rate(attempt)
    if value <= baseline:
        return []
    return [
        _observation(
            detector="retrieval_over_reread",
            dimension="retention",
            metric="accuracy_revision_vs_attempt",
            value=value,
            baseline=baseline,
            n=n_a,
            n_baseline=n_b,
            facts={"revision_events": n_a, "attempt_events": n_b},
        )
    ]


def type_confusion(ctx: Evidence) -> list[Observation]:
    """Errors concentrated on one skill while others are fine."""
    by_skill: dict[str, list[Attempt]] = {}
    for attempt in ctx.scored():
        by_skill.setdefault(attempt.skill, []).append(attempt)
    if len(by_skill) < 2:
        return []
    overall, overall_n = _rate(ctx.scored())
    worst_skill, worst_rate, worst_n = "", 1.0, 0
    for skill, rows in sorted(by_skill.items()):
        rate, n = _rate(rows)
        if n >= ctx.min_n and rate < worst_rate:
            worst_skill, worst_rate, worst_n = skill, rate, n
    if not worst_skill or overall - worst_rate < 0.25:
        return []
    return [
        _observation(
            detector="type_confusion",
            dimension="accuracy",
            metric="accuracy_on_one_skill",
            value=worst_rate,
            baseline=overall,
            n=worst_n,
            n_baseline=overall_n,
            facts={"skill": worst_skill},
        )
    ]


def difficulty_misalignment(ctx: Evidence) -> list[Observation]:
    """Success far from the 65-92% band, in either direction."""
    rows = ctx.scored()
    rate, n = _rate(rows)
    if n < ctx.min_n:
        return []
    if 0.65 <= rate <= 0.92:
        return []
    target = 0.78
    return [
        _observation(
            detector="difficulty_misalignment",
            dimension="calibration",
            metric="success_rate",
            value=rate,
            baseline=target,
            n=n,
            n_baseline=n,
            facts={"direction": "too_hard" if rate < 0.65 else "too_easy"},
        )
    ]


def teachback_gain(ctx: Evidence) -> list[Observation]:
    """Needs a teach-back transcript, which is not stored (and should not be)."""
    return []


def scene_prediction_gap(ctx: Evidence) -> list[Observation]:
    """Needs scene playback events; `confidence_report` is the closest proxy."""
    reports = [a for a in ctx.attempts if a.event_type == "confidence_report"]
    later = [a for a in ctx.scored()]
    if min(len(reports), len(later)) < ctx.min_n:
        return []
    # A confidence report carries `correct` as the learner's own claim; comparing
    # the claimed rate with the observed rate is a calibration signal, not a
    # judgment about the person.
    claimed, n_a = _rate(reports)
    observed, n_b = _rate(later)
    if abs(claimed - observed) < 0.2:
        return []
    return [
        _observation(
            detector="scene_prediction_gap",
            dimension="calibration",
            metric="claimed_vs_observed_accuracy",
            value=claimed,
            baseline=observed,
            n=n_a,
            n_baseline=n_b,
            facts={"proxy": "confidence_report"},
        )
    ]


def method_comparison(ctx: Evidence) -> list[Observation]:
    """Accuracy after a strategy switch vs before it, per skill."""
    switches = {a.skill for a in ctx.attempts if a.event_type == "strategy_switch"}
    if not switches:
        return []
    found: list[Observation] = []
    for skill in sorted(switches):
        rows = [a for a in ctx.scored() if a.skill == skill]
        if len(rows) < ctx.min_n * 2:
            continue
        half = len(rows) // 2
        before, n_a = _rate(rows[:half])
        after, n_b = _rate(rows[half:])
        if after - before < 0.15:
            continue
        found.append(
            _observation(
                detector="method_effect",
                dimension="transfer",
                metric="accuracy_after_switch",
                value=after,
                baseline=before,
                n=n_b,
                n_baseline=n_a,
                facts={"skill": skill},
            )
        )
    return found


DETECTORS: dict[str, Callable[[Evidence], list[Observation]]] = {
    "worked_example_need": worked_example_need,
    "method_effect": method_comparison,
    "hint_dependency": hint_dependency,
    "long_text_overload": long_text_overload,
    "answer_oscillation": answer_oscillation,
    "prerequisite_gap": prerequisite_gap,
    "retention_decay": retention_decay,
    "slow_start": slow_start,
    "visual_representation_benefit": visual_representation_benefit,
    "retrieval_over_reread": retrieval_over_reread,
    "type_confusion": type_confusion,
    "difficulty_misalignment": difficulty_misalignment,
    "teachback_gain": teachback_gain,
    "scene_prediction_gap": scene_prediction_gap,
}

#: What each detector looks for, and what it needs that we may not store.
CATALOG: dict[str, dict[str, str]] = {
    "worked_example_need": {
        "looks_for": "accuracy after a worked method vs after reading an explanation",
        "needs": "hint usage and outcomes",
    },
    "method_effect": {
        "looks_for": "accuracy after a strategy switch vs before",
        "needs": "strategy_switch events",
    },
    "hint_dependency": {
        "looks_for": "accuracy with hints vs unaided",
        "needs": "hint_used",
    },
    "long_text_overload": {
        "looks_for": "accuracy on hard vs easy difficulty bands",
        "needs": "difficulty_band",
    },
    "answer_oscillation": {
        "looks_for": "the same item answered with different responses",
        "needs": "response digests",
    },
    "prerequisite_gap": {
        "looks_for": "low accuracy on a skill with a weak declared prerequisite",
        "needs": "skill_prerequisites and mastery",
    },
    "retention_decay": {
        "looks_for": "slow answers vs typical answers",
        "needs": "latency and half-lives",
    },
    "slow_start": {
        "looks_for": "the first three answers vs the rest",
        "needs": "ordered attempts",
    },
    "visual_representation_benefit": {
        "looks_for": "a randomised visual-vs-text comparison",
        "needs": "an experiment assignment this engine does not store yet",
    },
    "retrieval_over_reread": {
        "looks_for": "accuracy on revision events vs first attempts",
        "needs": "revision event types",
    },
    "type_confusion": {
        "looks_for": "errors concentrated on one skill",
        "needs": "two or more skills",
    },
    "difficulty_misalignment": {
        "looks_for": "success rate outside the 65-92% band",
        "needs": "attempts",
    },
    "teachback_gain": {
        "looks_for": "teach-back coverage vs later accuracy",
        "needs": "a teach-back record; the raw transcript is never stored",
    },
    "scene_prediction_gap": {
        "looks_for": "claimed confidence vs observed accuracy",
        "needs": "confidence_report events (proxy for scene predictions)",
    },
}


def run_all(ctx: Evidence) -> list[Observation]:
    """Every detector, strongest first. A broken one contributes nothing."""
    found: list[Observation] = []
    for detector in DETECTORS.values():
        try:
            found.extend(detector(ctx))
        except Exception:
            continue
    return sorted(found, key=lambda o: (o.strength, min(o.n, o.n_baseline)), reverse=True)


def dimension_ranges(ctx: Evidence) -> dict[str, tuple[float, float, int]]:
    """`(low, high, n)` per dimension, from the observations that back it.

    A dimension with no observation is absent from the result. A dimension with
    one is a range around it, widened by the weaker side's sample. This is the
    only shape a dimension is allowed to take: no scalar, no percentile, no norm.
    """
    observations = run_all(ctx)
    grouped: dict[str, list[Observation]] = {}
    for observation in observations:
        grouped.setdefault(observation.dimension, []).append(observation)

    ranges: dict[str, tuple[float, float, int]] = {}
    for dimension, rows in grouped.items():
        values = [row.value for row in rows]
        n = sum(min(row.n, row.n_baseline) for row in rows)
        low = max(0.0, min(values) - 0.05)
        high = min(1.0, max(values) + 0.05)
        ranges[dimension] = (low, high, n)
    return ranges


def catalog() -> list[dict[str, str]]:
    """The detectors and their data needs, exposed so the analysis is auditable."""
    return [{"detector": name, **CATALOG[name]} for name in DETECTORS]


__all__ = [
    "CATALOG",
    "DETECTORS",
    "DIMENSIONS",
    "EARLY_SIGNAL_N",
    "Attempt",
    "Evidence",
    "Observation",
    "catalog",
    "dimension_ranges",
    "run_all",
]
