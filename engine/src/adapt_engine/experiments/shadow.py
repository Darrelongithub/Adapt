"""Shadow A/B: assign deterministically, measure both arms, promote nothing.

The experiment contract is narrow on purpose. Assignment is a pure function of
`(experiment, learner, salt)` so a learner gets the same arm on every device and
a replayed decision is comparable to the one beside it; the shadow arm is
*computed and logged*, never shown, so nothing a learner sees depends on which
arm they are in. That is what makes it a shadow rather than an experiment on
people.

`matched_checks` holds the paired numbers (pre and post, same learner, same
metric). The aggregate reports `n` beside every mean because a shadow A/B on
twenty learners is a rumour with a decimal point.
"""

from __future__ import annotations

import hashlib
import hmac
import statistics
import uuid
from datetime import datetime
from typing import Any, Final

from sqlalchemy import text
from sqlalchemy.engine import Connection

#: The salt separates experiments. It is not a secret (the arm is not a secret
#: from the host) — it is a namespace, so two experiments do not assign the same
#: learner to the same arm by construction.
DEFAULT_SALT: Final = "adapt-shadow-v1"

ARMS: Final = ("a", "b")


def arm_of(experiment_id: str, learner_id: str, *, salt: str = DEFAULT_SALT) -> str:
    """Deterministic assignment: HMAC-SHA256 of the pair, first bit decides.

    "First bit" rather than "first byte < 128" so the split is exactly 50/50 on
    any input rather than 50/50 on average.
    """
    digest = hmac.new(
        salt.encode(),
        f"{experiment_id}:{learner_id}".encode(),
        hashlib.sha256,
    ).digest()
    return ARMS[digest[0] & 1]


def assign(
    conn: Connection,
    *,
    tenant_id: uuid.UUID,
    experiment_id: str,
    learner_id: str,
    salt: str = DEFAULT_SALT,
) -> dict[str, Any]:
    """Ensure the learner has an arm; return it with whether this call made it."""
    arm = arm_of(experiment_id, learner_id, salt=salt)
    inserted = conn.execute(
        text(
            """
            INSERT INTO experiment_assignments (tenant_id, experiment_id, learner_id, arm)
            VALUES (:tenant_id, :experiment_id, :learner_id, :arm)
            ON CONFLICT (tenant_id, experiment_id, learner_id) DO NOTHING
            RETURNING arm
            """
        ),
        {
            "tenant_id": tenant_id,
            "experiment_id": experiment_id,
            "learner_id": learner_id,
            "arm": arm,
        },
    ).one_or_none()
    stored = conn.execute(
        text(
            "SELECT arm FROM experiment_assignments"
            " WHERE tenant_id = :tenant_id AND experiment_id = :experiment_id"
            "   AND learner_id = :learner_id"
        ),
        {"tenant_id": tenant_id, "experiment_id": experiment_id, "learner_id": learner_id},
    ).one()
    return {
        "experiment_id": experiment_id,
        "learner_id": learner_id,
        "arm": str(stored.arm),
        "created": inserted is not None,
        "shadow": str(stored.arm) == "b",
    }


def record_check(
    conn: Connection,
    *,
    tenant_id: uuid.UUID,
    experiment_id: str,
    learner_id: str,
    metric: str,
    value: float,
    now: datetime,
) -> dict[str, Any]:
    """One measured number for one learner in one arm."""
    assignment = assign(
        conn, tenant_id=tenant_id, experiment_id=experiment_id, learner_id=learner_id
    )
    conn.execute(
        text(
            """
            INSERT INTO matched_checks
                (tenant_id, experiment_id, learner_id, arm, metric, value, recorded_at)
            VALUES
                (:tenant_id, :experiment_id, :learner_id, :arm, :metric, :value, :now)
            """
        ),
        {
            "tenant_id": tenant_id,
            "experiment_id": experiment_id,
            "learner_id": learner_id,
            "arm": assignment["arm"],
            "metric": metric,
            "value": value,
            "now": now,
        },
    )
    return {
        "experiment_id": experiment_id,
        "learner_id": learner_id,
        "arm": assignment["arm"],
        "metric": metric,
        "value": value,
    }


def metrics(conn: Connection, *, tenant_id: uuid.UUID, experiment_id: str) -> dict[str, Any]:
    """Both arms, per metric: n, mean, and the gap with its sample size.

    No p-value is reported. With the sample sizes this will see, a p-value would
    be a number that invites a decision it cannot support; the difference and the
    count are shown so a reader can see how little is known.
    """
    rows = conn.execute(
        text(
            """
            SELECT metric, arm, value
              FROM matched_checks
             WHERE tenant_id = :tenant_id AND experiment_id = :experiment_id
            """
        ),
        {"tenant_id": tenant_id, "experiment_id": experiment_id},
    ).all()
    by_metric: dict[str, dict[str, list[float]]] = {}
    for row in rows:
        by_metric.setdefault(str(row.metric), {"a": [], "b": []})[str(row.arm)].append(
            float(row.value)
        )
    results = []
    for metric in sorted(by_metric):
        arms = by_metric[metric]
        means: dict[str, float | None] = {
            arm: (round(statistics.fmean(arms[arm]), 6) if arms[arm] else None) for arm in ARMS
        }
        summary = {arm: {"n": len(arms[arm]), "mean": means[arm]} for arm in ARMS}
        left, right = means["a"], means["b"]
        gap = round(right - left, 6) if left is not None and right is not None else None
        results.append(
            {
                "metric": metric,
                "arms": summary,
                "gap_b_minus_a": gap,
                "paired": min(len(arms["a"]), len(arms["b"])),
            }
        )
    assignments = {
        str(row.arm): int(row.n)
        for row in conn.execute(
            text(
                "SELECT arm, count(*) AS n FROM experiment_assignments"
                " WHERE tenant_id = :tenant_id AND experiment_id = :experiment_id"
                " GROUP BY arm"
            ),
            {"tenant_id": tenant_id, "experiment_id": experiment_id},
        ).all()
    }
    return {
        "experiment_id": experiment_id,
        "assignment": {arm: assignments.get(arm, 0) for arm in ARMS},
        "metrics": results,
        "note": "arm b is computed and logged, never shown; promotion is a separate gate",
    }
