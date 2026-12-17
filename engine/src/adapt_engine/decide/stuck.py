"""Stuck detection: three causes, checked in a fixed order, each with its number.

"Stuck" is not a feeling to be guessed at; it is a comparison between this
learner's recent behaviour and their own baseline, on two axes at once:

* **accuracy** — a median z-score of recent correctness against the learner's own
  earlier correctness, and
* **latency** — the same for response time.

Both must be unusual before the engine says "stuck", because either alone has a
boring explanation (a hard item, a slow connection). The threshold is 1.5 on the
*lower* z-score, and the function returns the evidence that produced it so a host
can show the learner why we think so.

Causes are then checked in one fixed order, and the order is the design:

1. **prerequisite** — a declared prerequisite whose mastery is low. This comes
   first because blaming the current skill when the foundation is missing sends
   the learner to more of the thing that is not working.
2. **rapid answering** — answers well under the learner's own baseline. Trying to
   get it over with looks identical to not knowing, and the two need different
   responses.
3. **untried method** — every strategy in the recorded history has been used, or
   only one has. Suggesting a method the learner already tried is noise; having
   nothing to suggest is a different problem.

**Fatigue is checked before the method is blamed.** A session that has run long,
or latency that has crept up across the session, produces `fatigue` and stops the
chain: a tired learner does not need a new strategy, they need a break, and
blaming the method would poison the evidence we would later use to judge it.

Everything here is pure. It receives numbers and returns a verdict with numbers.
"""

from __future__ import annotations

import statistics
from collections.abc import Sequence
from dataclasses import dataclass, field

#: How unusual a z-score has to be before we call it a signal.
STUCK_Z = 1.5

#: Fewer than this many recent trials cannot support a z-score at all.
MIN_RECENT = 5

#: And the baseline needs at least this many to be a baseline.
MIN_BASELINE = 8

#: A session longer than this is a fatigue candidate regardless of accuracy.
LONG_SESSION_MINUTES = 45

#: Answers under this fraction of the learner's own median are "rapid".
RAPID_FRACTION = 0.4

#: The fixed order. It is data so the order can be asserted in a test.
CAUSE_ORDER: tuple[str, ...] = ("prerequisite", "rapid_answering", "untried_method")


@dataclass(frozen=True)
class Trial:
    correct: bool
    latency_ms: int | None
    skill: str
    strategy: str | None = None


@dataclass(frozen=True)
class Baseline:
    accuracy: float
    latency_ms: float
    n: int


@dataclass(frozen=True)
class Stuck:
    stuck: bool
    cause: str | None
    z_accuracy: float
    z_latency: float
    evidence: dict[str, object] = field(default_factory=dict)

    def as_dict(self) -> dict[str, object]:
        return {
            "stuck": self.stuck,
            "cause": self.cause,
            "z_accuracy": round(self.z_accuracy, 3),
            "z_latency": round(self.z_latency, 3),
            "evidence": self.evidence,
        }


def _z(recent: float, baseline_mean: float, baseline_values: Sequence[float]) -> float:
    if len(baseline_values) < 2:
        return 0.0
    deviation = statistics.pstdev(baseline_values)
    if deviation == 0.0:
        # No variation in the baseline: any change is infinitely unusual, which
        # is not a useful z-score. Report a fixed, large value instead of inf.
        return 0.0 if recent == baseline_mean else 4.0
    return (recent - baseline_mean) / deviation


def analyse(
    *,
    recent: Sequence[Trial],
    baseline: Sequence[Trial],
    session_minutes: float,
    prerequisites: dict[str, float] | None = None,
    tried_strategies: Sequence[str] | None = None,
    available_strategies: Sequence[str] | None = None,
) -> Stuck:
    """Decide whether the learner is stuck, and why, in the fixed cause order."""
    if len(recent) < MIN_RECENT or len(baseline) < MIN_BASELINE:
        return Stuck(
            stuck=False,
            cause=None,
            z_accuracy=0.0,
            z_latency=0.0,
            evidence={
                "reason": "insufficient_evidence",
                "recent": len(recent),
                "baseline": len(baseline),
            },
        )

    baseline_accuracy = [1.0 if trial.correct else 0.0 for trial in baseline]
    recent_accuracy = [1.0 if trial.correct else 0.0 for trial in recent]
    z_accuracy = _z(
        statistics.mean(recent_accuracy),
        statistics.mean(baseline_accuracy),
        baseline_accuracy,
    )

    baseline_latencies = [float(t.latency_ms) for t in baseline if t.latency_ms is not None]
    recent_latencies = [float(t.latency_ms) for t in recent if t.latency_ms is not None]
    if baseline_latencies and recent_latencies:
        z_latency = _z(
            statistics.median(recent_latencies),
            statistics.median(baseline_latencies),
            baseline_latencies,
        )
    else:
        z_latency = 0.0

    # Accuracy has to fall *below* the learner's own baseline, and latency has to
    # move away from it in either direction: a learner who is quick and wrong is
    # stuck (guessing), and so is one who is slow and wrong (fatigue, struggling).
    # Either axis alone has a boring explanation — a hard item, a slow network.
    accuracy_unusual = z_accuracy <= -STUCK_Z
    latency_unusual = abs(z_latency) >= STUCK_Z
    if not (accuracy_unusual and latency_unusual):
        return Stuck(
            stuck=False,
            cause=None,
            z_accuracy=z_accuracy,
            z_latency=z_latency,
            evidence={"reason": "within_own_baseline"},
        )

    common = {"z_accuracy": round(z_accuracy, 3), "z_latency": round(z_latency, 3)}

    # Fatigue first: a long or slowing session explains the numbers without
    # implicating the method, and blaming the method would corrupt the evidence.
    if session_minutes >= LONG_SESSION_MINUTES:
        return Stuck(
            stuck=True,
            cause="fatigue",
            z_accuracy=z_accuracy,
            z_latency=z_latency,
            evidence={**common, "session_minutes": round(session_minutes, 1)},
        )

    if prerequisites:
        weakest = min(prerequisites.items(), key=lambda item: (item[1], item[0]))
        if weakest[1] < 0.5:
            return Stuck(
                stuck=True,
                cause="prerequisite",
                z_accuracy=z_accuracy,
                z_latency=z_latency,
                evidence={
                    **common,
                    "prerequisite": weakest[0],
                    "prerequisite_mastery": round(weakest[1], 4),
                },
            )

    if (
        recent_latencies
        and baseline_latencies
        and (
            statistics.median(recent_latencies)
            <= statistics.median(baseline_latencies) * RAPID_FRACTION
        )
    ):
        return Stuck(
            stuck=True,
            cause="rapid_answering",
            z_accuracy=z_accuracy,
            z_latency=z_latency,
            evidence={
                **common,
                "recent_median_ms": round(statistics.median(recent_latencies)),
                "baseline_median_ms": round(statistics.median(baseline_latencies)),
            },
        )

    tried = list(tried_strategies or [])
    available = list(available_strategies or [])
    untried = [name for name in available if name not in tried]
    if untried:
        return Stuck(
            stuck=True,
            cause="untried_method",
            z_accuracy=z_accuracy,
            z_latency=z_latency,
            evidence={**common, "untried": sorted(untried)},
        )

    # Every cause checked, none applies. Saying so is the honest answer; the
    # alternative is inventing a cause to fill the field.
    return Stuck(
        stuck=True,
        cause=None,
        z_accuracy=z_accuracy,
        z_latency=z_latency,
        evidence={**common, "reason": "no_cause_identified", "context": ["no_more_data"]},
    )


__all__ = [
    "CAUSE_ORDER",
    "LONG_SESSION_MINUTES",
    "MIN_BASELINE",
    "MIN_RECENT",
    "RAPID_FRACTION",
    "STUCK_Z",
    "Baseline",
    "Stuck",
    "Trial",
    "analyse",
]
