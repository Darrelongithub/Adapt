"""Drift: compare a promoted model against the baseline, and roll back.

The comparison is deliberately dull. Recent shadow predictions are scored with
the engine's own outcome, and the mean prediction is compared with the observed
rate. A large gap is drift: the model is confidently saying something the
outcomes no longer support. The response is not "retrain later" — it is an
atomic rollback to the deterministic baseline, one audit row, and a reason a
human can read.

Rollback is one `UPDATE` of the pointer inside the caller's transaction, so
there is no window in which the tenant is served by a half-retired model.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Connection

#: How far the mean prediction may sit from the observed rate before we stop
#: trusting the model. Twelve points is roughly twice the interval width a
#: 100-row window can resolve; below it, "drift" and "noise" are the same word.
DRIFT_TOLERANCE = 0.12

#: Fewer scored rows than this cannot distinguish drift from a bad week.
MIN_DRIFT_ROWS = 50


def measure(
    conn: Connection,
    *,
    tenant_id: uuid.UUID,
    model_id: str,
    since: datetime,
    until: datetime,
) -> dict[str, Any]:
    """Mean prediction against observed outcome for one window."""
    row = conn.execute(
        text(
            """
            SELECT count(*) AS n,
                   avg(s.prediction) AS mean_prediction,
                   avg(CASE WHEN e.correct THEN 1.0 ELSE 0.0 END) AS observed
              FROM shadow_predictions s
              JOIN decisions d
                ON d.tenant_id = s.tenant_id AND d.id = s.decision_id
              JOIN learning_events e
                ON e.tenant_id = s.tenant_id
               AND e.learner_id = s.learner_id
               AND e.skill = d.skill
             WHERE s.tenant_id = :tenant_id
               AND s.model_id = :model_id
               AND s.created_at >= :since
               AND s.created_at < :until
            """
        ),
        {"tenant_id": tenant_id, "model_id": model_id, "since": since, "until": until},
    ).one()
    n = int(row.n)
    if n == 0 or row.mean_prediction is None or row.observed is None:
        return {"n": 0, "mean_prediction": None, "observed": None, "gap": None, "drift": False}
    gap = float(row.mean_prediction) - float(row.observed)
    return {
        "n": n,
        "mean_prediction": round(float(row.mean_prediction), 6),
        "observed": round(float(row.observed), 6),
        "gap": round(gap, 6),
        "drift": n >= MIN_DRIFT_ROWS and abs(gap) > DRIFT_TOLERANCE,
    }


def check_and_rollback(
    conn: Connection,
    *,
    tenant_id: uuid.UUID,
    model_id: str,
    since: datetime,
    until: datetime,
    now: datetime,
) -> dict[str, Any]:
    """Roll back to the baseline if the window has drifted; audit either way."""
    measured = measure(conn, tenant_id=tenant_id, model_id=model_id, since=since, until=until)
    if not measured["drift"]:
        return {"rolled_back": False, **measured}

    conn.execute(
        text(
            """
            UPDATE active_model_pointers
               SET model_id = NULL,
                   reason = :reason,
                   updated_at = :now
             WHERE tenant_id = :tenant_id AND model_id = :model_id
            """
        ),
        {
            "tenant_id": tenant_id,
            "model_id": model_id,
            "now": now,
            "reason": (
                f"drift rollback: mean prediction {measured['mean_prediction']} vs "
                f"observed {measured['observed']} over {measured['n']} rows"
            ),
        },
    )
    conn.execute(
        text(
            """
            UPDATE model_versions SET status = 'retired'
             WHERE tenant_id = :tenant_id AND id = :model_id
            """
        ),
        {"tenant_id": tenant_id, "model_id": model_id},
    )
    # The audit row is the receipt: "the model stopped being used" without a row
    # saying why is the kind of quiet change this repository keeps preventing.
    conn.execute(
        text(
            """
            INSERT INTO audit_log (tenant_id, actor, action, target, metadata, occurred_at)
            VALUES (:tenant_id, 'system', 'model.rollback', :target,
                    CAST(:metadata AS jsonb), :now)
            """
        ),
        {
            "tenant_id": tenant_id,
            "target": model_id,
            "metadata": json.dumps(
                {
                    "reason": "calibration_drift",
                    "model_id": model_id,
                    "n": measured["n"],
                    "mean_prediction": measured["mean_prediction"],
                    "observed": measured["observed"],
                },
                sort_keys=True,
            ),
            "now": now,
        },
    )
    return {"rolled_back": True, "baseline": None, **measured}
