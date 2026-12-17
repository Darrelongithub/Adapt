"""Consent and erasure routes.

Four calls, and the asymmetry between them is the point:

* `GET` answers what the learner has agreed to, per scope, including the scopes
  they have never been offered;
* `POST` records a decision the **learner** made, after the notice was shown;
* `POST .../withdraw` is one tap and needs no reason and no confirmation token;
* `DELETE /v1/learners/{id}` is erasure, and returns a receipt rather than a
  promise.

A nominee or supporter cannot call the first two on the learner's behalf — the
service refuses a non-learner actor and the request model has no field to name
one. That is deliberate: consent obtained from a third party is not consent.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, status
from pydantic import BaseModel, Field
from sqlalchemy.engine import Connection

from adapt_engine.api.deps import get_clock
from adapt_engine.auth.deps import (
    AuthContext,
    ingest_connection,
    require_scope,
    security_requirement,
)
from adapt_engine.clock import Clock
from adapt_engine.consent import service as consent
from adapt_engine.db.schema import LearnerIdInvalid, validate_learner_id
from adapt_engine.db.tenant import commit_before_promise
from adapt_engine.errors import ERROR_RESPONSES, AdaptError

router = APIRouter(prefix="/v1", tags=["consent"], responses=ERROR_RESPONSES)


class ConsentRecordIn(BaseModel):
    """What a notice-and-consent screen sends after the learner decides."""

    scope: str = Field(default="observe", description="One of the closed scope set")
    state: Literal["granted", "declined"]
    notice_version: str = Field(min_length=1, max_length=64)
    notice_text: str | None = Field(
        default=None,
        max_length=20_000,
        description="Optional notice body; only its SHA-256 is stored",
    )
    comprehension_check: dict[str, Any] | None = Field(
        default=None,
        description="Recorded, never gating: a score is not a licence to refuse consent",
    )
    expires_at: datetime | None = Field(
        default=None,
        description="When the grant lapses; absent means until withdrawn",
    )


class WithdrawIn(BaseModel):
    scope: str = Field(default="observe")


def _invalid(message: str, *, field: str) -> AdaptError:
    return AdaptError(
        code="payload_invalid",
        message=message,
        status_code=422,
        retryable=False,
        details={"field": field},
    )


def _learner(learner_id: str) -> str:
    try:
        return validate_learner_id(learner_id)
    except LearnerIdInvalid as exc:
        raise _invalid(str(exc), field="learner_id") from exc


@router.get(
    "/learners/{learner_id}/consent",
    operation_id="get_consent",
    dependencies=[Depends(require_scope("read_model"))],
    openapi_extra=security_requirement("read_model"),
    response_model=None,
)
def read_consent(
    learner_id: str,
    auth: Annotated[AuthContext, Depends(require_scope("read_model"))],
    conn: Annotated[Connection, Depends(ingest_connection)],
    clock: Annotated[Clock, Depends(get_clock)],
) -> dict[str, Any]:
    """Every scope, including the ones never offered."""
    learner = _learner(learner_id)
    now = clock.now().astimezone(UTC)
    # An honest read does not have to wait for a sweep: a grant whose time has
    # passed is expired in the response, and the transition is recorded here so
    # the audit trail says when the engine noticed.
    consent.expire_due(conn, tenant_id=auth.tenant_id, learner_id=learner, now=now)
    states = consent.all_scopes(conn, tenant_id=auth.tenant_id, learner_id=learner)
    commit_before_promise(conn)
    return {
        "learner_id": learner,
        "scopes": [state.as_dict() for state in states],
        "observe_granted": next(s for s in states if s.scope == "observe").granted,
    }


@router.post(
    "/learners/{learner_id}/consent",
    operation_id="record_consent",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_scope("admin"))],
    openapi_extra=security_requirement("admin"),
    response_model=None,
)
def record_consent(
    learner_id: str,
    body: ConsentRecordIn,
    auth: Annotated[AuthContext, Depends(require_scope("admin"))],
    conn: Annotated[Connection, Depends(ingest_connection)],
    clock: Annotated[Clock, Depends(get_clock)],
) -> dict[str, Any]:
    """Record one legal transition. Illegal ones are a 422, not a silent no-op."""
    learner = _learner(learner_id)
    digest = (
        hashlib.sha256(body.notice_text.encode("utf-8")).digest()
        if body.notice_text is not None
        else None
    )
    try:
        state = consent.record(
            conn,
            tenant_id=auth.tenant_id,
            learner_id=learner,
            scope=body.scope,
            state=body.state,
            notice_version=body.notice_version,
            now=clock.now().astimezone(UTC),
            notice_text_sha256=digest,
            comprehension_check=body.comprehension_check,
            expires_at=body.expires_at,
        )
    except consent.ConsentUnknownScope as exc:
        raise _invalid(str(exc), field="scope") from exc
    except consent.ConsentTransition as exc:
        raise _invalid(str(exc), field="state") from exc
    commit_before_promise(conn)
    return {"learner_id": learner, "consent": state.as_dict()}


@router.post(
    "/learners/{learner_id}/consent/withdraw",
    operation_id="withdraw_consent",
    dependencies=[Depends(require_scope("admin"))],
    openapi_extra=security_requirement("admin"),
    response_model=None,
)
def withdraw_consent(
    learner_id: str,
    auth: Annotated[AuthContext, Depends(require_scope("admin"))],
    conn: Annotated[Connection, Depends(ingest_connection)],
    clock: Annotated[Clock, Depends(get_clock)],
    body: WithdrawIn | None = None,
) -> dict[str, Any]:
    """One tap. No reason is requested; a reason box is a delay.

    What it deletes is named in the response, because a withdrawal that only
    flips a flag is not the thing the learner asked for.
    """
    learner = _learner(learner_id)
    scope = body.scope if body is not None else "observe"
    try:
        result = consent.withdraw(
            conn,
            tenant_id=auth.tenant_id,
            learner_id=learner,
            scope=scope,
            now=clock.now().astimezone(UTC),
        )
    except consent.ConsentUnknownScope as exc:
        raise _invalid(str(exc), field="scope") from exc
    except consent.ConsentTransition as exc:
        raise _invalid(str(exc), field="scope") from exc
    commit_before_promise(conn)
    return {"learner_id": learner, **result}


@router.delete(
    "/learners/{learner_id}",
    operation_id="erase_learner",
    dependencies=[Depends(require_scope("admin"))],
    openapi_extra=security_requirement("admin"),
    response_model=None,
)
def erase_learner(
    learner_id: str,
    auth: Annotated[AuthContext, Depends(require_scope("admin"))],
    conn: Annotated[Connection, Depends(ingest_connection)],
) -> dict[str, Any]:
    """Erase the learner and everything derived from them.

    The receipt is the point: "deleted" without counts is a claim, and a
    deletion that silently matched zero rows looks identical to one that worked.
    """
    learner = _learner(learner_id)
    counts = consent.erase(conn, tenant_id=auth.tenant_id, learner_id=learner)
    commit_before_promise(conn)
    return {
        "learner_id": learner,
        "erased": True,
        "deleted": counts,
    }
