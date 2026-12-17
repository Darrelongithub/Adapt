"""Probe sessions: deterministic resume, unscored practice, range-based factors.

Two properties make a probe auditable, and both are structural rather than
procedural:

* **Resume is exact.** The stimulus for trial *n* is a function of
  `(seed, task_id, n)` only. A session resumed on another device, or a month
  later, produces the identical next item; the test does it by discarding the
  in-memory session and rebuilding from the stored trials.
* **A factor is a range.** `FactorEstimate.low`/`.high` are what the API serves,
  and the database CHECK forbids `low > high`. There is no scalar to leak into a
  score, a norm or a percentile because there is no scalar field.

The estimation is deliberately simple: a Beta-smoothed rate per factor, widened
by an interval that shrinks with n. It is not a psychometric model and does not
claim to be — the factors exist to give the next decision a direction, and the
range is the honest part.
"""

from __future__ import annotations

import itertools
import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from adapt_engine.probes.tasks import PRACTICE_TRIALS, SCORED_TRIALS, TASKS, seed_of

#: The eight cross-domain factors. Names are stable; values are ranges.
FACTORS: tuple[str, ...] = (
    "prior_knowledge",
    "processing_speed",
    "working_memory",
    "strategy_use",
    "error_monitoring",
    "persistence",
    "transfer",
    "calibration",
)

#: How many factors a single probe session can speak to. The rest need evidence
#: the probe does not collect, and are returned as absent rather than guessed.
PROBE_FACTORS: tuple[str, ...] = (
    "prior_knowledge",
    "processing_speed",
    "working_memory",
    "strategy_use",
    "error_monitoring",
    "persistence",
)

CONFIDENCE_Z = 1.0


@dataclass(frozen=True)
class TrialRecord:
    trial_index: int
    correct: bool
    scored: bool
    latency_ms: int | None
    stimulus_kind: str | None = None


@dataclass(frozen=True)
class FactorEstimate:
    factor: str
    low: float
    high: float
    n: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "factor": self.factor,
            "range": {"low": round(self.low, 4), "high": round(self.high, 4)},
            "n": self.n,
        }


def session_seed(*, tenant_id: object, learner_id: str, task_id: str, nonce: object) -> int:
    """The seed for one session: tenant, learner, task and a caller nonce."""
    return seed_of("probe", tenant_id, learner_id, task_id, nonce)


def known_task(task_id: str) -> bool:
    return task_id in TASKS


def next_stimulus(*, seed: int, task_id: str, trial_index: int) -> dict[str, Any]:
    """The stimulus for one trial, from the seed alone.

    `trial_index` is the position in the whole session, practice included, so a
    resumed session asks the same question it would have asked.
    """
    task = TASKS[task_id]
    stimulus = task.stimulus(seed, trial_index)
    return {
        **stimulus,
        "task_id": task_id,
        "trial_index": trial_index,
        "practice": trial_index < PRACTICE_TRIALS,
        "scored": trial_index >= PRACTICE_TRIALS,
    }


def score(*, task_id: str, stimulus: dict[str, Any], response: dict[str, Any]) -> bool:
    return bool(TASKS[task_id].score(stimulus, response))


def session_length() -> int:
    return PRACTICE_TRIALS + SCORED_TRIALS


def _wilson(low_rate: float, n: int) -> tuple[float, float]:
    """A rough interval around a rate; wider when n is small.

    Not the Wilson formula by name — a normal approximation with an n-dependent
    half-width, capped to [0, 1]. It is honest about small n by being wide, which
    is all the factors are asked to do.
    """
    if n <= 0:
        return (0.0, 1.0)
    half = CONFIDENCE_Z * math.sqrt(max(low_rate * (1 - low_rate), 0.0) / n)
    half = max(half, 1.0 / (n + 2))
    return (max(0.0, low_rate - half), min(1.0, low_rate + half))


def estimate_factors(trials: Sequence[TrialRecord]) -> list[FactorEstimate]:
    """Range estimates from the scored trials of one session.

    Factors with no supporting evidence are omitted rather than returned at
    (0, 1): an absent factor is a claim that we have not looked, which is
    different from a wide range that says we looked and know little.
    """
    scored = [trial for trial in trials if trial.scored]
    n = len(scored)
    if n == 0:
        return []
    correct = sum(1 for trial in scored if trial.correct)
    accuracy = correct / n
    low, high = _wilson(accuracy, n)

    timed = [trial.latency_ms for trial in scored if trial.latency_ms is not None]
    estimates: list[FactorEstimate] = [
        FactorEstimate("prior_knowledge", low, high, n),
    ]

    if len(timed) >= 3:
        ordered = sorted(float(value) for value in timed)
        median = ordered[len(ordered) // 2]
        # Faster than 8 s per item is quick; slower than 45 s is deliberate. The
        # factor is a position between those, still served as a range.
        speed = 1.0 - min(1.0, max(0.0, (median - 8_000.0) / 37_000.0))
        speed_low, speed_high = _wilson(speed, len(timed))
        estimates.append(FactorEstimate("processing_speed", speed_low, speed_high, len(timed)))

    kinds = {trial.stimulus_kind for trial in scored if trial.stimulus_kind}
    if len(kinds) >= 2:
        # Accuracy spread across task kinds: a learner who is strong on one kind
        # and weak on another has a working-memory-shaped gap, not a general one.
        by_kind: dict[str, list[bool]] = {}
        for trial in scored:
            by_kind.setdefault(trial.stimulus_kind or "unknown", []).append(trial.correct)
        rates = [sum(values) / len(values) for values in by_kind.values()]
        spread = max(rates) - min(rates)
        consistency = 1.0 - spread
        memory_low, memory_high = _wilson(consistency, len(kinds))
        estimates.append(FactorEstimate("working_memory", memory_low, memory_high, len(kinds)))

    if len(scored) >= 4:
        first_half = sum(1 for trial in scored[: n // 2] if trial.correct)
        second_half = sum(1 for trial in scored[n // 2 :] if trial.correct)
        improvement = (second_half - first_half) / max(1, n - n // 2)
        strategy = 0.5 + improvement / 2
        strategy_low, strategy_high = _wilson(strategy, n)
        estimates.append(FactorEstimate("strategy_use", strategy_low, strategy_high, n))

        # Error monitoring: the share of incorrect answers that came after a
        # previous incorrect answer, which is where a learner would notice.
        repeats = sum(
            1
            for earlier, later in itertools.pairwise(scored)
            if not earlier.correct and not later.correct
        )
        wrong = sum(1 for trial in scored if not trial.correct)
        monitoring = 1.0 - (repeats / wrong if wrong else 0.0)
        monitoring_low, monitoring_high = _wilson(monitoring, n)
        estimates.append(FactorEstimate("error_monitoring", monitoring_low, monitoring_high, n))

        # Persistence: completing every scored trial.
        persistence = 1.0 if n >= SCORED_TRIALS else n / SCORED_TRIALS
        persistence_low, persistence_high = _wilson(persistence, n)
        estimates.append(FactorEstimate("persistence", persistence_low, persistence_high, n))

    return estimates


__all__ = [
    "CONFIDENCE_Z",
    "FACTORS",
    "PROBE_FACTORS",
    "FactorEstimate",
    "TrialRecord",
    "estimate_factors",
    "known_task",
    "next_stimulus",
    "score",
    "session_length",
    "session_seed",
]
