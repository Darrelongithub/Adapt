"""Six probe tasks, generated from a seed and scored deterministically.

A probe is not a test. It exists to watch *how* someone works — how they order,
estimate, recover and transfer — across a handful of items that need no content
bank and no network. Every stimulus is a pure function of `(seed, index)`, so a
session resumed on another device produces the identical next item, and every
answer is scored by the same function that generated it.

The first trial of a session is a **practice round** and is never scored: the
design gives the learner one item to learn the interface, and counting it would
measure the interface rather than the learner.

No task reads a clock, a database or a random source. Randomness is derived from
SHA-256 of the seed and the index, which is reproducible across processes and
Python versions — unlike `random`, whose algorithms are an implementation
detail.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

#: 62 bits: fits a signed 64-bit integer with room for an offset, and keeps the
#: database CHECK simple.
SEED_BITS = 62
SEED_MASK = (1 << SEED_BITS) - 1


def seed_of(*parts: object) -> int:
    """A stable 62-bit seed from any tuple of parts."""
    digest = hashlib.sha256(("\x1f".join(str(part) for part in parts)).encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") & SEED_MASK


def _unit(*parts: object) -> float:
    """A deterministic value in [0, 1) from the same material."""
    digest = hashlib.sha256(("\x1f".join(str(part) for part in parts)).encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") / float(1 << 64)


def _pick(options: list[Any], *parts: object) -> Any:
    return options[int(_unit(*parts) * len(options)) % len(options)]


@dataclass(frozen=True)
class Task:
    task_id: str
    title: str
    instruction: str
    stimulus: Callable[[int, int], dict[str, Any]]
    score: Callable[[dict[str, Any], dict[str, Any]], bool]


def _number_line(seed: int, index: int) -> dict[str, Any]:
    denominator = 2 + int(_unit(seed, index, "d") * 7)
    numerator = 1 + int(_unit(seed, index, "n") * (denominator - 1))
    return {
        "kind": "number_line",
        "prompt": f"Where does {numerator}/{denominator} sit on a line from 0 to 1?",
        "options": [round(step / 8, 3) for step in range(9)],
        "answer": round(numerator / denominator, 3),
        "tolerance": 0.08,
    }


def _estimation(seed: int, index: int) -> dict[str, Any]:
    left = 11 + int(_unit(seed, index, "a") * 40)
    right = 11 + int(_unit(seed, index, "b") * 40)
    return {
        "kind": "estimation",
        "prompt": f"Which is closest to {left} times {right}?",
        "options": sorted(
            {
                left * right,
                left * right + 10 * left,
                max(1, left * right - 10 * right),
                left + right,
            }
        ),
        "answer": left * right,
    }


def _pattern(seed: int, index: int) -> dict[str, Any]:
    start = 2 + int(_unit(seed, index, "s") * 9)
    step = 2 + int(_unit(seed, index, "t") * 6)
    terms = [start + step * position for position in range(4)]
    return {
        "kind": "pattern_sequence",
        "prompt": "What comes next? " + ", ".join(str(term) for term in terms) + ", ?",
        "options": sorted(
            {terms[-1] + step, terms[-1] + step + 1, terms[-1] * 2, terms[-1] - step}
        ),
        "answer": terms[-1] + step,
    }


def _equivalence(seed: int, index: int) -> dict[str, Any]:
    base = 2 + int(_unit(seed, index, "e") * 5)
    multiplier = 2 + int(_unit(seed, index, "m") * 4)
    numerator, denominator = base, base * multiplier
    return {
        "kind": "equivalence",
        "prompt": f"Which fraction equals {1}/{multiplier}?",
        "options": [
            f"{base}/{denominator}",
            f"{base + 1}/{denominator}",
            f"{base}/{denominator + 1}",
            f"{base * 2}/{denominator}",
        ],
        "answer": f"{numerator}/{denominator}",
    }


def _ordering(seed: int, index: int) -> dict[str, Any]:
    values = sorted({round(0.1 + _unit(seed, index, position) * 0.8, 2) for position in range(4)})
    shuffled = sorted(values, key=lambda value: _unit(seed, index, "o", value))
    return {
        "kind": "ordering",
        "prompt": "Put these in order, smallest first.",
        "options": shuffled,
        "answer": values,
    }


def _analogy(seed: int, index: int) -> dict[str, Any]:
    pairs = [
        ("hand", "glove", "foot", ("sock", "shoe", "leg", "toe")),
        ("pen", "writing", "brush", ("painting", "canvas", "easel", "colour")),
        ("seed", "plant", "egg", ("bird", "nest", "shell", "feather")),
    ]
    left, right, other, options = _pick(pairs, seed, index, "pair")
    correct = options[0]
    return {
        "kind": "analogy",
        "prompt": f"{left} is to {right} as {other} is to…",
        "options": list(options),
        "answer": correct,
    }


def _score_exact(stimulus: dict[str, Any], response: dict[str, Any]) -> bool:
    return bool(response.get("answer") == stimulus["answer"])


def _score_number_line(stimulus: dict[str, Any], response: dict[str, Any]) -> bool:
    raw = response.get("answer")
    if not isinstance(raw, int | float | str):
        return False
    try:
        answer = float(raw)
        target = float(stimulus["answer"])
        tolerance = float(stimulus["tolerance"])
    except (TypeError, ValueError):
        return False
    return bool(abs(answer - target) <= tolerance)


def _score_ordering(stimulus: dict[str, Any], response: dict[str, Any]) -> bool:
    submitted = response.get("answer")
    expected = stimulus["answer"]
    if not isinstance(submitted, list) or not isinstance(expected, list):
        return False
    if len(submitted) != len(expected):
        return False
    try:
        return bool([float(value) for value in submitted] == [float(v) for v in expected])
    except (TypeError, ValueError):
        return False


TASKS: dict[str, Task] = {
    task.task_id: task
    for task in (
        Task(
            "probes.number_line",
            "Number line",
            "Place a fraction between 0 and 1.",
            _number_line,
            _score_number_line,
        ),
        Task(
            "probes.estimation",
            "Estimation",
            "Estimate a product without calculating it exactly.",
            _estimation,
            _score_exact,
        ),
        Task(
            "probes.pattern_sequence",
            "Patterns",
            "Continue a sequence.",
            _pattern,
            _score_exact,
        ),
        Task(
            "probes.equivalence",
            "Equivalence",
            "Recognise two names for the same quantity.",
            _equivalence,
            _score_exact,
        ),
        Task(
            "probes.ordering",
            "Ordering",
            "Order four values.",
            _ordering,
            _score_ordering,
        ),
        Task(
            "probes.analogy",
            "Analogy",
            "Complete a verbal analogy.",
            _analogy,
            _score_exact,
        ),
    )
}

#: The practice trial exists so the interface is not what is being measured.
PRACTICE_TRIALS = 1

#: A session is short on purpose: eight scored trials is enough to see a
#: strategy and short enough that the probe does not become an assessment.
SCORED_TRIALS = 8


__all__ = [
    "PRACTICE_TRIALS",
    "SCORED_TRIALS",
    "SEED_BITS",
    "SEED_MASK",
    "TASKS",
    "Task",
    "seed_of",
]
