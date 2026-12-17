"""Retrieval strength: half-life regression, without a numerical dependency.

The model is v1's, ported and made dependency-free. `log2(h) = w · f(x)`; a
review that survived a lag of `L` hours labels the half-life at `1.5L`, a lapse
labels it at `0.5L`; the fit is ridge regression toward a prior mean, so three
reviews produce a believable interval rather than an extrapolation.

Why no NumPy: a six-parameter normal-equation solve is twenty lines of Gaussian
elimination, and a frozen-input replay has to be byte-identical. NumPy's result
can differ in the last bits across builds and BLAS kernels, which would make
"replay produces the same decision" a claim about the machine rather than about
the code. A pure-Python solve with a fixed pivot order is deterministic by
construction.

Everything here is pure: no database, no clock, no RNG. Times arrive as
arguments.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta

#: Prior mean, PGLR-ish, and the ridge target when there is little data.
DEFAULT_WEIGHTS: tuple[float, ...] = (0.916, 0.218, 0.495, -0.257, 0.284, 0.15)

FEATURE_NAMES: tuple[str, ...] = (
    "intercept",
    "log1p_reps",
    "log2_lag_prev",
    "difficulty",
    "recent_success",
    "self_explain",
)

MIN_HALF_LIFE_H = 0.25
MAX_HALF_LIFE_H = 9600.0

#: One review only bounds the half-life; these are the point labels the fit uses.
HIT_LABEL_FACTOR = 1.5
LAPSE_LABEL_FACTOR = 0.5


def features(
    *,
    reps: int,
    prev_lag_hours: float,
    difficulty: float,
    recent_success: float,
    self_explain: float = 0.0,
) -> tuple[float, ...]:
    return (
        1.0,
        math.log1p(max(0, reps)),
        math.log2(max(0.02, prev_lag_hours) + 1.0),
        min(1.0, max(0.0, float(difficulty))),
        min(1.0, max(0.0, float(recent_success))),
        min(1.0, max(0.0, float(self_explain))),
    )


def expected_recall(half_life_hours: float, lag_hours: float) -> float:
    h = max(MIN_HALF_LIFE_H, float(half_life_hours))
    return float(2.0 ** (-max(0.0, lag_hours) / h))


def lag_for_target(half_life_hours: float, target: float = 0.85) -> float:
    """Hours until expected recall decays to `target` (`d_target = h·log2(1/p)`)."""
    t = min(0.999, max(0.05, target))
    return max(0.05, float(half_life_hours) * math.log2(1.0 / t))


def label_half_life(lag_hours: float, recalled: bool) -> float:
    lag = max(MIN_HALF_LIFE_H, float(lag_hours))
    factor = HIT_LABEL_FACTOR if recalled else LAPSE_LABEL_FACTOR
    return max(MIN_HALF_LIFE_H, factor * lag)


def _solve(matrix: list[list[float]], rhs: list[float]) -> list[float]:
    """Gaussian elimination with partial pivoting, fixed tie-breaking.

    Deterministic: at each column the largest-magnitude row is chosen, and on a
    tie the *lower* index wins (`>` not `>=`). A singular matrix returns the
    zero correction, which leaves the prior in place — the honest answer when
    the design matrix cannot identify six weights.
    """
    n = len(rhs)
    a = [[*row[:], rhs[index]] for index, row in enumerate(matrix)]
    for col in range(n):
        pivot = col
        best = abs(a[col][col])
        for row in range(col + 1, n):
            if abs(a[row][col]) > best:
                best = abs(a[row][col])
                pivot = row
        if best < 1e-12:
            return [0.0] * n
        if pivot != col:
            a[col], a[pivot] = a[pivot], a[col]
        divisor = a[col][col]
        for row in range(col + 1, n):
            factor = a[row][col] / divisor
            if factor == 0.0:
                continue
            for k in range(col, n + 1):
                a[row][k] -= factor * a[col][k]
    solution = [0.0] * n
    for row in range(n - 1, -1, -1):
        total = a[row][n]
        for k in range(row + 1, n):
            total -= a[row][k] * solution[k]
        solution[row] = total / a[row][row]
    return solution


def _dot(left: Sequence[float], right: Sequence[float]) -> float:
    return sum(a * b for a, b in zip(left, right, strict=True))


@dataclass(frozen=True)
class HalfLifeModel:
    """Ridge fit over review outcomes, shrunk toward `DEFAULT_WEIGHTS`."""

    weights: tuple[float, ...] = DEFAULT_WEIGHTS
    n: int = 0
    lam: float = 1.0
    rmse_log2: float | None = None

    def predict_hours(self, feature_row: Sequence[float]) -> float:
        predicted = 2.0 ** _dot(self.weights, feature_row)
        return min(MAX_HALF_LIFE_H, max(MIN_HALF_LIFE_H, predicted))

    def as_dict(self) -> dict[str, object]:
        return {
            "weights": [round(float(weight), 6) for weight in self.weights],
            "feature_names": list(FEATURE_NAMES),
            "n": self.n,
            "rmse_log2": round(self.rmse_log2, 6) if self.rmse_log2 is not None else None,
            "lam": self.lam,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, object]) -> HalfLifeModel:
        stored = raw.get("weights")
        weights = (
            tuple(float(value) for value in stored)
            if isinstance(stored, list | tuple) and len(stored) == len(DEFAULT_WEIGHTS)
            else DEFAULT_WEIGHTS
        )
        raw_n = raw.get("n", 0)
        raw_lam = raw.get("lam", 1.0)
        rmse = raw.get("rmse_log2")
        return cls(
            weights=weights,
            n=int(raw_n) if isinstance(raw_n, int | float | str) else 0,
            lam=float(raw_lam) if isinstance(raw_lam, int | float | str) else 1.0,
            rmse_log2=float(rmse) if isinstance(rmse, int | float | str) else None,
        )


def fit_half_life(
    rows: Sequence[tuple[Sequence[float], float]], *, lam: float = 1.0
) -> HalfLifeModel:
    """Closed-form ridge toward the prior mean; fewer than three rows is a prior."""
    if len(rows) < 3:
        return HalfLifeModel(n=len(rows), lam=lam)
    k = len(DEFAULT_WEIGHTS)
    gram = [[0.0] * k for _ in range(k)]
    cross = [0.0] * k
    for row, target in rows:
        residual = target - _dot(DEFAULT_WEIGHTS, row)
        for i in range(k):
            cross[i] += row[i] * residual
            for j in range(k):
                gram[i][j] += row[i] * row[j]
    for i in range(k):
        gram[i][i] += lam
    delta = _solve(gram, cross)
    weights = tuple(DEFAULT_WEIGHTS[i] + delta[i] for i in range(k))
    squared = []
    for row, target in rows:
        squared.append((_dot(weights, row) - target) ** 2)
    rmse = math.sqrt(sum(squared) / len(squared))
    return HalfLifeModel(weights=weights, n=len(rows), lam=lam, rmse_log2=rmse)


@dataclass(frozen=True)
class Review:
    """One review outcome: what happened, and what it tells the fit."""

    reps_before: int
    lag_hours: float
    difficulty: float
    recent_success: float
    recalled: bool
    self_explain: float = 0.0

    def as_row(self) -> tuple[tuple[float, ...], float]:
        row = features(
            reps=self.reps_before,
            prev_lag_hours=self.lag_hours,
            difficulty=self.difficulty,
            recent_success=self.recent_success,
            self_explain=self.self_explain,
        )
        return row, math.log2(label_half_life(self.lag_hours, self.recalled))


@dataclass(frozen=True)
class Schedule:
    half_life_hours: float
    due_at: datetime
    expected_recall_at_due: float
    reps: int
    strength: float
    rationale: str

    def as_dict(self) -> dict[str, object]:
        return {
            "half_life_hours": round(self.half_life_hours, 3),
            "due_at": self.due_at.isoformat(),
            "expected_recall_at_due": round(self.expected_recall_at_due, 4),
            "reps": self.reps,
            "strength": round(self.strength, 4),
            "rationale": self.rationale,
        }


def next_schedule(
    *,
    model: HalfLifeModel,
    reps_before: int,
    prev_lag_hours: float,
    difficulty: float,
    recent_success: float,
    self_explain: float,
    recalled: bool,
    now: datetime,
    target: float = 0.85,
) -> Schedule:
    row = features(
        reps=reps_before,
        prev_lag_hours=prev_lag_hours,
        difficulty=difficulty,
        recent_success=recent_success,
        self_explain=self_explain,
    )
    half_life = model.predict_hours(row)
    lag = lag_for_target(half_life, target)
    return Schedule(
        half_life_hours=half_life,
        due_at=now + timedelta(hours=lag),
        expected_recall_at_due=expected_recall(half_life, lag),
        reps=reps_before + 1,
        strength=1.0 / max(MIN_HALF_LIFE_H, half_life),
        rationale=(
            f"recall halves after about {half_life:.1f}h, from {model.n} logged reviews; "
            f"next retrieval at p~{target:.2f}"
            + (" (lapse: interval shortened)" if not recalled else "")
        ),
    )


@dataclass(frozen=True)
class Fitted:
    """The global model and per-learner models shrunk toward it."""

    global_model: HalfLifeModel
    local: dict[str, HalfLifeModel] = field(default_factory=dict)


def hierarchical_fit(
    per_learner: dict[str, Sequence[tuple[Sequence[float], float]]],
    *,
    lam_global: float = 1.0,
    lam_local: float = 12.0,
) -> Fitted:
    """One global fit, then per-learner fits shrunk toward it.

    Under five local rows the global model is returned unchanged for that learner
    — an honest "we do not know yet", not a fabricated personal curve.
    """
    all_rows = [row for rows in per_learner.values() for row in rows]
    global_model = fit_half_life(all_rows, lam=lam_global)
    local: dict[str, HalfLifeModel] = {}
    for learner, rows in per_learner.items():
        if len(rows) < 5:
            local[learner] = HalfLifeModel(weights=global_model.weights, n=len(rows), lam=lam_local)
        else:
            local[learner] = fit_half_life(rows, lam=lam_local)
    return Fitted(global_model=global_model, local=local)


__all__ = [
    "DEFAULT_WEIGHTS",
    "FEATURE_NAMES",
    "HIT_LABEL_FACTOR",
    "LAPSE_LABEL_FACTOR",
    "MAX_HALF_LIFE_H",
    "MIN_HALF_LIFE_H",
    "Fitted",
    "HalfLifeModel",
    "Review",
    "Schedule",
    "expected_recall",
    "features",
    "fit_half_life",
    "hierarchical_fit",
    "label_half_life",
    "lag_for_target",
    "next_schedule",
]
