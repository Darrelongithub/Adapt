"""Layer 3 storage: profiles, surfaces, single-case observations, responses.

Every rule here is also enforced in the database (0022), and that duplication is
deliberate: the service produces a message a host can act on, and the schema is
what still holds when a console, a migration or a future service forgets the
rule. Where both exist, the tests assert both.

Three behaviours are worth naming:

* **A profile row is created on first use.** The tables' cross-profile foreign
  keys need a parent, and `adult_general` is the absence of a *choice* rather
  than the absence of a row. Creating it on demand keeps the foreign key real
  instead of weakening it to a nullable text column.
* **`no` suppresses a suggestion, `later` snoozes it.** Suppression is read back
  by `decide.snapshot` as `suppressed`; a snooze is a date the host can honour.
* **Contest annotates.** Nothing in this module can delete an observation or a
  response; a disagreement adds a weight and re-queues the hypotheses.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError

from adapt_engine.accessibility import contract as a11y
from adapt_engine.l2 import service as l2
from adapt_engine.profiles import registry as profiles

#: ADR-001 §3: `later` is seven days by default — long enough to be a decision,
#: short enough that the learner is not asked again tomorrow.
SNOOZE_DAYS = 7

#: What a contest does to the observation it disagrees with.
CONTEST_WEIGHT = 0.5

PROFILE_DEFAULT = "adult_general"


class UnknownProfile(ValueError):
    def __init__(self, name: str) -> None:
        super().__init__(f"unknown profile {name!r}")
        self.name = name


class UnknownObservation(LookupError):
    pass


# --- profile -------------------------------------------------------------


def ensure_profile(
    conn: Connection,
    *,
    tenant_id: uuid.UUID,
    learner_id: str,
    profile: str = PROFILE_DEFAULT,
    settings: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Create the profile row if missing; return it as stored.

    An existing row is never silently rewritten: a learner's measurement regime
    is not a default that a later call may overwrite. Changing it needs
    :func:`set_profile`, which is explicit and refuses prohibited settings.
    """
    if profile not in profiles.REGISTRY:
        raise UnknownProfile(profile)
    settings = settings or {}
    profiles.validate_settings(settings)
    row = conn.execute(
        text(
            "SELECT profile, version, settings FROM learner_profiles"
            " WHERE tenant_id = :tenant_id AND learner_id = :learner_id"
        ),
        {"tenant_id": tenant_id, "learner_id": learner_id},
    ).one_or_none()
    if row is None:
        conn.execute(
            text(
                """
                INSERT INTO learner_profiles (tenant_id, learner_id, profile, settings)
                VALUES (:tenant_id, :learner_id, :profile, CAST(:settings AS jsonb))
                ON CONFLICT (tenant_id, learner_id) DO NOTHING
                """
            ),
            {
                "tenant_id": tenant_id,
                "learner_id": learner_id,
                "profile": profile,
                "settings": _json(settings),
            },
        )
        row = conn.execute(
            text(
                "SELECT profile, version, settings FROM learner_profiles"
                " WHERE tenant_id = :tenant_id AND learner_id = :learner_id"
            ),
            {"tenant_id": tenant_id, "learner_id": learner_id},
        ).one()
    return _profile_row(row)


def set_profile(
    conn: Connection,
    *,
    tenant_id: uuid.UUID,
    learner_id: str,
    profile: str,
    settings: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Explicitly change a learner's profile (and settings) — audited by row.

    There is no implicit downgrade path: a learner is `adult_general` until
    somebody with `admin` says otherwise, and the settings document is checked
    before the write so the 422 names the prohibited key.
    """
    if profile not in profiles.REGISTRY:
        raise UnknownProfile(profile)
    cleaned = settings or {}
    profiles.validate_settings(cleaned)
    ensure_profile(conn, tenant_id=tenant_id, learner_id=learner_id, profile=profile)
    row = conn.execute(
        text(
            """
            UPDATE learner_profiles
               SET profile = :profile,
                   settings = CAST(:settings AS jsonb),
                   version = version + 1,
                   created_at = now()
             WHERE tenant_id = :tenant_id AND learner_id = :learner_id
            RETURNING profile, version, settings
            """
        ),
        {
            "tenant_id": tenant_id,
            "learner_id": learner_id,
            "profile": profile,
            "settings": _json(cleaned),
        },
    ).one()
    return _profile_row(row)


def get_profile(conn: Connection, *, tenant_id: uuid.UUID, learner_id: str) -> dict[str, Any]:
    """The learner's profile, defaulting to `adult_general` and saying so."""
    row = conn.execute(
        text(
            "SELECT profile, version, settings FROM learner_profiles"
            " WHERE tenant_id = :tenant_id AND learner_id = :learner_id"
        ),
        {"tenant_id": tenant_id, "learner_id": learner_id},
    ).one_or_none()
    if row is None:
        return {
            "learner_id": learner_id,
            "profile": PROFILE_DEFAULT,
            "version": 0,
            "settings": {},
            "registered": False,
        }
    stored = _profile_row(row)
    return {"learner_id": learner_id, **stored, "registered": True}


# --- surfaces ------------------------------------------------------------


def declare_surface(
    conn: Connection,
    *,
    tenant_id: uuid.UUID,
    surface_id: str,
    capabilities: dict[str, Any],
) -> dict[str, Any]:
    """Store what a surface can render; the declaration is the whole contract."""
    cleaned = a11y.validate_declaration(capabilities)
    conn.execute(
        text(
            """
            INSERT INTO declared_surfaces (tenant_id, surface_id, capabilities, updated_at)
            VALUES (:tenant_id, :surface_id, CAST(:capabilities AS jsonb), now())
            ON CONFLICT (tenant_id, surface_id) DO UPDATE
               SET capabilities = EXCLUDED.capabilities, updated_at = EXCLUDED.updated_at
            """
        ),
        {
            "tenant_id": tenant_id,
            "surface_id": surface_id,
            "capabilities": _json({key: _plain(value) for key, value in cleaned.items()}),
        },
    )
    return {"surface_id": surface_id, "capabilities": {k: _plain(v) for k, v in cleaned.items()}}


def get_surface(
    conn: Connection, *, tenant_id: uuid.UUID, surface_id: str
) -> dict[str, Any] | None:
    row = conn.execute(
        text(
            "SELECT capabilities FROM declared_surfaces"
            " WHERE tenant_id = :tenant_id AND surface_id = :surface_id"
        ),
        {"tenant_id": tenant_id, "surface_id": surface_id},
    ).one_or_none()
    if row is None:
        return None
    capabilities = row.capabilities
    return {"surface_id": surface_id, "capabilities": dict(capabilities or {})}


def check_surface(
    conn: Connection, *, tenant_id: uuid.UUID, surface_id: str | None, requirement: str
) -> a11y.Match:
    """Fetch the declaration and compare it; an unknown surface is `missing`."""
    if surface_id is None:
        return a11y.match_contract(requirement, None)
    stored = get_surface(conn, tenant_id=tenant_id, surface_id=surface_id)
    if stored is None:
        return a11y.Match(ok=False, missing=("surface_id",), requirement=requirement)
    return a11y.match_contract(requirement, stored["capabilities"])


# --- single-case observations --------------------------------------------


def record_observation(
    conn: Connection,
    *,
    tenant_id: uuid.UUID,
    learner_id: str,
    outcome: str,
    value: float,
    phase: str = "intervention",
    target: float | None = None,
    trials: int | None = None,
    session_id: str | None = None,
    assisted: bool = False,
    note: str | None = None,
    now: datetime,
) -> dict[str, Any]:
    """One measurement of one individualised target (ADR-001 §1)."""
    stored = get_profile(conn, tenant_id=tenant_id, learner_id=learner_id)
    profile = str(stored["profile"])
    ensure_profile(conn, tenant_id=tenant_id, learner_id=learner_id, profile=profile)
    row = conn.execute(
        text(
            """
            INSERT INTO single_case_observations
                (tenant_id, learner_id, profile, outcome, phase, value, target,
                 trials, session_id, assisted, note, recorded_at)
            VALUES
                (:tenant_id, :learner_id, :profile, :outcome, :phase, :value, :target,
                 :trials, :session_id, :assisted, :note, :now)
            RETURNING id, outcome, phase, value, target, trials, assisted, recorded_at
            """
        ),
        {
            "tenant_id": tenant_id,
            "learner_id": learner_id,
            "profile": profile,
            "outcome": outcome,
            "phase": phase,
            "value": value,
            "target": target,
            "trials": trials,
            "session_id": session_id,
            "assisted": assisted,
            "note": note,
            "now": now,
        },
    ).one()
    return {
        "id": str(row.id),
        "learner_id": learner_id,
        "profile": profile,
        "outcome": str(row.outcome),
        "phase": str(row.phase),
        "value": float(row.value),
        "target": None if row.target is None else float(row.target),
        "trials": None if row.trials is None else int(row.trials),
        "assisted": bool(row.assisted),
        "recorded_at": row.recorded_at.isoformat(),
    }


def list_observations(
    conn: Connection, *, tenant_id: uuid.UUID, learner_id: str, limit: int = 50
) -> list[dict[str, Any]]:
    """Unassisted and assisted rows are returned *labelled*: independence is
    computed from the unassisted ones, and a caller that filters by hand is a
    caller that will one day forget."""
    rows = conn.execute(
        text(
            """
            SELECT id, outcome, phase, value, target, trials, assisted, recorded_at,
                   (SELECT count(*) FROM observation_annotations a
                     WHERE a.tenant_id = o.tenant_id AND a.observation_id = o.id) AS annotations
              FROM single_case_observations o
             WHERE tenant_id = :tenant_id AND learner_id = :learner_id
             ORDER BY recorded_at DESC
             LIMIT :limit
            """
        ),
        {"tenant_id": tenant_id, "learner_id": learner_id, "limit": limit},
    ).all()
    return [
        {
            "id": str(row.id),
            "outcome": str(row.outcome),
            "phase": str(row.phase),
            "value": float(row.value),
            "target": None if row.target is None else float(row.target),
            "trials": None if row.trials is None else int(row.trials),
            "assisted": bool(row.assisted),
            "annotations": int(row.annotations),
            "recorded_at": row.recorded_at.isoformat(),
        }
        for row in rows
    ]


def annotate(
    conn: Connection,
    *,
    tenant_id: uuid.UUID,
    learner_id: str,
    observation_id: uuid.UUID,
    kind: str,
    weight: float,
    note: str | None,
    now: datetime,
) -> dict[str, Any]:
    """Down-weight an observation. Deletion is not offered."""
    if kind not in ("contest", "context", "retraction"):
        raise ValueError(f"unknown annotation kind {kind!r}")
    if not 0.0 < weight <= 1.0:
        raise ValueError("weight must be in (0, 1]; an annotation cannot delete")
    stored = get_profile(conn, tenant_id=tenant_id, learner_id=learner_id)
    try:
        row = conn.execute(
            text(
                """
                INSERT INTO observation_annotations
                    (tenant_id, learner_id, profile, observation_id, kind, weight, note, created_at)
                VALUES
                    (:tenant_id, :learner_id, :profile, :observation_id, :kind, :weight,
                     :note, :now)
                RETURNING id, kind, weight, created_at
                """
            ),
            {
                "tenant_id": tenant_id,
                "learner_id": learner_id,
                "profile": str(stored["profile"]),
                "observation_id": observation_id,
                "kind": kind,
                "weight": weight,
                "note": note,
                "now": now,
            },
        ).one()
    except IntegrityError as exc:
        raise UnknownObservation(str(observation_id)) from exc
    return {
        "id": str(row.id),
        "observation_id": str(observation_id),
        "kind": str(row.kind),
        "weight": float(row.weight),
        "recorded_at": row.created_at.isoformat(),
    }


# --- decision responses --------------------------------------------------


def respond_to_decision(
    conn: Connection,
    *,
    tenant_id: uuid.UUID,
    decision_id: uuid.UUID,
    response: str,
    note: str | None,
    now: datetime,
    snooze_days: int = SNOOZE_DAYS,
) -> dict[str, Any]:
    """Record what the learner did with a suggestion.

    `accept` writes the adaptation that may later be applied; `later` snoozes;
    `no` suppresses that action for that skill; `contest` annotates the most
    recent observation and re-queues the hypotheses. All four are answers, and
    none of them changes the estimate directly.
    """
    if response not in ("accept", "later", "no", "contest"):
        raise ValueError(f"unknown response {response!r}")
    decision = conn.execute(
        text(
            """
            SELECT learner_id, skill, action, inputs
              FROM decisions
             WHERE tenant_id = :tenant_id AND id = :decision_id
            """
        ),
        {"tenant_id": tenant_id, "decision_id": decision_id},
    ).one_or_none()
    if decision is None:
        raise LookupError(str(decision_id))
    learner_id = str(decision.learner_id)
    inputs = decision.inputs or {}
    if isinstance(inputs, str):  # pragma: no cover - psycopg returns a dict
        inputs = {}
    profile = str(inputs.get("profile", PROFILE_DEFAULT))
    if profile not in profiles.REGISTRY:
        profile = PROFILE_DEFAULT
    ensure_profile(conn, tenant_id=tenant_id, learner_id=learner_id, profile=profile)

    snooze_until = now + timedelta(days=snooze_days) if response == "later" else None
    try:
        row = conn.execute(
            text(
                """
                INSERT INTO decision_responses
                    (tenant_id, decision_id, learner_id, profile, response,
                     snooze_until, note, created_at)
                VALUES
                    (:tenant_id, :decision_id, :learner_id, :profile, :response,
                     :snooze_until, :note, :now)
                RETURNING id, response, snooze_until, created_at
                """
            ),
            {
                "tenant_id": tenant_id,
                "decision_id": decision_id,
                "learner_id": learner_id,
                "profile": profile,
                "response": response,
                "snooze_until": snooze_until,
                "note": note,
                "now": now,
            },
        ).one()
    except IntegrityError as exc:
        raise ValueError("this decision has already been answered") from exc

    result: dict[str, Any] = {
        "decision_id": str(decision_id),
        "learner_id": learner_id,
        "response": str(row.response),
        "response_id": str(row.id),
        "snooze_until": None if row.snooze_until is None else row.snooze_until.isoformat(),
        "recorded_at": row.created_at.isoformat(),
    }

    if response == "accept":
        strategy = profiles.strategy_for(str(decision.action), profile) or str(decision.action)
        adaptation = conn.execute(
            text(
                """
                INSERT INTO approved_adaptations
                    (tenant_id, decision_id, learner_id, profile, response_id,
                     response, strategy, status, created_at)
                VALUES
                    (:tenant_id, :decision_id, :learner_id, :profile, :response_id,
                     'accept', :strategy, 'approved', :now)
                RETURNING id, status
                """
            ),
            {
                "tenant_id": tenant_id,
                "decision_id": decision_id,
                "learner_id": learner_id,
                "profile": profile,
                "response_id": row.id,
                "strategy": strategy,
                "now": now,
            },
        ).one()
        result["adaptation"] = {
            "id": str(adaptation.id),
            "strategy": strategy,
            "status": str(adaptation.status),
        }

    if response == "contest":
        latest = conn.execute(
            text(
                """
                SELECT id FROM single_case_observations
                 WHERE tenant_id = :tenant_id AND learner_id = :learner_id
                 ORDER BY recorded_at DESC, id DESC
                 LIMIT 1
                """
            ),
            {"tenant_id": tenant_id, "learner_id": learner_id},
        ).one_or_none()
        annotations: list[dict[str, Any]] = []
        if latest is not None:
            annotations.append(
                annotate(
                    conn,
                    tenant_id=tenant_id,
                    learner_id=learner_id,
                    observation_id=latest.id,
                    kind="contest",
                    weight=CONTEST_WEIGHT,
                    note=note,
                    now=now,
                )
            )
        # Re-queue the hypotheses: a contest is evidence that our explanation was
        # wrong, and the detectors should see the window again.
        refreshed = l2.refresh_hypotheses(conn, tenant_id=tenant_id, learner_id=learner_id, now=now)
        result["contested"] = {
            "annotations": annotations,
            "hypotheses": [item["detector"] for item in refreshed],
        }

    return result


def apply_adaptation(
    conn: Connection, *, tenant_id: uuid.UUID, adaptation_id: uuid.UUID, now: datetime
) -> dict[str, Any]:
    """Mark an accepted adaptation applied.

    The database refuses an adaptation that is not backed by an `accept` (the
    composite foreign key), so this function's job is the two states it can be
    in: not found, or already applied.
    """
    row = conn.execute(
        text(
            """
            UPDATE approved_adaptations
               SET status = 'applied', applied_at = :now
             WHERE tenant_id = :tenant_id AND id = :adaptation_id AND status = 'approved'
            RETURNING id, strategy, status, applied_at
            """
        ),
        {"tenant_id": tenant_id, "adaptation_id": adaptation_id, "now": now},
    ).one_or_none()
    if row is None:
        existing = conn.execute(
            text(
                "SELECT status FROM approved_adaptations"
                " WHERE tenant_id = :tenant_id AND id = :adaptation_id"
            ),
            {"tenant_id": tenant_id, "adaptation_id": adaptation_id},
        ).one_or_none()
        if existing is None:
            raise LookupError(str(adaptation_id))
        raise ValueError(f"adaptation is already {existing.status}")
    return {
        "id": str(row.id),
        "strategy": str(row.strategy),
        "status": str(row.status),
        "applied_at": row.applied_at.isoformat(),
    }


# --- the support profile's own metrics -----------------------------------


def support_metrics(
    conn: Connection, *, tenant_id: uuid.UUID, learner_id: str | None = None
) -> dict[str, Any]:
    """Refusals, single-case outcomes and experiment arms — counted, not scored.

    "Refusal count" is the number of suggestions the learner said `no` to. It is
    reported because a high one is a diagnostic of our suggestions, not of the
    learner: ADR-001 §7 lists exactly this inversion as a risk.
    """
    params: dict[str, Any] = {"tenant_id": tenant_id}
    where = "WHERE tenant_id = :tenant_id"
    if learner_id is not None:
        where += " AND learner_id = :learner_id"
        params["learner_id"] = learner_id
    responses = {
        str(row.response): int(row.n)
        for row in conn.execute(
            text(
                f"SELECT response, count(*) AS n FROM decision_responses {where} GROUP BY response"
            ),
            params,
        ).all()
    }
    outcomes = {
        str(row.outcome): int(row.n)
        for row in conn.execute(
            text(
                f"SELECT outcome, count(*) AS n FROM single_case_observations {where}"
                " GROUP BY outcome"
            ),
            params,
        ).all()
    }
    arms = {
        str(row.arm): int(row.n)
        for row in conn.execute(
            text(f"SELECT arm, count(*) AS n FROM experiment_assignments {where} GROUP BY arm"),
            params,
        ).all()
    }
    annotations = int(
        conn.execute(
            text(f"SELECT count(*) AS n FROM observation_annotations {where}")
            if learner_id is not None
            else text(
                "SELECT count(*) AS n FROM observation_annotations WHERE tenant_id = :tenant_id"
            ),
            params,
        ).scalar_one()
    )
    return {
        "responses": {
            "accept": responses.get("accept", 0),
            "later": responses.get("later", 0),
            "no": responses.get("no", 0),
            "contest": responses.get("contest", 0),
            "refusals": responses.get("no", 0) + responses.get("contest", 0),
        },
        "outcomes": outcomes,
        "annotations": annotations,
        "experiments": {arm: arms.get(arm, 0) for arm in ("a", "b")},
        "note": "a refusal is a diagnostic of the suggestion, never of the learner",
    }


def _profile_row(row: Any) -> dict[str, Any]:
    settings = row.settings or {}
    return {
        "profile": str(row.profile),
        "version": int(row.version),
        "settings": dict(settings),
        "outcomes": list(profiles.get(str(row.profile)).outcomes),
        "not_a_diagnosis": profiles.get(str(row.profile)).not_a_diagnosis,
    }


def _json(value: Any) -> str:
    import json

    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _plain(value: Any) -> Any:
    return list(value) if isinstance(value, tuple) else value
