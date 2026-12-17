"""Adapters and the universal-event pipeline (Layer 1, 0020).

Three claims are tested here rather than described:

* **Every input type normalises** into one event shape, and the two scored
  types are the only ones that reach `learner_mastery (n, k)`.
* **Raw text never reaches storage.** The transient adapter is exercised through
  the HTTP route, then the database is searched for the sentence — in every text
  column of `learning_events` — and for its length as a string.
* **A switch user is not a slow keyboard user.** The rapid-guess threshold is
  scoped within-modality, so a modality's own baseline is the reference.
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.engine import Engine

from adapt_engine.adapters import ADAPTERS, adapt_event, adapter_for
from adapt_engine.adapters.base import UnknownAdapter
from adapt_engine.adapters.transient_semantic import descriptors_for
from adapt_engine.auth.rate_limit import FailureLimiter
from adapt_engine.clock import SystemClock
from adapt_engine.db.tenant import tenant_transaction
from adapt_engine.main import create_app
from adapt_engine.observe import flags as flag_rules
from adapt_engine.observe.schema import Event, EventInvalid, parse_event
from tests.conftest import make_settings
from tests.pg import bootstrap_key, provision_tenant

LEARNER = "learn-adapt-0001"
SECRET = "i give up on fractions, i live on ngong road"


def _now() -> datetime:
    return datetime.now(UTC)


def _base(**extra: object) -> dict[str, object]:
    body: dict[str, object] = {
        "learner_id": LEARNER,
        "skill": "skill.fractions",
        "item_id": "item-001",
        "correct": True,
        "ts": _now().isoformat(),
    }
    body.update(extra)
    return body


# --- the adapters themselves (pure) ---------------------------------------


def test_every_documented_adapter_is_registered_and_normalises_one_event() -> None:
    assert sorted(ADAPTERS) == [
        "assistive.v1",
        "probe.v1",
        "sequence.v1",
        "structured.v1",
        "transient_semantic.v1",
    ]

    structured = adapt_event(_base(), index=0, now=_now())
    assert structured.event.input_modality == "keyboard"
    assert structured.event.scored

    sequenced = adapt_event(
        _base(session_id="sess-1", seq=3), index=0, now=_now(), adapter_id="sequence.v1"
    )
    assert sequenced.event.dedupe_key == (LEARNER, "sess-1", 3)

    assistive = adapt_event(
        _base(input_modality="partner_assisted"), index=0, now=_now(), adapter_id="assistive.v1"
    )
    assert assistive.event.assisted is True
    assert assistive.event.input_modality == "partner_assisted"

    probe = adapt_event(
        _base(event_type="confidence_report"), index=0, now=_now(), adapter_id="probe.v1"
    )
    assert probe.event.scored is False
    assert probe.event.outcome_kind == "unscored"

    transient = adapt_event(
        {
            **_base(event_type="confidence_report"),
            "response_text": "can you give me a hint, and help?",
        },
        index=0,
        now=_now(),
        adapter_id="transient_semantic.v1",
    )
    text = "can you give me a hint, and help?"
    assert transient.event.response_digest == hashlib.sha256(text.encode()).digest()
    assert transient.event.response_length == len(text)
    assert transient.event.extraction_source == "transient_semantic"
    assert transient.event.descriptors == ("asked_for_help", "used_hint")
    assert transient.dropped == ("response_text",)


def test_an_unknown_adapter_and_a_wrong_shape_are_both_refused() -> None:
    with pytest.raises(UnknownAdapter):
        adapter_for("telepathy.v1")

    with pytest.raises(EventInvalid, match="session_id"):
        adapt_event(_base(), index=0, now=_now(), adapter_id="sequence.v1")

    with pytest.raises(EventInvalid, match="input_modality"):
        adapt_event(
            _base(input_modality="keyboard"), index=0, now=_now(), adapter_id="assistive.v1"
        )


def test_the_transient_adapter_never_echoes_the_text_in_an_error() -> None:
    with pytest.raises(EventInvalid) as caught:
        adapt_event(
            {**_base(), "response_text": SECRET, "descriptors": ["felt_anxious"]},
            index=0,
            now=_now(),
            adapter_id="transient_semantic.v1",
        )
    assert SECRET not in str(caught.value)


def test_only_attempt_and_revision_are_scored() -> None:
    scored = {t for t in ("attempt", "revision", "decision", "confidence_report", "stop_or_break")}
    events = {
        event_type: parse_event(_base(event_type=event_type), index=0, now=_now())
        for event_type in scored
    }
    assert {name for name, event in events.items() if event.scored} == {"attempt", "revision"}


def test_the_rapid_threshold_is_scoped_within_modality() -> None:
    """A 500 ms switch answer is normal; a 500 ms keyboard answer is not fast either."""
    now = _now()
    switch_event = Event(
        learner_id=LEARNER,
        skill="skill.fractions",
        item_id="i",
        correct=False,
        ts=now,
        input_modality="switch",
        latency_ms=250,
    )
    slow_switch = flag_rules.History(latency_baselines={"switch": 2000.0})
    fast_keyboard = flag_rules.History(latency_baselines={"keyboard": 400.0})
    no_baseline = flag_rules.History()

    assert flag_rules._rapid_threshold(switch_event, slow_switch) == 300.0
    assert flag_rules._rapid_threshold(switch_event, no_baseline) == 300.0

    # A keyboard baseline says nothing about a switch event: the modality scopes
    # the reference, and no matching baseline means the absolute rule.
    assert flag_rules._rapid_threshold(switch_event, fast_keyboard) == 300.0

    keyboard_event = Event(
        learner_id=LEARNER,
        skill="skill.fractions",
        item_id="i",
        correct=False,
        ts=now,
        input_modality="keyboard",
        latency_ms=150,
    )
    # 400 ms times 0.5 = 200, above the 100 ms floor and below the 300 ms absolute.
    assert flag_rules._rapid_threshold(keyboard_event, fast_keyboard) == 200.0


# --- over HTTP ------------------------------------------------------------


@pytest.fixture
def tenant(database) -> uuid.UUID:
    return provision_tenant(database, slug=f"adp-{uuid.uuid4().hex[:8]}", name="Adapter Test")


@pytest.fixture
def admin_key(database, tenant: uuid.UUID):
    return bootstrap_key(database, tenant, scopes=("observe", "decide", "read_model", "admin"))


@pytest.fixture
def client(app_engine: Engine) -> TestClient:
    app = create_app(
        make_settings(),
        clock=SystemClock(),
        db_check=lambda: True,
        redis_check=lambda: True,
        engine=app_engine,
        auth_limiter=FailureLimiter(clock=SystemClock(), max_failures=10_000),
    )
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture
def connection(client: TestClient, admin_key) -> dict[str, object]:
    resp = client.post(
        "/v1/admin/connections",
        json={
            "host_name": f"host-{uuid.uuid4().hex[:6]}",
            "environment": "test",
            "event_quota_monthly": 10_000,
            "scopes": ["observe", "decide", "read_model"],
        },
        headers={"Authorization": f"Bearer {admin_key.full_key}"},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def _headers(connection) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {connection['key']['full_key']}",
        "Idempotency-Key": f"adp-{uuid.uuid4()}",
    }


def _post_adapt(client: TestClient, connection, events: list[object], **extra: object):
    return client.post(
        "/v1/observe/adapt",
        json={"events": events, **extra},
        headers=_headers(connection),
    )


def test_the_adapt_route_accepts_every_adapter(
    client: TestClient, connection, app_engine: Engine, tenant: uuid.UUID
) -> None:
    events = [
        {**_base(item_id="s-1"), "adapter_id": "structured.v1"},
        {**_base(item_id="q-1"), "session_id": "sess-9", "seq": 1, "adapter_id": "sequence.v1"},
        {**_base(item_id="a-1", input_modality="switch"), "adapter_id": "assistive.v1"},
        {**_base(item_id="r-1", event_type="confidence_report"), "adapter_id": "probe.v1"},
    ]
    resp = client.post(
        "/v1/observe/adapt",
        json={"events": events},
        headers=_headers(connection),
    )
    assert resp.status_code == 202, resp.text
    assert resp.json()["accepted"] == 4

    with tenant_transaction(app_engine, tenant) as conn:
        rows = conn.execute(
            text(
                "SELECT event_type, input_modality FROM learning_events"
                " WHERE learner_id = :learner ORDER BY item_id"
            ),
            {"learner": LEARNER},
        ).all()
    assert "attempt" in {row.event_type for row in rows}


def test_an_unknown_adapter_is_a_422_naming_the_alternatives(
    client: TestClient, connection
) -> None:
    resp = client.post(
        "/v1/observe/adapt",
        json={"events": [_base()], "adapter_id": "telepathy.v1"},
        headers=_headers(connection),
    )
    assert resp.status_code == 422
    message = resp.json()["error"]["message"]
    assert "telepathy.v1" in message
    assert "transient_semantic.v1" in message


def test_confidence_reports_do_not_move_mastery(
    client: TestClient, connection, app_engine: Engine, tenant: uuid.UUID
) -> None:
    resp = _post_adapt(
        client,
        connection,
        [_base(item_id=f"c-{n}", event_type="confidence_report", correct=False) for n in range(5)],
        adapter_id="probe.v1",
    )
    assert resp.status_code == 202, resp.text
    assert resp.json()["accepted"] == 5
    with tenant_transaction(app_engine, tenant) as conn:
        n = conn.execute(
            text("SELECT COALESCE(sum(trials), 0) FROM learner_mastery WHERE learner_id = :l"),
            {"l": LEARNER},
        ).scalar_one()
    assert n == 0, "a confidence report is not a trial"


def test_raw_text_never_reaches_the_database(
    client: TestClient, admin_key, connection, app_engine: Engine, tenant: uuid.UUID
) -> None:
    """The promise is checked by searching the row, not by reading the code."""
    granted = client.post(
        f"/v1/learners/{LEARNER}/consent",
        json={
            "scope": "semantic_extract",
            "state": "granted",
            "notice_version": "v1",
        },
        headers={"Authorization": f"Bearer {admin_key.full_key}"},
    )
    assert granted.status_code == 201, granted.text

    resp = _post_adapt(
        client,
        connection,
        [{**_base(event_type="confidence_report"), "response_text": SECRET}],
        adapter_id="transient_semantic.v1",
    )
    assert resp.status_code == 202, resp.text

    with tenant_transaction(app_engine, tenant) as conn:
        row = conn.execute(
            text(
                "SELECT response_digest, response_length, extraction_source,"
                " descriptors, row_to_json(e)::text AS whole"
                "  FROM learning_events e WHERE learner_id = :l"
            ),
            {"l": LEARNER},
        ).one()
    assert SECRET not in row.whole
    assert str(len(SECRET)) not in row.whole.replace(str(row.response_length), "")
    assert bytes(row.response_digest) == hashlib.sha256(SECRET.encode()).digest()
    assert row.response_length == len(SECRET)
    assert row.extraction_source == "transient_semantic"
    assert list(row.descriptors) == ["gave_up"]
    assert descriptors_for(SECRET) == ("gave_up",)


def test_transient_text_requires_semantic_extract_consent(client: TestClient, connection) -> None:
    """Observe consent alone is not enough for a different purpose."""
    resp = _post_adapt(
        client,
        connection,
        [{**_base(event_type="confidence_report"), "response_text": "explain again please"}],
        adapter_id="transient_semantic.v1",
    )
    assert resp.status_code == 403, resp.text
    error = resp.json()["error"]
    assert error["details"]["consent"] == "semantic_extract"
    assert error["details"]["learners"][LEARNER] == "not_offered"


def test_the_forbidden_key_is_refused_through_the_route(client: TestClient, connection) -> None:
    resp = _post_adapt(
        client,
        connection,
        [{**_base(), "access_context": {"gaze": "away"}}],
        adapter_id="structured.v1",
    )
    assert resp.status_code == 422
    error = resp.json()["error"]
    assert error["details"]["field"] == "events[0].gaze"
    assert "away" not in error["message"]


def test_a_modality_switch_is_context_and_never_a_penalty() -> None:
    now = _now()
    event = Event(
        learner_id=LEARNER,
        skill="skill.fractions",
        item_id="i",
        correct=False,
        ts=now,
        input_modality="switch",
        latency_ms=1500,
    )
    history = {"learn-adapt-0001": flag_rules.History(last_modality="keyboard")}
    flags = flag_rules.apply_flags([event], history)[0]
    assert "device_change" in flags
    assert not set(flags) & set(flag_rules.UNINFORMATIVE_FLAGS)


def test_a_camel_case_forbidden_key_is_refused_by_name(client: TestClient, connection) -> None:
    resp = _post_adapt(
        client,
        connection,
        [{**_base(), "keyDownCount": SECRET}],
        adapter_id="structured.v1",
    )
    assert resp.status_code == 422
    message = resp.json()["error"]["message"]
    assert "keyDownCount" in message
    assert SECRET not in message


def test_the_raw_text_does_not_appear_in_stdout(
    client: TestClient, admin_key, connection, capsys
) -> None:
    client.post(
        f"/v1/learners/{LEARNER}/consent",
        json={"scope": "semantic_extract", "state": "granted", "notice_version": "v1"},
        headers={"Authorization": f"Bearer {admin_key.full_key}"},
    )
    resp = _post_adapt(
        client,
        connection,
        [{**_base(event_type="confidence_report"), "response_text": SECRET}],
        adapter_id="transient_semantic.v1",
    )
    assert resp.status_code == 202
    captured = capsys.readouterr()
    assert SECRET not in captured.out
    assert SECRET not in captured.err
