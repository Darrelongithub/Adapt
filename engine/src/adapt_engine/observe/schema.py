"""Event validation: an allowlist, not a filter.

AGENT_M1 §2 says "any key outside the allowlist is rejected, not ignored, and
the error names the key". That is a stronger rule than it looks: silently
dropping an unknown key is how a host ships `learner_email` for six months
before anyone notices it was never stored, and it is also how a typo in
`latency_ms` turns into a validity flag that never fires.

So this module is deliberately paranoid and deliberately small:

* the field names are a closed set, and the rejection names what it did not
  recognise (up to a few, never the value);
* every value is checked for *shape*, not just type — a `learner_id` that looks
  like an email is refused by the same rule the learner route uses;
* nothing here touches the database. It is pure, so the same checks can run in
  a test, in the route, and later in an SDK's local validation.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field

from adapt_engine.db.schema import LearnerIdInvalid, validate_learner_id
from adapt_engine.observe import firewall

#: Required on every event (AGENT_M1 §2).
REQUIRED_FIELDS: frozenset[str] = frozenset({"learner_id", "skill", "item_id", "correct", "ts"})

#: Optional on every event. `decision_id` is the one that matters most: without
#: it the engine can never score its own recommendations.
OPTIONAL_FIELDS: frozenset[str] = frozenset(
    {
        "response",
        "latency_ms",
        "session_id",
        "device",
        "input_mode",
        "hint_used",
        "assisted",
        "difficulty_band",
        "decision_id",
        "seq",
        # MEASUREMENT §4's sixth flag, reachable since 0018. Optional: an M1
        # host that never sends it keeps working, and absent means "not
        # reported", never "visible".
        "tab_hidden",
        # Layer 1 (0020): every one of these is optional and defaulted, so the
        # M1 payload keeps working byte for byte.
        "event_type",
        "input_modality",
        "access_context",
        "outcome_kind",
        "outcome_value",
        "descriptors",
        "extraction_source",
        "adapter_id",
    }
)

ALLOWED_FIELDS: frozenset[str] = REQUIRED_FIELDS | OPTIONAL_FIELDS

#: A batch is at most this many events (INTEGRATION §6: 413 payload_too_large).
MAX_EVENTS = 500

#: And at most this many bytes of body, before parsing.
MAX_BODY_BYTES = 1_000_000

#: How far in the future a client clock may be. Beyond this the event cannot be
#: placed in a partition window with any confidence.
FUTURE_TOLERANCE = timedelta(minutes=5)

#: And how far back. Older than this, retention has probably already run.
EARLIEST = timedelta(days=400)

#: free text the learner typed is hashed, never stored (see observe/service.py).
MAX_RESPONSE_LENGTH = 4096

#: The closed event-type vocabulary (Layer 1). `attempt` is the M1 default.
EVENT_TYPES: tuple[str, ...] = (
    "attempt",
    "decision",
    "revision",
    "strategy_switch",
    "hint_or_prompt",
    "confidence_report",
    "stop_or_break",
)

#: The two that are trials. Everything else is behaviour, context or a report.
SCORED_EVENT_TYPES: frozenset[str] = frozenset({"attempt", "revision"})

#: How the learner produced the response. Scoped per modality rather than
#: globally, because 300 ms means different things to a switch and to a keyboard.
MODALITIES: tuple[str, ...] = (
    "touch",
    "keyboard",
    "mouse",
    "audio",
    "symbol",
    "switch",
    "partner_assisted",
)

#: How the outcome is known: the host scored it, reported it, or it is unscored.
OUTCOME_KINDS: tuple[str, ...] = ("correct", "partial", "incorrect", "unscored", "reported")

#: Where the structured fields came from. `transient_semantic` means raw text or
#: audio was converted in memory and never reached storage (see adapters/).
EXTRACTION_SOURCES: tuple[str, ...] = ("deterministic", "transient_semantic")

#: How much raw text the transient adapter may accept before it is refused.
MAX_TRANSIENT_TEXT = 4096


class EventInvalid(ValueError):
    """A batch the API refuses, with the index and field that caused it."""

    def __init__(self, index: int, field_name: str, detail: str) -> None:
        super().__init__(f"event {index}: {field_name}: {detail}")
        self.index = index
        self.field_name = field_name
        self.detail = detail


@dataclass(frozen=True)
class Event:
    """One validated learning event, ready to store."""

    learner_id: str
    skill: str
    item_id: str
    correct: bool
    ts: datetime
    seq: int | None = None
    session_id: str | None = None
    device: str | None = None
    input_mode: str | None = None
    latency_ms: int | None = None
    hint_used: bool = False
    assisted: bool = False
    difficulty_band: str | None = None
    decision_id: str | None = None
    tab_hidden: bool = False
    response_digest: bytes | None = None
    response_length: int | None = None
    flags: tuple[str, ...] = field(default_factory=tuple)
    # --- Layer 1 (0020) ---------------------------------------------------
    event_type: str = "attempt"
    input_modality: str | None = None
    access_context: dict[str, str] | None = None
    outcome_kind: str | None = None
    outcome_value: float | None = None
    descriptors: tuple[str, ...] = field(default_factory=tuple)
    extraction_source: str | None = None
    adapter_id: str | None = None

    @property
    def scored(self) -> bool:
        """Whether this event may move a mastery estimate.

        A `confidence_report` is evidence about the learner's judgement, a
        `stop_or_break` is a session fact, and a `strategy_switch` is a
        behaviour — none of them is a trial. They are stored (the layer-2 model
        needs them) and kept out of `learner_mastery (n, k)`.
        """
        return self.event_type in SCORED_EVENT_TYPES

    @property
    def dedupe_key(self) -> tuple[str, str, int] | None:
        """Event-level identity, when the host gave us one."""
        if self.seq is None or self.session_id is None:
            return None
        return (self.learner_id, self.session_id, self.seq)


def _require_str(raw: dict[str, Any], name: str, index: int, *, lo: int, hi: int) -> str:
    value = raw.get(name)
    if not isinstance(value, str):
        raise EventInvalid(index, name, "must be a string")
    if not lo <= len(value) <= hi:
        raise EventInvalid(index, name, f"must be {lo}-{hi} characters")
    return value


def _optional_str(raw: dict[str, Any], name: str, index: int, *, hi: int) -> str | None:
    value = raw.get(name)
    if value is None:
        return None
    if not isinstance(value, str):
        raise EventInvalid(index, name, "must be a string")
    if len(value) > hi:
        raise EventInvalid(index, name, f"must be at most {hi} characters")
    return value


def parse_event(raw: object, *, index: int, now: datetime) -> Event:
    """Validate one event dict, or raise :class:`EventInvalid`."""
    if not isinstance(raw, dict):
        raise EventInvalid(index, "event", "must be an object")

    unknown = sorted(set(raw) - ALLOWED_FIELDS)
    if unknown:
        raise EventInvalid(index, "keys", "unknown field(s): " + ", ".join(unknown))

    missing = sorted(REQUIRED_FIELDS - set(raw))
    if missing:
        raise EventInvalid(index, "keys", "missing field(s): " + ", ".join(missing))

    learner_id = _require_str(raw, "learner_id", index, lo=8, hi=64)
    try:
        validate_learner_id(learner_id)
    except LearnerIdInvalid as exc:
        raise EventInvalid(index, "learner_id", str(exc)) from exc

    skill = _require_str(raw, "skill", index, lo=1, hi=64)
    if not (skill[0].isalpha() and all(char.isalnum() or char in "_.-" for char in skill)):
        raise EventInvalid(index, "skill", "must be letters, digits, dot, dash or underscore")

    item_id = _require_str(raw, "item_id", index, lo=1, hi=128)

    correct = raw.get("correct")
    if not isinstance(correct, bool):
        raise EventInvalid(index, "correct", "must be true or false")

    ts = raw.get("ts")
    if not isinstance(ts, str):
        raise EventInvalid(index, "ts", "must be an ISO-8601 timestamp string")
    parsed = _parse_ts(ts, index)
    if parsed > now + FUTURE_TOLERANCE:
        raise EventInvalid(index, "ts", "is in the future")
    if parsed < now - EARLIEST:
        raise EventInvalid(index, "ts", "is older than the retention window")

    latency_ms = raw.get("latency_ms")
    if latency_ms is not None:
        if not isinstance(latency_ms, int) or isinstance(latency_ms, bool):
            raise EventInvalid(index, "latency_ms", "must be an integer")
        if not 0 <= latency_ms <= 86_400_000:
            raise EventInvalid(index, "latency_ms", "must be 0-86400000")

    seq = raw.get("seq")
    if seq is not None and (not isinstance(seq, int) or isinstance(seq, bool) or seq < 0):
        raise EventInvalid(index, "seq", "must be a non-negative integer")

    for name in ("hint_used", "assisted", "tab_hidden"):
        value = raw.get(name)
        if value is not None and not isinstance(value, bool):
            raise EventInvalid(index, name, "must be true or false")

    difficulty_band = _optional_str(raw, "difficulty_band", index, hi=32)
    if difficulty_band is not None and not _is_band(difficulty_band):
        raise EventInvalid(index, "difficulty_band", "must be a band like 0.55-0.75")

    decision_id = _optional_str(raw, "decision_id", index, hi=64)
    if decision_id is not None and not decision_id.strip():
        raise EventInvalid(index, "decision_id", "must not be blank")

    response = _optional_str(raw, "response", index, hi=MAX_RESPONSE_LENGTH)
    digest = hashlib.sha256(response.encode("utf-8")).digest() if response is not None else None

    event_type = _optional_str(raw, "event_type", index, hi=32) or "attempt"
    if event_type not in EVENT_TYPES:
        raise EventInvalid(index, "event_type", "must be one of: " + ", ".join(EVENT_TYPES))

    input_modality = _optional_str(raw, "input_modality", index, hi=32)
    if input_modality is not None and input_modality not in MODALITIES:
        raise EventInvalid(index, "input_modality", "must be one of: " + ", ".join(MODALITIES))

    context = raw.get("access_context")
    context_violation = firewall.check_access_context(context)
    if context_violation is not None:
        raise EventInvalid(index, context_violation.key, context_violation.reason)

    descriptor_violation = firewall.check_descriptors(raw.get("descriptors"))
    if descriptor_violation is not None:
        raise EventInvalid(index, descriptor_violation.key, descriptor_violation.reason)

    outcome_kind = _optional_str(raw, "outcome_kind", index, hi=32)
    if outcome_kind is not None and outcome_kind not in OUTCOME_KINDS:
        raise EventInvalid(index, "outcome_kind", "must be one of: " + ", ".join(OUTCOME_KINDS))
    outcome_value = raw.get("outcome_value")
    if outcome_value is not None:
        if not isinstance(outcome_value, int | float) or isinstance(outcome_value, bool):
            raise EventInvalid(index, "outcome_value", "must be a number")
        if not 0.0 <= float(outcome_value) <= 1.0:
            raise EventInvalid(index, "outcome_value", "must be between 0 and 1")
        if outcome_kind is None:
            raise EventInvalid(index, "outcome_value", "requires outcome_kind")

    extraction_source = _optional_str(raw, "extraction_source", index, hi=32)
    if extraction_source is not None and extraction_source not in EXTRACTION_SOURCES:
        raise EventInvalid(
            index,
            "extraction_source",
            "must be one of: " + ", ".join(EXTRACTION_SOURCES),
        )

    adapter_id = _optional_str(raw, "adapter_id", index, hi=64)

    return Event(
        learner_id=learner_id,
        skill=skill,
        item_id=item_id,
        correct=correct,
        ts=parsed,
        seq=seq,
        session_id=_optional_str(raw, "session_id", index, hi=64),
        device=_optional_str(raw, "device", index, hi=64),
        input_mode=_optional_str(raw, "input_mode", index, hi=32),
        latency_ms=latency_ms,
        hint_used=bool(raw.get("hint_used", False)),
        assisted=bool(raw.get("assisted", False)),
        difficulty_band=difficulty_band,
        decision_id=decision_id,
        tab_hidden=bool(raw.get("tab_hidden", False)),
        response_digest=digest,
        response_length=len(response) if response is not None else None,
        event_type=event_type,
        input_modality=input_modality,
        access_context=None if context is None else {str(k): str(v) for k, v in context.items()},
        outcome_kind=outcome_kind,
        outcome_value=None if outcome_value is None else float(outcome_value),
        descriptors=tuple(str(entry) for entry in (raw.get("descriptors") or ())),
        extraction_source=extraction_source,
        adapter_id=adapter_id,
    )


def _is_band(value: str) -> bool:
    return all(char.isdigit() or char in "-." for char in value) and value[:1].isdigit()


def _parse_ts(value: str, index: int) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise EventInvalid(index, "ts", "is not a valid ISO-8601 timestamp") from exc
    if parsed.tzinfo is None:
        # A naive timestamp is ambiguous across a DST boundary and the whole
        # contract is UTC. Refusing is kinder than guessing.
        raise EventInvalid(index, "ts", "must carry a timezone offset (the contract is UTC)")
    return parsed.astimezone(UTC)


# --- the documented request bodies ----------------------------------------
#
# Validation is the hand-written code above, not these models: the allowlist
# names unknown keys, and a Pydantic document would answer with its own error
# shape. These exist so OpenAPI can describe the body at all — a route that
# reads `request.body()` has no requestBody otherwise, and an SDK generator
# then has nothing to generate from. Every field here is a restatement of a
# rule above, and `tests/test_openapi_bodies.py` keeps the two in step.

EventTypeIn = Literal[
    "attempt",
    "decision",
    "revision",
    "strategy_switch",
    "hint_or_prompt",
    "confidence_report",
    "stop_or_break",
]


class ObserveEventIn(BaseModel):
    """One event in a batch (documentation; `parse_event` enforces it)."""

    learner_id: Annotated[str, Field(min_length=8, max_length=64)]
    skill: Annotated[str, Field(min_length=1, max_length=64)]
    item_id: Annotated[str, Field(min_length=1, max_length=128)]
    correct: bool
    ts: Annotated[str, Field(description="ISO-8601 with a timezone offset (UTC)")]
    response: Annotated[str | None, Field(default=None, max_length=MAX_RESPONSE_LENGTH)] = None
    latency_ms: Annotated[int | None, Field(default=None, ge=0, le=86_400_000)] = None
    session_id: Annotated[str | None, Field(default=None, max_length=64)] = None
    device: Annotated[str | None, Field(default=None, max_length=64)] = None
    input_mode: Annotated[str | None, Field(default=None, max_length=32)] = None
    hint_used: bool = False
    assisted: bool = False
    difficulty_band: Annotated[str | None, Field(default=None, max_length=32)] = None
    decision_id: Annotated[str | None, Field(default=None, max_length=64)] = None
    seq: Annotated[int | None, Field(default=None, ge=0)] = None
    tab_hidden: Annotated[
        bool | None,
        Field(
            default=None,
            description=(
                "The host reports the document was not visible mid-trial. "
                "Absent means not reported, never 'visible'."
            ),
        ),
    ] = None
    event_type: Annotated[
        EventTypeIn,
        Field(default="attempt", description="Two of the seven are scored trials."),
    ] = "attempt"
    input_modality: Annotated[str | None, Field(default=None, max_length=32)] = None
    access_context: Annotated[
        dict[str, str] | None,
        Field(default=None, description="Bounded: at most 5 named keys (firewall)."),
    ] = None
    outcome_kind: Annotated[str | None, Field(default=None, max_length=32)] = None
    outcome_value: Annotated[float | None, Field(default=None, ge=0, le=1)] = None
    descriptors: Annotated[list[str] | None, Field(default=None, max_length=8)] = None
    extraction_source: Annotated[str | None, Field(default=None, max_length=32)] = None
    adapter_id: Annotated[str | None, Field(default=None, max_length=64)] = None


class ObserveBatchIn(BaseModel):
    """The `POST /v1/observe` envelope: up to 500 events, once."""

    events: Annotated[list[ObserveEventIn], Field(min_length=1, max_length=MAX_EVENTS)]
    connection: Annotated[
        str | None,
        Field(default=None, description="Optional; must match the calling key's connection"),
    ] = None


class ObserveAdaptIn(ObserveEventIn):
    """One event sent through `POST /v1/observe/adapt` (documentation only).

    `response_text` is accepted here and **never stored**: the transient adapter
    replaces it with a SHA-256 digest and a length before the event is built.
    """

    response_text: Annotated[
        str | None,
        Field(
            default=None,
            max_length=MAX_TRANSIENT_TEXT,
            description="Transient: converted to a digest in memory, never persisted.",
        ),
    ] = None


class ObserveAdaptBatchIn(BaseModel):
    """The `POST /v1/observe/adapt` envelope."""

    events: Annotated[list[ObserveAdaptIn], Field(min_length=1, max_length=MAX_EVENTS)]
    connection: Annotated[str | None, Field(default=None)] = None
    adapter_id: Annotated[str | None, Field(default=None, max_length=64)] = None
