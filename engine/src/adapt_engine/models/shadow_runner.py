"""Shadow runner: a candidate predicts, nothing a learner sees changes.

The runner is the only writer of `shadow_predictions`, and its contract is a
single sentence: **it reads the same frozen inputs a decision used and stores
what the candidate would have said.** It never touches the served body, never
reserves a credit, and never blocks a request — a shadow that can slow a
decision down is a shadow the host will switch off.

`active_model` is separate on purpose. A promoted model is not "the shadow that
won"; it is a row in `active_model_pointers`, and `None` there means the
deterministic baseline — which is the state every tenant starts in and the state
drift rollback returns to.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Connection

from adapt_engine.models import runtime


def register(
    conn: Connection,
    *,
    tenant_id: uuid.UUID,
    model: runtime.Model,
    coefficients: dict[str, float],
    trained_on: int,
    artifact_bytes: int = 0,
    gate_report: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Record a candidate. Registering is not promoting: status starts at `candidate`."""
    row = conn.execute(
        text(
            """
            INSERT INTO model_versions
                (tenant_id, id, kind, artifact_sha256, artifact_bytes, coefficients,
                 feature_names, trained_on, gate_report, status)
            VALUES
                (:tenant_id, :id, :kind, :sha, :bytes, CAST(:coefficients AS jsonb),
                 CAST(:features AS text[]), :trained_on,
                 CAST(:gate AS jsonb), 'candidate')
            ON CONFLICT (tenant_id, id) DO UPDATE
               SET coefficients = EXCLUDED.coefficients,
                   artifact_sha256 = EXCLUDED.artifact_sha256,
                   artifact_bytes = EXCLUDED.artifact_bytes,
                   trained_on = EXCLUDED.trained_on,
                   gate_report = EXCLUDED.gate_report
            RETURNING id, status, kind
            """
        ),
        {
            "tenant_id": tenant_id,
            "id": model.id,
            "kind": model.kind,
            "sha": model.sha256,
            "bytes": artifact_bytes,
            "coefficients": json.dumps(coefficients, sort_keys=True),
            "features": list(model.features),
            "trained_on": trained_on,
            "gate": None if gate_report is None else json.dumps(gate_report, sort_keys=True),
        },
    ).one()
    return {"id": str(row.id), "kind": str(row.kind), "status": str(row.status)}


def load(conn: Connection, *, tenant_id: uuid.UUID, model_id: str) -> runtime.Model | None:
    row = conn.execute(
        text(
            "SELECT id, kind, feature_names, coefficients, artifact_sha256"
            "  FROM model_versions WHERE tenant_id = :tenant_id AND id = :model_id"
        ),
        {"tenant_id": tenant_id, "model_id": model_id},
    ).one_or_none()
    if row is None:
        return None
    coefficients = row.coefficients or {}
    return runtime.Model(
        id=str(row.id),
        kind=str(row.kind),
        features=tuple(row.feature_names),
        coefficients={name: float(value) for name, value in coefficients.items()},
        sha256=bytes(row.artifact_sha256),
    )


def predict_and_store(
    conn: Connection,
    *,
    tenant_id: uuid.UUID,
    model_id: str,
    learner_id: str,
    features: dict[str, float],
    now: datetime,
    decision_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    """Compute and store one shadow prediction. Zero credits, zero effect."""
    model = load(conn, tenant_id=tenant_id, model_id=model_id)
    if model is None:
        raise LookupError(model_id)
    prediction = runtime.predict(model, features)
    conn.execute(
        text(
            """
            INSERT INTO shadow_predictions
                (tenant_id, model_id, learner_id, decision_id, prediction, features, created_at)
            VALUES
                (:tenant_id, :model_id, :learner_id, :decision_id, :prediction,
                 CAST(:features AS jsonb), :now)
            """
        ),
        {
            "tenant_id": tenant_id,
            "model_id": model_id,
            "learner_id": learner_id,
            "decision_id": decision_id,
            "prediction": prediction,
            "features": json.dumps(features, sort_keys=True),
            "now": now,
        },
    )
    return {
        "model_id": model_id,
        "learner_id": learner_id,
        "prediction": prediction,
        "served": False,
    }


def active_model(conn: Connection, *, tenant_id: uuid.UUID) -> str | None:
    """The model a tenant is served by, or `None` for the deterministic baseline."""
    row = conn.execute(
        text("SELECT model_id FROM active_model_pointers WHERE tenant_id = :tenant_id"),
        {"tenant_id": tenant_id},
    ).one_or_none()
    return None if row is None or row.model_id is None else str(row.model_id)


def promote(
    conn: Connection,
    *,
    tenant_id: uuid.UUID,
    model_id: str,
    gate_report: dict[str, Any],
    now: datetime,
) -> dict[str, Any]:
    """Point the tenant at a model **only if the gate report says promotable**.

    The database also refuses `status = 'active'` without a report; this function
    is where the report is read, because "the row has a report" and "the report
    passed" are different claims.
    """
    if not gate_report.get("promotable"):
        raise ValueError("the gate report does not allow promotion")
    conn.execute(
        text(
            """
            UPDATE model_versions
               SET status = 'active', gate_report = CAST(:gate AS jsonb),
                   promoted_at = :now
             WHERE tenant_id = :tenant_id AND id = :model_id
            """
        ),
        {
            "tenant_id": tenant_id,
            "model_id": model_id,
            "gate": json.dumps(gate_report, sort_keys=True),
            "now": now,
        },
    )
    conn.execute(
        text(
            """
            INSERT INTO active_model_pointers (tenant_id, model_id, reason, updated_at)
            VALUES (:tenant_id, :model_id, :reason, :now)
            ON CONFLICT (tenant_id) DO UPDATE
               SET model_id = EXCLUDED.model_id,
                   reason = EXCLUDED.reason,
                   updated_at = EXCLUDED.updated_at
            """
        ),
        {
            "tenant_id": tenant_id,
            "model_id": model_id,
            "reason": "promotion gate passed",
            "now": now,
        },
    )
    return {"tenant_id": str(tenant_id), "model_id": model_id, "active": True}
