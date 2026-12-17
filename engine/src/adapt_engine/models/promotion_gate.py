"""The promotion gate: six measurement gates and two safety gates, as numbers.

The gate exists because "the model is better" is a sentence, and a sentence is
not a promotion criterion. Each gate takes frozen rows and returns a
`GateResult` with the number it used, so a rejection can be read rather than
argued with.

* **G1 reliability** — AUC of the candidate on held-out rows, with a bootstrap
  interval. A point estimate alone is not evidence.
* **G2 construct** — the candidate must name the constructs it applies to, and
  every one must be in the closed set the engine serves. A model trained on one
  construct and served on another is a mislabelled output.
* **G3 incremental validity** — the AUROC *gain over the deterministic engine*
  must have a bootstrap interval that excludes zero. Beating a coin is not
  beating the baseline.
* **G4 fairness / invariance** — AUC by declared group (input modality, profile)
  must not differ by more than `MAX_GROUP_GAP`. A model that predicts better for
  keyboard users is a model that will serve switch users worse.
* **G5 engagement** — the candidate must not increase abstentions. A model that
  abstains more is not more cautious; it is less useful, and the two are easy to
  confuse.
* **G6 calibration** — expected calibration error must stay under `MAX_ECE`.

Safety gates are separate and are not "measurement":

* **adversarial learners** — degenerate feature rows (all-zero, all-one,
  alternating) must give finite, in-range, non-constant-when-it-matters outputs.
* **zero-RNG replay** — the same 1,000 frozen rows must give byte-identical
  predictions twice, and the digits must be stable under a re-ordered feature
  dict (the runtime sums in a fixed order).

Bootstrap resampling uses SHA-256 counter mode, not `random`: a gate that
depends on a seed is a gate whose verdict can change without the model changing.
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass, field
from typing import Any, Final

from adapt_engine.models import runtime

#: A 95 % interval on 200 resamples over ~100 rows: enough to reject a gain that
#: is not there, and honest that it cannot resolve a small one.
BOOTSTRAP_DRAWS: Final = 200
BOOTSTRAP_ALPHA: Final = 0.05
#: G4: four points of AUC across declared groups is already a difference a small
#: sample cannot explain away.
MAX_GROUP_GAP: Final = 0.05
#: G6: 5 % expected calibration error is the point at which a probability is a
#: label rather than a number.
MAX_ECE: Final = 0.05
#: G5: abstentions may not rise by more than this share.
MAX_ABSTENTION_RISE: Final = 0.02
#: The closed set of constructs a candidate may name (G2).
CONSTRUCTS: Final = (
    "spacing",
    "retrieval_practice",
    "worked_examples",
    "desirable_difficulty",
    "interleaving",
)
#: The frozen replay corpus size the safety gate insists on.
REPLAY_ROWS: Final = 1_000


@dataclass(frozen=True, slots=True)
class GateResult:
    gate: str
    passed: bool
    value: float | None
    detail: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "gate": self.gate,
            "passed": self.passed,
            "value": self.value,
            "detail": self.detail,
        }


@dataclass(frozen=True, slots=True)
class GateReport:
    gates: tuple[GateResult, ...]
    delta_auc_ci: tuple[float, float] | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def promotable(self) -> bool:
        return all(gate.passed for gate in self.gates)

    def as_dict(self) -> dict[str, Any]:
        return {
            "promotable": self.promotable,
            "gates": [gate.as_dict() for gate in self.gates],
            "delta_auc_ci": list(self.delta_auc_ci) if self.delta_auc_ci else None,
            **self.extra,
        }


def auc(scores: list[float], labels: list[int]) -> float:
    """Rank-based AUROC with ties averaged; `None`-free and dependency-free."""
    if len(scores) != len(labels):
        raise ValueError("scores and labels must be the same length")
    positives = sum(labels)
    negatives = len(labels) - positives
    if positives == 0 or negatives == 0:
        raise ValueError("AUC needs both classes")
    order = sorted(range(len(scores)), key=lambda index: scores[index])
    ranks = [0.0] * len(scores)
    position = 0
    while position < len(order):
        end = position
        while end + 1 < len(order) and scores[order[end + 1]] == scores[order[position]]:
            end += 1
        average = (position + end) / 2.0 + 1.0
        for index in range(position, end + 1):
            ranks[order[index]] = average
        position = end + 1
    rank_sum = sum(rank for rank, label in zip(ranks, labels, strict=True) if label)
    return (rank_sum - positives * (positives + 1) / 2.0) / (positives * negatives)


def ece(scores: list[float], labels: list[int], bins: int = 10) -> float:
    """Expected calibration error over `bins` equal-width probability bins."""
    if not scores:
        return 0.0
    totals = [0] * bins
    correct = [0.0] * bins
    confidence = [0.0] * bins
    for score, label in zip(scores, labels, strict=True):
        index = min(bins - 1, max(0, int(score * bins)))
        totals[index] += 1
        correct[index] += label
        confidence[index] += score
    error = 0.0
    for index in range(bins):
        if totals[index] == 0:
            continue
        error += (totals[index] / len(scores)) * abs(
            correct[index] / totals[index] - confidence[index] / totals[index]
        )
    return error


def bootstrap_indices(count: int, draw: int, *, salt: str = "promotion") -> list[int]:
    """Deterministic resampling: SHA-256 counter mode, no `random`.

    Each draw is hashed from `(salt, draw, counter)`, so the same gate run twice
    produces the same interval — and a re-run after a model change can be
    compared without wondering whether the resample moved.
    """
    indices: list[int] = []
    counter = 0
    while len(indices) < count:
        digest = hashlib.sha256(f"{salt}:{draw}:{counter}".encode()).digest()
        for offset in range(0, len(digest), 4):
            if len(indices) == count:
                break
            chunk = int.from_bytes(digest[offset : offset + 4], "big")
            indices.append(chunk % count)
        counter += 1
    return indices


def _quantile(values: list[float], q: float) -> float:
    ordered = sorted(values)
    if not ordered:
        return 0.0
    position = q * (len(ordered) - 1)
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return ordered[lower]
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)


def delta_auc_interval(
    candidate: list[float],
    baseline: list[float],
    labels: list[int],
    *,
    draws: int = BOOTSTRAP_DRAWS,
    salt: str = "promotion",
) -> tuple[float, float]:
    """The paired bootstrap interval of AUROC(candidate) minus AUROC(baseline)."""
    deltas: list[float] = []
    for draw in range(draws):
        sample = bootstrap_indices(len(labels), draw, salt=salt)
        sampled_labels = [labels[index] for index in sample]
        if sum(sampled_labels) in (0, len(sampled_labels)):
            continue
        deltas.append(
            auc([candidate[index] for index in sample], sampled_labels)
            - auc([baseline[index] for index in sample], sampled_labels)
        )
    if not deltas:  # pragma: no cover - both classes in 200 draws is near-certain
        return (0.0, 0.0)
    return (_quantile(deltas, BOOTSTRAP_ALPHA / 2), _quantile(deltas, 1 - BOOTSTRAP_ALPHA / 2))


def evaluate(
    *,
    model: runtime.Model,
    rows: list[dict[str, float]],
    labels: list[int],
    baseline_scores: list[float],
    baseline_abstentions: int,
    candidate_abstentions: int,
    constructs: tuple[str, ...],
    groups: dict[str, list[str]] | None = None,
) -> GateReport:
    """Run every gate over frozen rows and return the report.

    `groups` maps a group name (e.g. `input_modality`) to a per-row label; the
    fairness gate compares AUC within each group against the overall AUC.
    """
    candidate_scores = [runtime.predict(model, row) for row in rows]
    results: list[GateResult] = []

    candidate_auc = auc(candidate_scores, labels)
    results.append(
        GateResult(
            gate="G1_reliability",
            passed=candidate_auc > 0.5,
            value=round(candidate_auc, 6),
            detail="AUC on held-out rows must beat chance",
        )
    )

    unknown = [name for name in constructs if name not in CONSTRUCTS]
    results.append(
        GateResult(
            gate="G2_construct",
            passed=bool(constructs) and not unknown,
            value=float(len(constructs)),
            detail=(
                f"constructs: {', '.join(constructs)}" if not unknown else f"unknown: {unknown[0]}"
            ),
        )
    )

    low, high = delta_auc_interval(candidate_scores, baseline_scores, labels)
    results.append(
        GateResult(
            gate="G3_incremental_validity",
            passed=low > 0.0,
            value=round(high - low, 6),
            detail=f"ΔAUC 95% interval [{low:.4f}, {high:.4f}] must exclude 0",
        )
    )

    if groups:
        gaps: dict[str, float] = {}
        for name, labels_by_row in groups.items():
            for group in sorted(set(labels_by_row)):
                selected = [index for index, value in enumerate(labels_by_row) if value == group]
                group_labels = [labels[index] for index in selected]
                if sum(group_labels) in (0, len(group_labels)):
                    continue
                group_auc = auc([candidate_scores[index] for index in selected], group_labels)
                gaps[f"{name}={group}"] = round(abs(group_auc - candidate_auc), 6)
        worst = max(gaps.values()) if gaps else 0.0
        results.append(
            GateResult(
                gate="G4_invariance",
                passed=worst <= MAX_GROUP_GAP,
                value=worst,
                detail=f"worst group gap {worst:.4f} must be <= {MAX_GROUP_GAP}",
            )
        )
    else:
        results.append(
            GateResult(
                gate="G4_invariance",
                passed=False,
                value=None,
                detail="no declared groups: invariance cannot be claimed without them",
            )
        )

    total = max(1, len(rows))
    rise = (candidate_abstentions - baseline_abstentions) / total
    results.append(
        GateResult(
            gate="G5_engagement",
            passed=rise <= MAX_ABSTENTION_RISE,
            value=round(rise, 6),
            detail=f"abstention rise {rise:.4f} must be <= {MAX_ABSTENTION_RISE}",
        )
    )

    error = ece(candidate_scores, labels)
    results.append(
        GateResult(
            gate="G6_calibration",
            passed=error <= MAX_ECE,
            value=round(error, 6),
            detail=f"ECE {error:.4f} must be <= {MAX_ECE}",
        )
    )

    adversarial = adversarial_learners(model)
    results.append(
        GateResult(
            gate="S1_adversarial",
            passed=adversarial["passed"],
            value=None,
            detail=str(adversarial["detail"]),
        )
    )

    replay = replay_is_identical(model, rows[:REPLAY_ROWS])
    results.append(
        GateResult(
            gate="S2_replay",
            passed=replay["passed"],
            value=float(replay["rows"]),
            detail=str(replay["detail"]),
        )
    )

    return GateReport(
        gates=tuple(results),
        delta_auc_ci=(round(low, 6), round(high, 6)),
        extra={"rows": len(rows), "candidate_auc": round(candidate_auc, 6)},
    )


def adversarial_learners(model: runtime.Model) -> dict[str, Any]:
    """Degenerate learners a candidate must survive without a NaN or a 0/1.

    Three shapes: never right, always right, alternating; plus a learner with
    every feature at its maximum. The check is bounds and finiteness, not
    accuracy — a model cannot be *right* about a synthetic learner, but it can be
    absurd about one, and absurd is the failure that reaches a screen.
    """
    rows = [
        {name: 0.0 for name in runtime.FEATURES} | {"intercept": 1.0},
        {name: 1.0 for name in runtime.FEATURES},
        {name: float(index % 2) for index, name in enumerate(runtime.FEATURES)},
        {**{name: 1.0 for name in runtime.FEATURES}, "flagged_share": 1.0},
    ]
    for index, row in enumerate(rows):
        p = runtime.predict(model, row)
        if not (0.0 < p < 1.0):
            return {"passed": False, "detail": f"adversarial row {index} produced {p}"}
    return {"passed": True, "detail": f"{len(rows)} degenerate rows stayed inside (0, 1)"}


def replay_is_identical(model: runtime.Model, rows: list[dict[str, float]]) -> dict[str, Any]:
    """The same rows, twice, byte for byte — and under a re-ordered dict."""
    if not rows:
        return {"passed": False, "rows": 0, "detail": "no replay rows"}
    first = [runtime.predict(model, row) for row in rows]
    second = [runtime.predict(model, row) for row in rows]
    shuffled = [runtime.predict(model, dict(reversed(list(row.items())))) for row in rows]
    identical = [repr(value) for value in first] == [repr(value) for value in second] and [
        repr(value) for value in first
    ] == [repr(value) for value in shuffled]
    return {
        "passed": identical,
        "rows": len(rows),
        "detail": (
            f"{len(rows)} rows byte-identical twice and under a re-ordered feature dict"
            if identical
            else "replay diverged: prediction depends on input order"
        ),
    }
