"""Layer 2a routes: probes, factors, dimensions, hypotheses, preferences, the DAG.

Seven routes, and the shape of each says something:

* **Probes are free and short.** `POST /v1/probes/start` opens a session and
  returns the practice stimulus; `POST /v1/probes/{id}/trial` scores one answer
  and returns the next. No credits move: a probe is how the engine learns what it
  needs to serve well, and charging for the measurement would bias who gets it.
* **Factors and dimensions are ranges.** There is no scalar in either response,
  because there is no scalar column behind them (0021's CHECKs).
* **Preferences return `ignored`.** A key that tries to set ability or model
  state is reported, with the reason, in the same response as the keys that were
  stored. Silence would look like success.
* **The prerequisite DAG is written by an admin**, not by a learner: it is a
  curriculum fact, and a cycle is refused with the path that would have closed.
"""

from __future__ import annotations

import uuid
from datetime import UTC
from typing import Annotated, Any

from fastapi import APIRouter, Depends, status
from pydantic import BaseModel, Field
from sqlalchemy.engine import Connection

from adapt_engine.api.deps import get_clock
from adapt_engine.api.observe import _invalid, _refuse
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
from adapt_engine.errors import ERROR_RESPONSES
from adapt_engine.l2 import service as l2
from adapt_engine.support import service as support

router = APIRouter(prefix="/v1", tags=["l2"], responses=ERROR_RESPONSES)


class ProbeStartIn(BaseModel):
    learner_id: Annotated[str, Field(min_length=8, max_length=64)]
    task_id: Annotated[str, Field(min_length=1, max_length=64)]
    nonce: Annotated[str | None, Field(default=None, max_length=64)] = None
    #: The surface this probe will be rendered on. Optional so M1 hosts keep
    #: working; when given, the accessibility contract is checked first.
    surface_id: Annotated[str | None, Field(default=None, max_length=64)] = None


class ProbeTrialIn(BaseModel):
    response: Annotated[dict[str, Any], Field(default_factory=dict)]
    latency_ms: Annotated[int | None, Field(default=None, ge=0, le=86_400_000)] = None


class PreferencesIn(BaseModel):
    preferences: dict[str, str] = Field(default_factory=dict)


class PrerequisitesIn(BaseModel):
    prerequisites: list[str] = Field(default_factory=list, max_length=64)


def _learner(learner_id: str) -> str:
    try:
        return validate_learner_id(learner_id)
    except LearnerIdInvalid as exc:
        raise _invalid(str(exc), field="learner_id") from exc


def _require_observe(
    conn: Connection, *, tenant_id: uuid.UUID, learner_id: str, scope: str = "observe"
) -> None:
    state = consent.current(conn, tenant_id=tenant_id, learner_id=learner_id, scope=scope)
    if not state.granted:
        raise _refuse(
            "not_entitled",
            (
                f"learner {learner_id} has not granted {scope} consent "
                f"(state: {state.state}); nothing was stored."
            ),
            403,
            details={"consent": scope, "learners": {learner_id: state.state}},
        )


@router.post(
    "/probes/start",
    operation_id="start_probe",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_scope("observe"))],
    openapi_extra=security_requirement("observe"),
    response_model=None,
)
def start_probe(
    body: ProbeStartIn,
    auth: Annotated[AuthContext, Depends(require_scope("observe"))],
    conn: Annotated[Connection, Depends(ingest_connection)],
    clock: Annotated[Clock, Depends(get_clock)],
) -> dict[str, Any]:
    learner = _learner(body.learner_id)
    _require_observe(conn, tenant_id=auth.tenant_id, learner_id=learner)
    # ADR-001 §4: an instrument is specified, and the surface has to be able to
    # render it. Refused before a session row exists, so a refused probe leaves
    # no half-started session behind.
    match = support.check_surface(
        conn, tenant_id=auth.tenant_id, surface_id=body.surface_id, requirement="probe"
    )
    if not match.ok:
        raise _invalid(
            f"this surface cannot render the probe: it does not declare {', '.join(match.missing)}",
            field="surface_id",
        )
    try:
        result = l2.start_probe(
            conn,
            tenant_id=auth.tenant_id,
            learner_id=learner,
            task_id=body.task_id,
            nonce=body.nonce,
            now=clock.now().astimezone(UTC),
        )
    except LookupError as exc:
        raise _invalid(f"unknown probe task {body.task_id!r}", field="task_id") from exc
    commit_before_promise(conn)
    return result


@router.post(
    "/probes/{session_id}/trial",
    operation_id="probe_trial",
    dependencies=[Depends(require_scope("observe"))],
    openapi_extra=security_requirement("observe"),
    response_model=None,
)
def submit_trial(
    session_id: str,
    body: ProbeTrialIn,
    auth: Annotated[AuthContext, Depends(require_scope("observe"))],
    conn: Annotated[Connection, Depends(ingest_connection)],
    clock: Annotated[Clock, Depends(get_clock)],
) -> dict[str, Any]:
    try:
        result = l2.probe_trial(
            conn,
            tenant_id=auth.tenant_id,
            session_id=session_id,
            response=body.response,
            latency_ms=body.latency_ms,
            now=clock.now().astimezone(UTC),
        )
    except LookupError as exc:
        raise _refuse(
            "learner_unknown",
            "no such probe session for this tenant",
            404,
            details={"session_id": session_id},
        ) from exc
    except ValueError as exc:
        raise _refuse("conflict", str(exc), 409, details={"session_id": session_id}) from exc
    commit_before_promise(conn)
    return result


@router.get(
    "/learners/{learner_id}/factors",
    operation_id="learners_factors",
    dependencies=[Depends(require_scope("read_model"))],
    openapi_extra=security_requirement("read_model"),
    response_model=None,
)
def read_factors(
    learner_id: str,
    auth: Annotated[AuthContext, Depends(require_scope("read_model"))],
    conn: Annotated[Connection, Depends(ingest_connection)],
) -> dict[str, Any]:
    learner = _learner(learner_id)
    factors = l2.factors_for(conn, tenant_id=auth.tenant_id, learner_id=learner)
    commit_before_promise(conn)
    return {
        "learner_id": learner,
        "factors": factors,
        "note": "ranges, never scores; a factor with no probe evidence is absent",
    }


@router.get(
    "/learners/{learner_id}/dimensions",
    operation_id="learners_dimensions",
    dependencies=[Depends(require_scope("read_model"))],
    openapi_extra=security_requirement("read_model"),
    response_model=None,
)
def read_dimensions(
    learner_id: str,
    auth: Annotated[AuthContext, Depends(require_scope("read_model"))],
    conn: Annotated[Connection, Depends(ingest_connection)],
    clock: Annotated[Clock, Depends(get_clock)],
) -> dict[str, Any]:
    learner = _learner(learner_id)
    dimensions = l2.rebuild_dimensions(
        conn,
        tenant_id=auth.tenant_id,
        learner_id=learner,
        now=clock.now().astimezone(UTC),
    )
    commit_before_promise(conn)
    return {
        "learner_id": learner,
        "dimensions": dimensions,
        "note": "calibration is null until a predicted probability exists to score",
    }


@router.get(
    "/learners/{learner_id}/hypotheses",
    operation_id="learners_hypotheses",
    dependencies=[Depends(require_scope("read_model"))],
    openapi_extra=security_requirement("read_model"),
    response_model=None,
)
def read_hypotheses(
    learner_id: str,
    auth: Annotated[AuthContext, Depends(require_scope("read_model"))],
    conn: Annotated[Connection, Depends(ingest_connection)],
    clock: Annotated[Clock, Depends(get_clock)],
) -> dict[str, Any]:
    learner = _learner(learner_id)
    items = l2.refresh_hypotheses(
        conn,
        tenant_id=auth.tenant_id,
        learner_id=learner,
        now=clock.now().astimezone(UTC),
    )
    commit_before_promise(conn)
    return {"learner_id": learner, "hypotheses": items}


@router.get(
    "/learners/{learner_id}/preferences",
    operation_id="get_preferences",
    dependencies=[Depends(require_scope("read_model"))],
    openapi_extra=security_requirement("read_model"),
    response_model=None,
)
def read_preferences(
    learner_id: str,
    auth: Annotated[AuthContext, Depends(require_scope("read_model"))],
    conn: Annotated[Connection, Depends(ingest_connection)],
) -> dict[str, Any]:
    learner = _learner(learner_id)
    stored = l2.preferences_for(conn, tenant_id=auth.tenant_id, learner_id=learner)
    commit_before_promise(conn)
    return {
        "learner_id": learner,
        "preferences": stored,
        "ignored": [],
        "note": "preferences change what is offered, never what is believed",
    }


@router.put(
    "/learners/{learner_id}/preferences",
    operation_id="put_preferences",
    dependencies=[Depends(require_scope("observe"))],
    openapi_extra=security_requirement("observe"),
    response_model=None,
)
def write_preferences(
    learner_id: str,
    body: PreferencesIn,
    auth: Annotated[AuthContext, Depends(require_scope("observe"))],
    conn: Annotated[Connection, Depends(ingest_connection)],
    clock: Annotated[Clock, Depends(get_clock)],
) -> dict[str, Any]:
    learner = _learner(learner_id)
    _require_observe(conn, tenant_id=auth.tenant_id, learner_id=learner)
    result = l2.set_preferences(
        conn,
        tenant_id=auth.tenant_id,
        learner_id=learner,
        preferences=body.preferences,
        now=clock.now().astimezone(UTC),
    )
    commit_before_promise(conn)
    return {"learner_id": learner, **result}


@router.put(
    "/skills/{skill}/prerequisites",
    operation_id="put_prerequisites",
    dependencies=[Depends(require_scope("admin"))],
    openapi_extra=security_requirement("admin"),
    response_model=None,
)
def write_prerequisites(
    skill: str,
    body: PrerequisitesIn,
    auth: Annotated[AuthContext, Depends(require_scope("admin"))],
    conn: Annotated[Connection, Depends(ingest_connection)],
) -> dict[str, Any]:
    if not (skill[:1].isalpha() and all(char.isalnum() or char in "_.-" for char in skill)):
        raise _invalid("must be letters, digits, dot, dash or underscore", field="skill")
    try:
        result = l2.set_prerequisites(
            conn,
            tenant_id=auth.tenant_id,
            skill=skill,
            prerequisites=body.prerequisites,
        )
    except l2.PrerequisiteCycle as exc:
        raise _invalid(
            "this edge would make the prerequisite graph circular: " + " -> ".join(exc.path),
            field="prerequisites",
        ) from exc
    commit_before_promise(conn)
    return result


__all__ = ["router"]
