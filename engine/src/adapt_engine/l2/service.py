"""Layer 2a: prerequisites, spacing state, probes, factors, dimensions, preferences.

This module is the only place that touches the seven 0021 tables. The pure parts
live beside it — `spacing/pglr.py`, `probes/engine.py`, `patterns/detectors.py`,
`hypotheses/service.py`, `decide/stuck.py` — and the split is deliberate: the
hard, testable logic runs without a database, and everything here is SQL plus
the decisions about what may be stored.

Three rules this file keeps:

* **A factor is a range.** `learner_factors` has `low`/`high` and its CHECK
  forbids a reversed or out-of-bounds pair. There is no scalar column to leak.
* **Preferences are never joined into anything.** They live in their own table,
  are read only by the route that serves them, and a key that tries to set model
  state is refused with a reason rather than stored and ignored.
* **A cycle is refused, not resolved.** `set_prerequisites` walks the stored DAG
  before writing; a cycle would make the prerequisite detector's advice
  circular, which is worse than an error.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Connection

from adapt_engine.hypotheses import service as hypotheses
from adapt_engine.observe.schema import MAX_EVENTS
from adapt_engine.patterns import detectors
from adapt_engine.probes import engine as probes
from adapt_engine.probes.tasks import PRACTICE_TRIALS
from adapt_engine.spacing import pglr

#: Preference keys a learner may set. None of them is model state.
PREFERENCE_KEYS: dict[str, tuple[str, ...]] = {
    "reading_mode": ("text", "audio", "either"),
    "session_length": ("short", "medium", "long"),
    "reminder_channel": ("none", "in_app", "email", "push"),
    "explanation_style": ("brief", "worked", "step_by_step"),
    "text_size": ("normal", "large", "extra_large"),
}

#: Keys that look like a preference but would be a way to set ability or model
#: state. Refused by name, with the reason, rather than silently dropped.
MODEL_KEYS = frozenset(
    {
        "mastery",
        "ability",
        "ability_level",
        "level",
        "factors",
        "dimensions",
        "hypotheses",
        "learning_speed",
        "capability",
        "validation",
        "tier",
    }
)

IGNORED_MODEL_REASON = (
    "a preference cannot set model state; mastery, factors and levels are measured, not declared"
)


class PrerequisiteCycle(ValueError):
    """Adding this edge would make the prerequisite graph circular."""

    def __init__(self, path: list[str]) -> None:
        super().__init__("prerequisite cycle: " + " -> ".join(path))
        self.path = path


# --- prerequisites --------------------------------------------------------


def prerequisites_for(conn: Connection, *, tenant_id: uuid.UUID) -> dict[str, list[str]]:
    rows = conn.execute(
        text(
            "SELECT skill, prerequisite FROM skill_prerequisites"
            " WHERE tenant_id = :tenant_id ORDER BY skill, prerequisite"
        ),
        {"tenant_id": tenant_id},
    ).all()
    graph: dict[str, list[str]] = {}
    for row in rows:
        graph.setdefault(str(row.skill), []).append(str(row.prerequisite))
    return graph


def _would_cycle(graph: dict[str, list[str]], skill: str, prerequisite: str) -> list[str] | None:
    """A path from `prerequisite` back to `skill`, or None.

    Iterative DFS with an explicit stack: a recursive version on a hostile graph
    is a stack overflow, and this function's input is host-supplied.
    """
    stack: list[tuple[str, list[str]]] = [(prerequisite, [prerequisite])]
    seen: set[str] = set()
    while stack:
        node, path = stack.pop()
        if node == skill:
            return [*path, skill]
        if node in seen:
            continue
        seen.add(node)
        for next_node in graph.get(node, []):
            stack.append((next_node, [*path, next_node]))
    return None


def set_prerequisites(
    conn: Connection,
    *,
    tenant_id: uuid.UUID,
    skill: str,
    prerequisites: Sequence[str],
) -> dict[str, Any]:
    """Replace one skill's prerequisites, refusing a cycle before writing."""
    graph = prerequisites_for(conn, tenant_id=tenant_id)
    graph[skill] = list(prerequisites)
    for prerequisite in prerequisites:
        if prerequisite == skill:
            raise PrerequisiteCycle([skill, skill])
        # Search the graph as it would be after the write. Edges point from a
        # skill to its prerequisites, so a cycle exists exactly when the
        # prerequisite can already reach the skill.
        path = _would_cycle(graph, skill, prerequisite)
        if path is not None:
            raise PrerequisiteCycle(path)

    conn.execute(
        text("DELETE FROM skill_prerequisites WHERE tenant_id = :tenant_id AND skill = :skill"),
        {"tenant_id": tenant_id, "skill": skill},
    )
    for prerequisite in prerequisites:
        conn.execute(
            text(
                "INSERT INTO skill_prerequisites (tenant_id, skill, prerequisite)"
                " VALUES (:tenant_id, :skill, :prerequisite)"
                " ON CONFLICT DO NOTHING"
            ),
            {"tenant_id": tenant_id, "skill": skill, "prerequisite": prerequisite},
        )
    return {"skill": skill, "prerequisites": sorted(set(prerequisites))}


# --- spacing --------------------------------------------------------------


def spacing_state(
    conn: Connection, *, tenant_id: uuid.UUID, learner_id: str, skill: str
) -> dict[str, Any]:
    row = conn.execute(
        text(
            "SELECT reps, half_life_hours, last_reviewed_at, due_at, weights"
            "  FROM learner_spacing"
            " WHERE tenant_id = :tenant_id AND learner_id = :learner_id AND skill = :skill"
        ),
        {"tenant_id": tenant_id, "learner_id": learner_id, "skill": skill},
    ).one_or_none()
    if row is None:
        return {
            "skill": skill,
            "reps": 0,
            "half_life_hours": 24.0,
            "due_at": None,
            "last_reviewed_at": None,
            "weights": pglr.HalfLifeModel().as_dict(),
        }
    return {
        "skill": skill,
        "reps": int(row.reps),
        "half_life_hours": float(row.half_life_hours),
        "due_at": row.due_at.isoformat() if row.due_at else None,
        "last_reviewed_at": row.last_reviewed_at.isoformat() if row.last_reviewed_at else None,
        "weights": row.weights,
    }


def record_review(
    conn: Connection,
    *,
    tenant_id: uuid.UUID,
    learner_id: str,
    skill: str,
    recalled: bool,
    lag_hours: float,
    difficulty: float,
    recent_success: float,
    now: datetime,
) -> dict[str, Any]:
    """Fold one review into the spacing state and return the next schedule.

    The stored model is the prior plus this review's label, blended by `reps`.
    A full PGLR refit needs the review history, which is not stored yet
    (`KNOWN_GAPS` §35); claiming otherwise in the response would be a lie about
    how much the number knows.
    """
    current = spacing_state(conn, tenant_id=tenant_id, learner_id=learner_id, skill=skill)
    stored_weights = current["weights"] if isinstance(current["weights"], dict) else {}
    model = pglr.HalfLifeModel.from_dict(stored_weights)
    schedule = pglr.next_schedule(
        model=model,
        reps_before=int(current["reps"]),
        prev_lag_hours=lag_hours,
        difficulty=difficulty,
        recent_success=recent_success,
        self_explain=0.0,
        recalled=recalled,
        now=now,
    )
    label = pglr.label_half_life(lag_hours, recalled)
    # Geometric blend: a half-life is a scale, so averaging in log space is the
    # only blend that does not favour the larger number.
    weight = 1.0 / (int(current["reps"]) + 2.0)
    blended = 2.0 ** ((1 - weight) * _log2(schedule.half_life_hours) + weight * _log2(label))
    blended = min(pglr.MAX_HALF_LIFE_H, max(pglr.MIN_HALF_LIFE_H, blended))
    due_at = now + timedelta(hours=pglr.lag_for_target(blended))

    conn.execute(
        text(
            """
            INSERT INTO learner_spacing
                (tenant_id, learner_id, skill, reps, half_life_hours,
                 last_reviewed_at, due_at, weights, updated_at)
            VALUES (:tenant_id, :learner_id, :skill, :reps, :half_life,
                    :now, :due_at, CAST(:weights AS jsonb), :now)
            ON CONFLICT (tenant_id, learner_id, skill) DO UPDATE
               SET reps = EXCLUDED.reps,
                   half_life_hours = EXCLUDED.half_life_hours,
                   last_reviewed_at = EXCLUDED.last_reviewed_at,
                   due_at = EXCLUDED.due_at,
                   weights = EXCLUDED.weights,
                   updated_at = EXCLUDED.updated_at
            """
        ),
        {
            "tenant_id": tenant_id,
            "learner_id": learner_id,
            "skill": skill,
            "reps": int(current["reps"]) + 1,
            "half_life": blended,
            "now": now,
            "due_at": due_at,
            "weights": json.dumps(model.as_dict(), sort_keys=True),
        },
    )
    return {
        "skill": skill,
        "half_life_hours": round(blended, 3),
        "due_at": due_at.isoformat(),
        "reps": int(current["reps"]) + 1,
        "expected_recall_at_due": round(
            pglr.expected_recall(blended, pglr.lag_for_target(blended)), 4
        ),
        "label_half_life_hours": round(label, 3),
    }


def _log2(value: float) -> float:
    import math

    return math.log2(max(pglr.MIN_HALF_LIFE_H, value))


# --- probes ---------------------------------------------------------------


def start_probe(
    conn: Connection,
    *,
    tenant_id: uuid.UUID,
    learner_id: str,
    task_id: str,
    nonce: str | None,
    now: datetime,
) -> dict[str, Any]:
    """Open a session and return its first stimulus (the practice round)."""
    if not probes.known_task(task_id):
        raise LookupError(task_id)
    nonce_value = nonce or uuid.uuid4().hex
    seed = probes.session_seed(
        tenant_id=tenant_id, learner_id=learner_id, task_id=task_id, nonce=nonce_value
    )
    session_id = uuid.uuid4()
    conn.execute(
        text(
            """
            INSERT INTO probe_sessions
                (id, tenant_id, learner_id, task_id, seed, status, practice,
                 stimulus_count, started_at)
            VALUES (:id, :tenant_id, :learner_id, :task_id, :seed, 'open', true, 0, :now)
            """
        ),
        {
            "id": session_id,
            "tenant_id": tenant_id,
            "learner_id": learner_id,
            "task_id": task_id,
            "seed": seed,
            "now": now,
        },
    )
    stimulus = probes.next_stimulus(seed=seed, task_id=task_id, trial_index=0)
    return {
        "session_id": str(session_id),
        "task_id": task_id,
        "seed": seed,
        "trial_index": 0,
        "practice": True,
        "stimulus": stimulus,
        "length": probes.session_length(),
    }


def probe_trial(
    conn: Connection,
    *,
    tenant_id: uuid.UUID,
    session_id: str,
    response: dict[str, Any],
    latency_ms: int | None,
    now: datetime,
) -> dict[str, Any]:
    """Score one trial, store it, and return the next stimulus or completion.

    The next stimulus is a function of `(seed, task_id, trial_index)`, so the
    server holds no session state that a restart could lose.
    """
    row = conn.execute(
        text(
            "SELECT id, learner_id, task_id, seed, status"
            "  FROM probe_sessions"
            " WHERE tenant_id = :tenant_id AND id::text = :id"
        ),
        {"tenant_id": tenant_id, "id": session_id},
    ).one_or_none()
    if row is None:
        raise LookupError(session_id)
    if str(row.status) != "open":
        raise ValueError("this probe session is not open")

    done = conn.execute(
        text("SELECT count(*) FROM probe_trials WHERE session_id = :id AND tenant_id = :t"),
        {"id": row.id, "t": tenant_id},
    ).scalar_one()
    trial_index = int(done)
    stimulus = probes.next_stimulus(
        seed=int(row.seed), task_id=str(row.task_id), trial_index=trial_index
    )
    correct = probes.score(task_id=str(row.task_id), stimulus=stimulus, response=response)
    scored = trial_index >= PRACTICE_TRIALS

    conn.execute(
        text(
            """
            INSERT INTO probe_trials
                (tenant_id, session_id, trial_index, stimulus, response, correct,
                 scored, latency_ms, created_at)
            VALUES (:tenant_id, :session_id, :trial_index, CAST(:stimulus AS jsonb),
                    CAST(:response AS jsonb), :correct, :scored, :latency, :now)
            """
        ),
        {
            "tenant_id": tenant_id,
            "session_id": row.id,
            "trial_index": trial_index,
            "stimulus": json.dumps(stimulus, sort_keys=True),
            "response": json.dumps(response, sort_keys=True),
            "correct": correct,
            "scored": scored,
            "latency": latency_ms,
            "now": now,
        },
    )
    conn.execute(
        text("UPDATE probe_sessions SET stimulus_count = :count WHERE id = :id AND tenant_id = :t"),
        {"count": trial_index + 1, "id": row.id, "t": tenant_id},
    )

    next_index = trial_index + 1
    finished = next_index >= probes.session_length()
    if finished:
        conn.execute(
            text(
                "UPDATE probe_sessions SET status = 'completed', completed_at = :now"
                " WHERE id = :id AND tenant_id = :t"
            ),
            {"now": now, "id": row.id, "t": tenant_id},
        )
        estimates = _session_factors(conn, tenant_id=tenant_id, session_id=row.id)
        _store_factors(
            conn,
            tenant_id=tenant_id,
            learner_id=str(row.learner_id),
            estimates=estimates,
            now=now,
        )
        return {
            "session_id": session_id,
            "completed": True,
            "correct": correct,
            "scored": scored,
            "correct_so_far": _correct_so_far(conn, tenant_id=tenant_id, session_id=row.id),
            "factors": [estimate.as_dict() for estimate in estimates],
        }

    return {
        "session_id": session_id,
        "completed": False,
        "correct": correct,
        "scored": scored,
        "correct_so_far": _correct_so_far(conn, tenant_id=tenant_id, session_id=row.id),
        "stimulus": probes.next_stimulus(
            seed=int(row.seed), task_id=str(row.task_id), trial_index=next_index
        ),
    }


def _correct_so_far(conn: Connection, *, tenant_id: uuid.UUID, session_id: Any) -> int:
    return int(
        conn.execute(
            text(
                "SELECT count(*) FROM probe_trials"
                " WHERE tenant_id = :t AND session_id = :id AND scored AND correct"
            ),
            {"t": tenant_id, "id": session_id},
        ).scalar_one()
    )


def _session_factors(
    conn: Connection, *, tenant_id: uuid.UUID, session_id: Any
) -> list[probes.FactorEstimate]:
    rows = conn.execute(
        text(
            "SELECT trial_index, correct, scored, latency_ms, stimulus->>'kind' AS kind"
            "  FROM probe_trials WHERE tenant_id = :t AND session_id = :id"
            " ORDER BY trial_index"
        ),
        {"t": tenant_id, "id": session_id},
    ).all()
    return probes.estimate_factors(
        [
            probes.TrialRecord(
                trial_index=int(row.trial_index),
                correct=bool(row.correct),
                scored=bool(row.scored),
                latency_ms=None if row.latency_ms is None else int(row.latency_ms),
                stimulus_kind=row.kind,
            )
            for row in rows
        ]
    )


def _store_factors(
    conn: Connection,
    *,
    tenant_id: uuid.UUID,
    learner_id: str,
    estimates: Sequence[probes.FactorEstimate],
    now: datetime,
) -> None:
    for estimate in estimates:
        conn.execute(
            text(
                """
                INSERT INTO learner_factors
                    (tenant_id, learner_id, factor, low, high, n, updated_at)
                VALUES (:tenant_id, :learner_id, :factor, :low, :high, :n, :now)
                ON CONFLICT (tenant_id, learner_id, factor) DO UPDATE
                   SET low = EXCLUDED.low, high = EXCLUDED.high,
                       n = EXCLUDED.n, updated_at = EXCLUDED.updated_at
                """
            ),
            {
                "tenant_id": tenant_id,
                "learner_id": learner_id,
                "factor": estimate.factor,
                "low": max(0.0, min(estimate.low, estimate.high)),
                "high": min(1.0, max(estimate.low, estimate.high)),
                "n": estimate.n,
                "now": now,
            },
        )


def factors_for(conn: Connection, *, tenant_id: uuid.UUID, learner_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        text(
            "SELECT factor, low, high, n, updated_at FROM learner_factors"
            " WHERE tenant_id = :tenant_id AND learner_id = :learner_id ORDER BY factor"
        ),
        {"tenant_id": tenant_id, "learner_id": learner_id},
    ).all()
    return [
        {
            "factor": row.factor,
            "range": {"low": round(float(row.low), 4), "high": round(float(row.high), 4)},
            "n": int(row.n),
            "updated_at": row.updated_at.isoformat(),
        }
        for row in rows
    ]


# --- dimensions -----------------------------------------------------------


def rebuild_dimensions(
    conn: Connection, *, tenant_id: uuid.UUID, learner_id: str, now: datetime
) -> list[dict[str, Any]]:
    """Recompute the eight dimensions from stored events, then return them."""
    evidence = load_evidence(conn, tenant_id=tenant_id, learner_id=learner_id)
    ranges = detectors.dimension_ranges(evidence)
    for dimension, (low, high, n) in sorted(ranges.items()):
        conn.execute(
            text(
                """
                INSERT INTO learner_dimensions
                    (tenant_id, learner_id, dimension, low, high, n, updated_at)
                VALUES (:tenant_id, :learner_id, :dimension, :low, :high, :n, :now)
                ON CONFLICT (tenant_id, learner_id, dimension) DO UPDATE
                   SET low = EXCLUDED.low, high = EXCLUDED.high,
                       n = EXCLUDED.n, updated_at = EXCLUDED.updated_at
                """
            ),
            {
                "tenant_id": tenant_id,
                "learner_id": learner_id,
                "dimension": dimension,
                "low": max(0.0, min(low, high)),
                "high": min(1.0, max(low, high)),
                "n": n,
                "now": now,
            },
        )
    return dimensions_for(conn, tenant_id=tenant_id, learner_id=learner_id)


def dimensions_for(
    conn: Connection, *, tenant_id: uuid.UUID, learner_id: str
) -> list[dict[str, Any]]:
    rows = conn.execute(
        text(
            "SELECT dimension, low, high, brier_score, ece, n, updated_at"
            "  FROM learner_dimensions"
            " WHERE tenant_id = :tenant_id AND learner_id = :learner_id ORDER BY dimension"
        ),
        {"tenant_id": tenant_id, "learner_id": learner_id},
    ).all()
    return [
        {
            "dimension": row.dimension,
            "range": {"low": round(float(row.low), 4), "high": round(float(row.high), 4)},
            "calibration": {
                "brier_score": (
                    None if row.brier_score is None else round(float(row.brier_score), 4)
                ),
                "ece": None if row.ece is None else round(float(row.ece), 4),
            },
            "n": int(row.n),
            "updated_at": row.updated_at.isoformat(),
        }
        for row in rows
    ]


def load_evidence(conn: Connection, *, tenant_id: uuid.UUID, learner_id: str) -> detectors.Evidence:
    """The last bounded window of events, in the shape the detectors want."""
    rows = conn.execute(
        text(
            """
            SELECT skill, item_id, correct, event_type, latency_ms, hint_used,
                   assisted, difficulty_band, response_digest, descriptors, validity_flags, ts
              FROM learning_events
             WHERE tenant_id = :tenant_id AND learner_id = :learner_id
             ORDER BY ts DESC, id DESC
             LIMIT :limit
            """
        ),
        {"tenant_id": tenant_id, "learner_id": learner_id, "limit": MAX_EVENTS},
    ).all()
    mastery = {
        str(row.skill): float(row.model_p)
        for row in conn.execute(
            text(
                "SELECT skill, model_p FROM learner_mastery"
                " WHERE tenant_id = :tenant_id AND learner_id = :learner_id"
            ),
            {"tenant_id": tenant_id, "learner_id": learner_id},
        ).all()
    }
    half_lives = {
        str(row.skill): float(row.half_life_hours)
        for row in conn.execute(
            text(
                "SELECT skill, half_life_hours FROM learner_spacing"
                " WHERE tenant_id = :tenant_id AND learner_id = :learner_id"
            ),
            {"tenant_id": tenant_id, "learner_id": learner_id},
        ).all()
    }
    return detectors.Evidence(
        attempts=[
            detectors.Attempt(
                skill=str(row.skill),
                item_id=str(row.item_id),
                correct=bool(row.correct),
                event_type=str(row.event_type),
                latency_ms=None if row.latency_ms is None else int(row.latency_ms),
                hint_used=bool(row.hint_used),
                assisted=bool(row.assisted),
                difficulty_band=row.difficulty_band,
                response_digest=bytes(row.response_digest) if row.response_digest else None,
                descriptors=tuple(row.descriptors or ()),
                flags=tuple(row.validity_flags or ()),
                ts=row.ts,
            )
            for row in reversed(rows)
        ],
        prerequisites=prerequisites_for(conn, tenant_id=tenant_id),
        mastery=mastery,
        half_lives=half_lives,
    )


# --- hypotheses -----------------------------------------------------------


def refresh_hypotheses(
    conn: Connection, *, tenant_id: uuid.UUID, learner_id: str, now: datetime
) -> list[dict[str, Any]]:
    """Draft hypotheses for new observations, skipping detectors already open.

    Re-drafting the same detector on every read would flood the list with
    duplicates and make a "supported" hypothesis impossible to reach. One open
    hypothesis per detector is the rule; a replication is what moves it.
    """
    evidence = load_evidence(conn, tenant_id=tenant_id, learner_id=learner_id)
    open_detectors = {
        str(row.detector)
        for row in conn.execute(
            text(
                "SELECT detector FROM learner_hypotheses"
                " WHERE tenant_id = :tenant_id AND learner_id = :learner_id"
                "   AND status IN ('candidate', 'active', 'testing')"
            ),
            {"tenant_id": tenant_id, "learner_id": learner_id},
        ).all()
    }
    for observation in detectors.run_all(evidence):
        if observation.detector in open_detectors:
            continue
        draft = hypotheses.draft_from_observation(observation.as_dict())
        if draft is None:
            continue
        hypotheses.record(conn, tenant_id=tenant_id, learner_id=learner_id, draft=draft, now=now)
        open_detectors.add(observation.detector)
    return hypotheses.open_for(conn, tenant_id=tenant_id, learner_id=learner_id)


# --- preferences ----------------------------------------------------------


def preferences_for(conn: Connection, *, tenant_id: uuid.UUID, learner_id: str) -> dict[str, Any]:
    row = conn.execute(
        text(
            "SELECT preferences FROM learner_preferences"
            " WHERE tenant_id = :tenant_id AND learner_id = :learner_id"
        ),
        {"tenant_id": tenant_id, "learner_id": learner_id},
    ).one_or_none()
    return dict(row.preferences) if row is not None else {}


def set_preferences(
    conn: Connection,
    *,
    tenant_id: uuid.UUID,
    learner_id: str,
    preferences: dict[str, Any],
    now: datetime,
) -> dict[str, Any]:
    """Store the keys a learner may set; report the ones that are not preferences."""
    stored: dict[str, str] = {}
    ignored: list[dict[str, str]] = []
    for key, value in sorted(preferences.items()):
        if key in MODEL_KEYS:
            ignored.append({"key": key, "reason": IGNORED_MODEL_REASON})
            continue
        allowed = PREFERENCE_KEYS.get(key)
        if allowed is None:
            ignored.append({"key": key, "reason": "unknown preference key"})
            continue
        if value not in allowed:
            ignored.append({"key": key, "reason": "must be one of: " + ", ".join(allowed)})
            continue
        stored[key] = str(value)

    merged = {**preferences_for(conn, tenant_id=tenant_id, learner_id=learner_id), **stored}
    conn.execute(
        text(
            """
            INSERT INTO learner_preferences (tenant_id, learner_id, preferences, updated_at)
            VALUES (:tenant_id, :learner_id, CAST(:preferences AS jsonb), :now)
            ON CONFLICT (tenant_id, learner_id) DO UPDATE
               SET preferences = EXCLUDED.preferences, updated_at = EXCLUDED.updated_at
            """
        ),
        {
            "tenant_id": tenant_id,
            "learner_id": learner_id,
            "preferences": json.dumps(merged, sort_keys=True),
            "now": now,
        },
    )
    return {
        "preferences": merged,
        "ignored": ignored,
        "note": "preferences change what is offered, never what is believed",
    }


__all__ = [
    "IGNORED_MODEL_REASON",
    "MODEL_KEYS",
    "PREFERENCE_KEYS",
    "PrerequisiteCycle",
    "dimensions_for",
    "factors_for",
    "load_evidence",
    "preferences_for",
    "prerequisites_for",
    "probe_trial",
    "rebuild_dimensions",
    "record_review",
    "refresh_hypotheses",
    "set_preferences",
    "set_prerequisites",
    "spacing_state",
    "start_probe",
]
