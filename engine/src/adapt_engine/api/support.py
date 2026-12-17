"""Layer 3 routes: the profile, the surface, the answer and the contest.

The route set follows the four things a host must be able to do under
`ADR-001`, and nothing else:

* **Declare and read the profile.** `PUT /v1/learners/{id}/profile` is `admin`:
  which measurement regime a learner is under is not a learner setting, and the
  settings document may not name an ability score (422, by key).
* **Declare a surface.** `PUT /v1/surfaces/{surface_id}` stores what a screen can
  render. `POST /v1/decide` then reads it from `Adapt-Surface` and abstains
  `missing_requirements`, listing every field the surface did not declare.
* **Answer a suggestion.** `POST /v1/decisions/{id}/respond` with
  `accept`/`later`/`no`/`contest`. `POST /v1/adaptations/{id}/apply` is a second
  call because applying is a second decision (and the database refuses to apply
  anything nobody accepted).
* **Measure instead of scoring.** Single-case observations are written and read
  as rows with the phase and the assistance flag; annotations down-weight, never
  delete.
"""

from __future__ import annotations

import uuid
from datetime import UTC
from typing import Annotated, Any

from fastapi import APIRouter, Depends, status
from pydantic import BaseModel, Field
from sqlalchemy.engine import Connection

from adapt_engine.accessibility import contract as a11y
from adapt_engine.api.deps import get_clock
from adapt_engine.api.l2 import _learner, _require_observe
from adapt_engine.api.observe import _invalid, _refuse
from adapt_engine.auth.deps import (
    AuthContext,
    ingest_connection,
    require_scope,
    security_requirement,
)
from adapt_engine.clock import Clock
from adapt_engine.db.tenant import commit_before_promise
from adapt_engine.errors import ERROR_RESPONSES
from adapt_engine.experiments import shadow
from adapt_engine.profiles import registry as profiles
from adapt_engine.support import service as support

router = APIRouter(prefix="/v1", tags=["support"], responses=ERROR_RESPONSES)


class ProfileIn(BaseModel):
    profile: Annotated[str, Field(min_length=1, max_length=64)]
    settings: dict[str, Any] = Field(default_factory=dict)


class SurfaceIn(BaseModel):
    capabilities: dict[str, Any]


class ObservationIn(BaseModel):
    outcome: Annotated[str, Field(min_length=1, max_length=64)]
    value: Annotated[float, Field(ge=0)]
    phase: Annotated[str, Field(default="intervention", max_length=32)] = "intervention"
    target: Annotated[float | None, Field(default=None, ge=0)] = None
    trials: Annotated[int | None, Field(default=None, ge=0, le=1_000_000)] = None
    session_id: Annotated[str | None, Field(default=None, max_length=64)] = None
    assisted: bool = False
    note: Annotated[str | None, Field(default=None, max_length=2_000)] = None


class AnnotationIn(BaseModel):
    kind: Annotated[str, Field(min_length=1, max_length=32)]
    weight: Annotated[float, Field(default=0.5, gt=0, le=1)] = 0.5
    note: Annotated[str | None, Field(default=None, max_length=2_000)] = None


class ResponseIn(BaseModel):
    response: Annotated[str, Field(min_length=1, max_length=16)]
    note: Annotated[str | None, Field(default=None, max_length=2_000)] = None


class AssignIn(BaseModel):
    learner_id: Annotated[str, Field(min_length=8, max_length=64)]


class AssignmentIn(AssignIn):
    experiment_id: Annotated[str, Field(min_length=2, max_length=64)]


class CheckIn(AssignmentIn):
    metric: Annotated[str, Field(min_length=1, max_length=64)]
    value: float


# --- profile -------------------------------------------------------------


@router.get(
    "/learners/{learner_id}/profile",
    operation_id="get_profile",
    dependencies=[Depends(require_scope("read_model"))],
    openapi_extra=security_requirement("read_model"),
    response_model=None,
)
def read_profile(
    learner_id: str,
    auth: Annotated[AuthContext, Depends(require_scope("read_model"))],
    conn: Annotated[Connection, Depends(ingest_connection)],
) -> dict[str, Any]:
    learner = _learner(learner_id)
    profile = support.get_profile(conn, tenant_id=auth.tenant_id, learner_id=learner)
    commit_before_promise(conn)
    return profile


@router.put(
    "/learners/{learner_id}/profile",
    operation_id="put_profile",
    dependencies=[Depends(require_scope("admin"))],
    openapi_extra=security_requirement("admin"),
    response_model=None,
)
def write_profile(
    learner_id: str,
    body: ProfileIn,
    auth: Annotated[AuthContext, Depends(require_scope("admin"))],
    conn: Annotated[Connection, Depends(ingest_connection)],
) -> dict[str, Any]:
    learner = _learner(learner_id)
    try:
        profile = support.set_profile(
            conn,
            tenant_id=auth.tenant_id,
            learner_id=learner,
            profile=body.profile,
            settings=body.settings,
        )
    except support.UnknownProfile as exc:
        raise _invalid(
            f"unknown profile {body.profile!r}; registered: {list(profiles.PROFILE_NAMES)}",
            field="profile",
        ) from exc
    except profiles.ProfileViolation as exc:
        raise _invalid(str(exc), field=exc.key or "settings") from exc
    commit_before_promise(conn)
    return {"learner_id": learner, **profile}


# --- surfaces ------------------------------------------------------------


@router.get(
    "/surfaces/{surface_id}",
    operation_id="get_surface",
    dependencies=[Depends(require_scope("read_model"))],
    openapi_extra=security_requirement("read_model"),
    response_model=None,
)
def read_surface(
    surface_id: str,
    auth: Annotated[AuthContext, Depends(require_scope("read_model"))],
    conn: Annotated[Connection, Depends(ingest_connection)],
) -> dict[str, Any]:
    stored = support.get_surface(conn, tenant_id=auth.tenant_id, surface_id=surface_id)
    if stored is None:
        raise _refuse(
            "learner_unknown",
            f"surface {surface_id!r} has not been declared; declare it before serving to it",
            404,
            details={"surface_id": surface_id},
        )
    commit_before_promise(conn)
    return {**stored, "contract_fields": sorted(a11y.CONTRACT_FIELDS)}


@router.put(
    "/surfaces/{surface_id}",
    operation_id="put_surface",
    dependencies=[Depends(require_scope("admin"))],
    openapi_extra=security_requirement("admin"),
    response_model=None,
)
def write_surface(
    surface_id: str,
    body: SurfaceIn,
    auth: Annotated[AuthContext, Depends(require_scope("admin"))],
    conn: Annotated[Connection, Depends(ingest_connection)],
) -> dict[str, Any]:
    if not (
        surface_id[:1].isalnum() and all(char.isalnum() or char in "_.-" for char in surface_id)
    ):
        raise _invalid("letters, digits, dot, dash or underscore", field="surface_id")
    try:
        stored = support.declare_surface(
            conn,
            tenant_id=auth.tenant_id,
            surface_id=surface_id,
            capabilities=body.capabilities,
        )
    except a11y.InvalidContract as exc:
        raise _invalid(str(exc), field=exc.field) from exc
    commit_before_promise(conn)
    return stored


# --- single-case observations --------------------------------------------


@router.post(
    "/learners/{learner_id}/observations",
    operation_id="record_observation",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_scope("observe"))],
    openapi_extra=security_requirement("observe"),
    response_model=None,
)
def write_observation(
    learner_id: str,
    body: ObservationIn,
    auth: Annotated[AuthContext, Depends(require_scope("observe"))],
    conn: Annotated[Connection, Depends(ingest_connection)],
    clock: Annotated[Clock, Depends(get_clock)],
) -> dict[str, Any]:
    learner = _learner(learner_id)
    _require_observe(conn, tenant_id=auth.tenant_id, learner_id=learner, scope="cognitive_support")
    if body.outcome not in profiles.SINGLE_CASE_OUTCOMES:
        raise _invalid(
            f"unknown outcome {body.outcome!r}; ADR-001 measures "
            f"{list(profiles.SINGLE_CASE_OUTCOMES)}",
            field="outcome",
        )
    try:
        stored = support.record_observation(
            conn,
            tenant_id=auth.tenant_id,
            learner_id=learner,
            outcome=body.outcome,
            value=body.value,
            phase=body.phase,
            target=body.target,
            trials=body.trials,
            session_id=body.session_id,
            assisted=body.assisted,
            note=body.note,
            now=clock.now().astimezone(UTC),
        )
    except ValueError as exc:
        raise _invalid(str(exc), field="outcome") from exc
    commit_before_promise(conn)
    return stored


@router.get(
    "/learners/{learner_id}/observations",
    operation_id="list_observations",
    dependencies=[Depends(require_scope("read_model"))],
    openapi_extra=security_requirement("read_model"),
    response_model=None,
)
def read_observations(
    learner_id: str,
    auth: Annotated[AuthContext, Depends(require_scope("read_model"))],
    conn: Annotated[Connection, Depends(ingest_connection)],
) -> dict[str, Any]:
    learner = _learner(learner_id)
    observations = support.list_observations(conn, tenant_id=auth.tenant_id, learner_id=learner)
    commit_before_promise(conn)
    return {
        "learner_id": learner,
        "observations": observations,
        "note": (
            "independence is computed from rows with assisted = false; nothing here scores ability"
        ),
    }


@router.post(
    "/learners/{learner_id}/observations/{observation_id}/annotations",
    operation_id="annotate_observation",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_scope("observe"))],
    openapi_extra=security_requirement("observe"),
    response_model=None,
)
def write_annotation(
    learner_id: str,
    observation_id: uuid.UUID,
    body: AnnotationIn,
    auth: Annotated[AuthContext, Depends(require_scope("observe"))],
    conn: Annotated[Connection, Depends(ingest_connection)],
    clock: Annotated[Clock, Depends(get_clock)],
) -> dict[str, Any]:
    learner = _learner(learner_id)
    _require_observe(conn, tenant_id=auth.tenant_id, learner_id=learner)
    try:
        stored = support.annotate(
            conn,
            tenant_id=auth.tenant_id,
            learner_id=learner,
            observation_id=observation_id,
            kind=body.kind,
            weight=body.weight,
            note=body.note,
            now=clock.now().astimezone(UTC),
        )
    except support.UnknownObservation as exc:
        raise _refuse(
            "learner_unknown",
            "no such observation for this learner",
            404,
            details={"observation_id": str(observation_id)},
        ) from exc
    except ValueError as exc:
        raise _invalid(str(exc), field="kind") from exc
    commit_before_promise(conn)
    return stored


# --- responses and applications ------------------------------------------


@router.post(
    "/decisions/{decision_id}/respond",
    operation_id="respond_to_decision",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_scope("observe"))],
    openapi_extra=security_requirement("observe"),
    response_model=None,
)
def respond(
    decision_id: uuid.UUID,
    body: ResponseIn,
    auth: Annotated[AuthContext, Depends(require_scope("observe"))],
    conn: Annotated[Connection, Depends(ingest_connection)],
    clock: Annotated[Clock, Depends(get_clock)],
) -> dict[str, Any]:
    if body.response not in ("accept", "later", "no", "contest"):
        raise _invalid("response must be accept, later, no or contest", field="response")
    try:
        stored = support.respond_to_decision(
            conn,
            tenant_id=auth.tenant_id,
            decision_id=decision_id,
            response=body.response,
            note=body.note,
            now=clock.now().astimezone(UTC),
        )
    except LookupError as exc:
        raise _refuse(
            "learner_unknown",
            f"no decision {decision_id} for this tenant",
            404,
            details={"decision_id": str(decision_id)},
        ) from exc
    except ValueError as exc:
        raise _refuse("conflict", str(exc), 409) from exc
    commit_before_promise(conn)
    return stored


@router.post(
    "/adaptations/{adaptation_id}/apply",
    operation_id="apply_adaptation",
    dependencies=[Depends(require_scope("observe"))],
    openapi_extra=security_requirement("observe"),
    response_model=None,
)
def apply(
    adaptation_id: uuid.UUID,
    auth: Annotated[AuthContext, Depends(require_scope("observe"))],
    conn: Annotated[Connection, Depends(ingest_connection)],
    clock: Annotated[Clock, Depends(get_clock)],
) -> dict[str, Any]:
    try:
        stored = support.apply_adaptation(
            conn,
            tenant_id=auth.tenant_id,
            adaptation_id=adaptation_id,
            now=clock.now().astimezone(UTC),
        )
    except LookupError as exc:
        raise _refuse(
            "learner_unknown",
            "no adaptation to apply; an adaptation exists only after an `accept`",
            404,
            details={"adaptation_id": str(adaptation_id)},
        ) from exc
    except ValueError as exc:
        raise _refuse("conflict", str(exc), 409) from exc
    commit_before_promise(conn)
    return stored


# --- shadow experiments --------------------------------------------------


@router.post(
    "/experiments/{experiment_id}/assign",
    operation_id="assign_experiment",
    dependencies=[Depends(require_scope("observe"))],
    openapi_extra=security_requirement("observe"),
    response_model=None,
)
def assign(
    experiment_id: str,
    body: AssignIn,
    auth: Annotated[AuthContext, Depends(require_scope("observe"))],
    conn: Annotated[Connection, Depends(ingest_connection)],
) -> dict[str, Any]:
    """Assign a learner to an arm. The arm is deterministic, not sampled."""
    learner = _learner(body.learner_id)
    stored = shadow.assign(
        conn, tenant_id=auth.tenant_id, experiment_id=experiment_id, learner_id=learner
    )
    commit_before_promise(conn)
    return stored


@router.post(
    "/experiments/{experiment_id}/checks",
    operation_id="record_check",
    dependencies=[Depends(require_scope("observe"))],
    openapi_extra=security_requirement("observe"),
    response_model=None,
)
def record_check(
    experiment_id: str,
    body: CheckIn,
    auth: Annotated[AuthContext, Depends(require_scope("observe"))],
    conn: Annotated[Connection, Depends(ingest_connection)],
    clock: Annotated[Clock, Depends(get_clock)],
) -> dict[str, Any]:
    learner = _learner(body.learner_id)
    stored = shadow.record_check(
        conn,
        tenant_id=auth.tenant_id,
        experiment_id=experiment_id,
        learner_id=learner,
        metric=body.metric,
        value=body.value,
        now=clock.now().astimezone(UTC),
    )
    commit_before_promise(conn)
    return stored


@router.get(
    "/metrics/experiments/{experiment_id}",
    operation_id="experiment_metrics",
    dependencies=[Depends(require_scope("read_model"))],
    openapi_extra=security_requirement("read_model"),
    response_model=None,
)
def read_experiment(
    experiment_id: str,
    auth: Annotated[AuthContext, Depends(require_scope("read_model"))],
    conn: Annotated[Connection, Depends(ingest_connection)],
) -> dict[str, Any]:
    stored = shadow.metrics(conn, tenant_id=auth.tenant_id, experiment_id=experiment_id)
    commit_before_promise(conn)
    return stored


@router.get(
    "/metrics/support",
    operation_id="support_metrics",
    dependencies=[Depends(require_scope("read_model"))],
    openapi_extra=security_requirement("read_model"),
    response_model=None,
)
def read_metrics(
    auth: Annotated[AuthContext, Depends(require_scope("read_model"))],
    conn: Annotated[Connection, Depends(ingest_connection)],
) -> dict[str, Any]:
    stored = support.support_metrics(conn, tenant_id=auth.tenant_id)
    commit_before_promise(conn)
    return stored
