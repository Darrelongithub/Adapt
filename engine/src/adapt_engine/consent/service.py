"""Consent: the append-only record, the projection, and the two destructive paths.

The rules this module holds are the ones a learner can rely on:

* **A transition is a row.** `granted` is never updated in place; a later
  `withdrawn` is another row. The projection (`learner_consent_current`) exists
  for the RLS policy and is derived, not authoritative.
* **Absence is not consent.** A learner with no row is `not_offered`, which
  behaves exactly like `declined` for serving and for the database gate.
* **A supporter cannot consent.** `nominee_supporter_id` may be recorded, and
  `supporter_scope` records what they may *not* do. The service refuses a
  supporter actor outright; the supported person's own tap is the only grant.
* **Withdrawal is one tap, and it deletes.** No reason, no confirmation token,
  no grace period: the events and derived estimates for that learner are removed
  in the same transaction that records the withdrawal, and prior decisions are
  marked `consent_invalidated_at` rather than rewritten (the audit log is
  append-only).
* **A plan survives withdrawal.** `learning_plans` is deliberately separate so a
  learner can stop being observed and keep the plan they are working through.
  Full erasure deletes it, because erasure is "everything".
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Connection

#: Every purpose a learner can consent to separately.
SCOPES: tuple[str, ...] = (
    "observe",
    "adapt",
    "semantic_extract",
    "cognitive_support",
    "shadow_experiment",
    "model_training",
)

#: The append-only state vocabulary.
STATES: tuple[str, ...] = (
    "not_offered",
    "declined",
    "granted",
    "expired",
    "withdrawn",
)

#: What a caller may ask for. `not_offered` is the absence of a row, and
#: `expired`/`withdrawn` are earned, never requested.
REQUESTABLE: tuple[str, ...] = ("granted", "declined")

#: The legal transitions. `granted -> granted` is a reconfirmation, not a no-op:
#: it records that the notice was shown again and accepted.
TRANSITIONS: dict[str, tuple[str, ...]] = {
    "not_offered": ("granted", "declined"),
    "declined": ("granted",),
    "granted": ("granted",),
    "expired": ("granted",),
    "withdrawn": ("granted",),
}


class ConsentTransition(ValueError):
    """A state change the record does not allow."""


class ConsentUnknownScope(ValueError):
    """A scope outside the closed vocabulary."""


@dataclass(frozen=True)
class ConsentState:
    """The effective current state for one (learner, scope)."""

    learner_id: str
    scope: str
    state: str
    expires_at: datetime | None
    updated_at: datetime | None
    notice_version: str | None

    @property
    def granted(self) -> bool:
        return self.state == "granted"

    def as_dict(self) -> dict[str, Any]:
        return {
            "scope": self.scope,
            "state": self.state,
            "expires_at": None if self.expires_at is None else self.expires_at.isoformat(),
            "updated_at": None if self.updated_at is None else self.updated_at.isoformat(),
            "notice_version": self.notice_version,
        }


def _scope(value: str) -> str:
    if value not in SCOPES:
        raise ConsentUnknownScope(f"unknown consent scope {value!r}")
    return value


def _row_to_state(row: Any, *, learner_id: str, scope: str) -> ConsentState:
    return ConsentState(
        learner_id=learner_id,
        scope=scope,
        state=str(row.state),
        expires_at=row.expires_at,
        updated_at=row.updated_at,
        notice_version=getattr(row, "notice_version", None),
    )


def current(
    conn: Connection, *, tenant_id: uuid.UUID, learner_id: str, scope: str = "observe"
) -> ConsentState:
    """The projection's state, with expiry applied on read.

    Expiry is applied here *and* in the RLS policy. The policy is what makes the
    gate true; this is what makes the response honest before a sweep has written
    the `system_expiry` row.
    """
    _scope(scope)
    row = conn.execute(
        text(
            """
            SELECT c.state, c.expires_at, c.updated_at, l.notice_version
              FROM learner_consent_current c
              LEFT JOIN LATERAL (
                    SELECT notice_version
                      FROM learner_consents
                     WHERE tenant_id = c.tenant_id
                       AND learner_id = c.learner_id
                       AND scope = c.scope
                     ORDER BY created_at DESC, id DESC
                     LIMIT 1
              ) l ON true
             WHERE c.tenant_id = :tenant_id
               AND c.learner_id = :learner_id
               AND c.scope = :scope
            """
        ),
        {"tenant_id": tenant_id, "learner_id": learner_id, "scope": scope},
    ).one_or_none()
    if row is None:
        return ConsentState(
            learner_id=learner_id,
            scope=scope,
            state="not_offered",
            expires_at=None,
            updated_at=None,
            notice_version=None,
        )
    state = _row_to_state(row, learner_id=learner_id, scope=scope)
    if state.state == "granted" and state.expires_at is not None:
        # The clock is the database's for this comparison: the policy uses
        # `now()` too, and two clocks would let a response say "granted" for a
        # row the gate already refuses.
        expired = conn.execute(
            text("SELECT :at <= now() AS expired"), {"at": state.expires_at}
        ).scalar_one()
        if expired:
            return ConsentState(
                learner_id=learner_id,
                scope=scope,
                state="expired",
                expires_at=state.expires_at,
                updated_at=state.updated_at,
                notice_version=state.notice_version,
            )
    return state


def all_scopes(conn: Connection, *, tenant_id: uuid.UUID, learner_id: str) -> list[ConsentState]:
    return [
        current(conn, tenant_id=tenant_id, learner_id=learner_id, scope=scope) for scope in SCOPES
    ]


def record(
    conn: Connection,
    *,
    tenant_id: uuid.UUID,
    learner_id: str,
    scope: str,
    state: str,
    notice_version: str,
    now: datetime,
    notice_text_sha256: bytes | None = None,
    comprehension_check: dict[str, Any] | None = None,
    expires_at: datetime | None = None,
    actor_kind: str = "learner",
) -> ConsentState:
    """Append one consent row, after checking the transition is legal."""
    _scope(scope)
    if state not in REQUESTABLE:
        raise ConsentTransition(f"a caller may ask for 'granted' or 'declined', not {state!r}")
    if actor_kind != "learner":
        raise ConsentTransition("only the learner may record a consent decision")
    existing = current(conn, tenant_id=tenant_id, learner_id=learner_id, scope=scope)
    if state not in TRANSITIONS[existing.state]:
        raise ConsentTransition(
            f"cannot move consent scope {scope!r} from {existing.state!r} to {state!r}"
        )

    conn.execute(
        text(
            """
            INSERT INTO learner_consents
                (tenant_id, learner_id, scope, state, notice_version,
                 notice_text_sha256, comprehension_check, actor_kind, created_at,
                 expires_at, reconfirmed_at)
            VALUES
                (:tenant_id, :learner_id, :scope, :state, :notice_version,
                 :digest, CAST(:comprehension AS jsonb), :actor_kind, :now,
                 :expires_at,
                 CASE WHEN :state = 'granted' THEN :now ELSE NULL END)
            """
        ),
        {
            "tenant_id": tenant_id,
            "learner_id": learner_id,
            "scope": scope,
            "state": state,
            "notice_version": notice_version,
            "digest": notice_text_sha256,
            "comprehension": _json(comprehension_check or {}),
            "actor_kind": actor_kind,
            "now": now,
            "expires_at": expires_at,
        },
    )
    return current(conn, tenant_id=tenant_id, learner_id=learner_id, scope=scope)


def withdraw(
    conn: Connection,
    *,
    tenant_id: uuid.UUID,
    learner_id: str,
    scope: str,
    now: datetime,
    notice_version: str = "withdrawal",
) -> dict[str, Any]:
    """One tap: record `withdrawn`, then delete the data the scope covers.

    The row is written before the deletion so the deletion has a recorded basis
    even if it fails halfway; both are in the caller's transaction, so they
    commit or roll back together.
    """
    _scope(scope)
    existing = current(conn, tenant_id=tenant_id, learner_id=learner_id, scope=scope)
    if existing.state == "withdrawn":
        raise ConsentTransition("consent for this scope is already withdrawn")
    conn.execute(
        text(
            """
            INSERT INTO learner_consents
                (tenant_id, learner_id, scope, state, notice_version, actor_kind,
                 created_at)
            VALUES (:tenant_id, :learner_id, :scope, 'withdrawn', :notice, 'learner', :now)
            """
        ),
        {
            "tenant_id": tenant_id,
            "learner_id": learner_id,
            "scope": scope,
            "notice": notice_version,
            "now": now,
        },
    )

    erased: dict[str, Any] = {}
    if scope in ("observe", "adapt"):
        erased = dict(
            conn.execute(
                text("SELECT adapt_withdraw_observe(:tenant, :learner, :at) AS result"),
                {"tenant": tenant_id, "learner": learner_id, "at": now},
            ).scalar_one()
        )
    return {"scope": scope, "state": "withdrawn", **erased}


def erase(conn: Connection, *, tenant_id: uuid.UUID, learner_id: str) -> dict[str, Any]:
    """Everything about this learner, deleted; counts returned as the receipt."""
    result = conn.execute(
        text("SELECT adapt_erase_learner(:tenant, :learner) AS result"),
        {"tenant": tenant_id, "learner": learner_id},
    ).scalar_one()
    return dict(result)


def expire_due(conn: Connection, *, tenant_id: uuid.UUID, learner_id: str, now: datetime) -> int:
    """Append `system_expiry` rows for granted consents whose time has passed.

    Returns how many transitions were written. The projection is updated by the
    same trigger; this exists so a read does not have to pretend the state is
    static, and so an audit can see when the engine stopped relying on a grant.
    """
    rows = conn.execute(
        text(
            """
            SELECT c.scope, l.notice_version
              FROM learner_consent_current c
              LEFT JOIN LATERAL (
                    SELECT notice_version
                      FROM learner_consents
                     WHERE tenant_id = c.tenant_id
                       AND learner_id = c.learner_id
                       AND scope = c.scope
                     ORDER BY created_at DESC, id DESC
                     LIMIT 1
              ) l ON true
             WHERE c.tenant_id = :tenant_id
               AND c.learner_id = :learner_id
               AND c.state = 'granted'
               AND c.expires_at IS NOT NULL
               AND c.expires_at <= :now
            """
        ),
        {"tenant_id": tenant_id, "learner_id": learner_id, "now": now},
    ).all()
    for row in rows:
        conn.execute(
            text(
                """
                INSERT INTO learner_consents
                    (tenant_id, learner_id, scope, state, notice_version,
                     actor_kind, created_at)
                VALUES (:tenant_id, :learner_id, :scope, 'expired', :notice,
                        'system_expiry', :now)
                """
            ),
            {
                "tenant_id": tenant_id,
                "learner_id": learner_id,
                "scope": row.scope,
                "notice": row.notice_version,
                "now": now,
            },
        )
    return len(rows)


def _json(value: Any) -> str:
    import json

    return json.dumps(value, sort_keys=True)


__all__ = [
    "REQUESTABLE",
    "SCOPES",
    "STATES",
    "TRANSITIONS",
    "ConsentState",
    "ConsentTransition",
    "ConsentUnknownScope",
    "all_scopes",
    "current",
    "erase",
    "expire_due",
    "record",
    "withdraw",
]
