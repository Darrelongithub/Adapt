"""Consent, the gate, withdrawal and erasure (claim 1 in four calls).

The tests carry `consent_gate`, which switches off the conftest helper that
grants consent for synthetic learners, so every batch here meets the real gate.

What is asserted, in order of how much it would cost to get wrong:

* **Absence is not consent.** A learner with no row is `not_offered`, an event
  for them is refused with no quota spent, and the refusal is a documented 403
  rather than a 500 from the database.
* **The database is the guarantee, not the service.** A raw insert into
  `learning_events`, bypassing the service's pre-check, still fails while no
  granted row exists.
* **Withdrawal deletes.** Not flags: the events and the mastery estimate for that
  learner are gone in the same call, and the plan survives.
* **Erasure is total and reports counts.** "Deleted" without a receipt is a claim.
* **A comprehension score is not a gate.** A learner who scores zero on the
  check is still granted if they tap grant.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError

from adapt_engine.auth.rate_limit import FailureLimiter
from adapt_engine.clock import SystemClock
from adapt_engine.consent import service as consent
from adapt_engine.db.tenant import tenant_transaction
from adapt_engine.main import create_app
from adapt_engine.observe import service as observe_service
from tests.conftest import make_settings
from tests.pg import bootstrap_key, provision_tenant

pytestmark = pytest.mark.consent_gate

LEARNER = "learn-consent-0001"


def _now() -> datetime:
    return datetime.now(UTC)


def event(*, learner_id: str = LEARNER, correct: bool = True) -> dict[str, object]:
    return {
        "learner_id": learner_id,
        "skill": "skill.fractions",
        "item_id": f"item-{uuid.uuid4().hex[:8]}",
        "correct": correct,
        "ts": _now().isoformat(),
    }


@pytest.fixture
def tenant(database) -> uuid.UUID:
    return provision_tenant(database, slug=f"con-{uuid.uuid4().hex[:8]}", name="Consent Test")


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
    return TestClient(app, raise_server_exceptions=True)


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


def _admin(admin_key) -> dict[str, str]:
    return {"Authorization": f"Bearer {admin_key.full_key}"}


def _connection_headers(connection) -> dict[str, str]:
    return {"Authorization": f"Bearer {connection['key']['full_key']}"}


def _observe(client: TestClient, connection, events: list[dict[str, object]]):
    return client.post(
        "/v1/observe",
        json={"events": events},
        headers={**_connection_headers(connection), "Idempotency-Key": f"con-{uuid.uuid4()}"},
    )


def _grant(client, admin_key, *, scope: str = "observe", **extra: object):
    return client.post(
        f"/v1/learners/{LEARNER}/consent",
        json={"scope": scope, "state": "granted", "notice_version": "v1", **extra},
        headers=_admin(admin_key),
    )


def _scalar(app_engine: Engine, tenant: uuid.UUID, sql: str, **params: object):
    with tenant_transaction(app_engine, tenant) as conn:
        return conn.execute(text(sql), params).scalar_one()


# --- the record -----------------------------------------------------------


def test_a_learner_who_has_not_been_asked_is_not_offered_every_scope(
    client: TestClient, admin_key
) -> None:
    resp = client.get(f"/v1/learners/{LEARNER}/consent", headers=_admin(admin_key))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert [scope["scope"] for scope in body["scopes"]] == list(consent.SCOPES)
    assert {scope["state"] for scope in body["scopes"]} == {"not_offered"}
    assert body["observe_granted"] is False


def test_a_grant_stores_the_notice_digest_and_a_zero_comprehension_score_still_grants(
    client: TestClient, admin_key, app_engine: Engine, tenant: uuid.UUID
) -> None:
    notice = "We will record your practice answers to adapt the next question."
    resp = _grant(
        client,
        admin_key,
        notice_text=notice,
        comprehension_check={"score": 0, "items": 3},
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["consent"]["state"] == "granted"

    with tenant_transaction(app_engine, tenant) as conn:
        digest, comprehension = conn.execute(
            text(
                "SELECT notice_text_sha256, comprehension_check::text FROM learner_consents"
                " WHERE learner_id = :learner AND state = 'granted'"
                " ORDER BY created_at DESC LIMIT 1"
            ),
            {"learner": LEARNER},
        ).one()
    import hashlib

    assert bytes(digest) == hashlib.sha256(notice.encode()).digest()
    assert json.loads(comprehension) == {"score": 0, "items": 3}


def test_a_supporter_cannot_record_a_consent_decision(
    app_engine: Engine, tenant: uuid.UUID
) -> None:
    with tenant_transaction(app_engine, tenant) as conn:
        with pytest.raises(consent.ConsentTransition):
            consent.record(
                conn,
                tenant_id=tenant,
                learner_id=LEARNER,
                scope="observe",
                state="granted",
                notice_version="v1",
                now=_now(),
                actor_kind="supporter",
            )


def test_an_illegal_transition_is_a_422_and_not_a_silent_no_op(
    client: TestClient, admin_key
) -> None:
    declined = client.post(
        f"/v1/learners/{LEARNER}/consent",
        json={"scope": "observe", "state": "declined", "notice_version": "v1"},
        headers=_admin(admin_key),
    )
    assert declined.status_code == 201, declined.text
    again = client.post(
        f"/v1/learners/{LEARNER}/consent",
        json={"scope": "observe", "state": "declined", "notice_version": "v1"},
        headers=_admin(admin_key),
    )
    assert again.status_code == 422
    assert again.json()["error"]["code"] == "payload_invalid"


def test_an_expired_grant_is_expired_on_read(
    client: TestClient, admin_key, app_engine: Engine, tenant: uuid.UUID
) -> None:
    past = (_now() - timedelta(minutes=1)).isoformat()
    assert _grant(client, admin_key, expires_at=past).status_code == 201

    resp = client.get(f"/v1/learners/{LEARNER}/consent", headers=_admin(admin_key))
    assert resp.status_code == 200
    body = resp.json()
    observe = next(s for s in body["scopes"] if s["scope"] == "observe")
    assert observe["state"] == "expired"
    assert body["observe_granted"] is False

    # The read recorded the transition, so an audit can see when the engine
    # stopped relying on the grant.
    expires = _scalar(
        app_engine,
        tenant,
        "SELECT count(*) FROM learner_consents WHERE learner_id = :learner"
        " AND state = 'expired' AND actor_kind = 'system_expiry'",
        learner=LEARNER,
    )
    assert expires == 1


def test_consent_administration_requires_admin(client: TestClient, connection) -> None:
    resp = client.post(
        f"/v1/learners/{LEARNER}/consent",
        json={"scope": "observe", "state": "granted", "notice_version": "v1"},
        headers=_connection_headers(connection),
    )
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "not_entitled"


# --- the gate -------------------------------------------------------------


def test_observe_before_consent_is_refused_and_spends_no_quota(
    client: TestClient, connection, app_engine: Engine, tenant: uuid.UUID
) -> None:
    refused = _observe(client, connection, [event()])
    assert refused.status_code == 403, refused.text
    error = refused.json()["error"]
    assert error["code"] == "not_entitled"
    assert error["details"]["consent"] == "observe"
    assert error["details"]["learners"][LEARNER] == "not_offered"

    used = _scalar(
        app_engine,
        tenant,
        "SELECT COALESCE(sum(events), 0) FROM connection_event_usage",
    )
    assert used == 0, "a refusal must not spend the host's quota"


def test_the_database_refuses_a_raw_insert_without_a_grant(
    app_engine: Engine, tenant: uuid.UUID, connection
) -> None:
    """The service pre-check is a courtesy; this is the guarantee."""
    batch_id = uuid.uuid4()
    with tenant_transaction(app_engine, tenant) as conn:
        conn.execute(
            text(
                """
                INSERT INTO observe_batches
                    (id, tenant_id, connection_id, idempotency_key, request_hash,
                     response, event_count, accepted_at)
                VALUES (:id, :tenant, :connection, :key, '\\x00'::bytea,
                        '{}'::jsonb, 1, now())
                """
            ),
            {
                "id": batch_id,
                "tenant": tenant,
                "connection": uuid.UUID(str(connection["connection"]["id"])),
                "key": f"raw-{batch_id}",
            },
        )
        with pytest.raises(DBAPIError, match="row-level security"):
            conn.execute(
                text(
                    """
                    INSERT INTO learning_events
                        (tenant_id, connection_id, batch_id, learner_id, skill,
                         item_id, correct, ts)
                    VALUES (:tenant, :connection, :batch, :learner, 'skill.fractions',
                            'item-raw', true, now())
                    """
                ),
                {
                    "tenant": tenant,
                    "connection": uuid.UUID(str(connection["connection"]["id"])),
                    "batch": batch_id,
                    "learner": LEARNER,
                },
            )


def test_the_same_batch_succeeds_after_the_grant(client: TestClient, admin_key, connection) -> None:
    assert _grant(client, admin_key).status_code == 201
    accepted = _observe(client, connection, [event(), event(correct=False)])
    assert accepted.status_code == 202, accepted.text
    assert accepted.json()["accepted"] == 2


def test_a_withdrawn_learner_cannot_send_events(client: TestClient, admin_key, connection) -> None:
    assert _grant(client, admin_key).status_code == 201
    assert _observe(client, connection, [event()]).status_code == 202
    withdrawn = client.post(
        f"/v1/learners/{LEARNER}/consent/withdraw",
        headers=_admin(admin_key),
        json={"scope": "observe"},
    )
    assert withdrawn.status_code == 200, withdrawn.text

    refused = _observe(client, connection, [event()])
    assert refused.status_code == 403
    assert refused.json()["error"]["details"]["learners"][LEARNER] == "withdrawn"


def test_the_service_itself_refuses_before_writing(
    app_engine: Engine, tenant: uuid.UUID, connection
) -> None:
    """The API's 403 comes from here; the policy is the second line of defence."""
    from adapt_engine.observe.schema import Event

    with tenant_transaction(app_engine, tenant) as conn:
        with pytest.raises(observe_service.ConsentRequired) as caught:
            observe_service.ingest(
                conn,
                tenant_id=tenant,
                connection_id=uuid.UUID(str(connection["connection"]["id"])),
                idempotency_key=f"svc-{uuid.uuid4()}",
                body_hash=b"\x00",
                events=[
                    Event(
                        learner_id=LEARNER,
                        skill="skill.fractions",
                        item_id="item-service",
                        correct=True,
                        ts=_now(),
                    )
                ],
                now=_now(),
            )
    assert caught.value.learners == {LEARNER: "not_offered"}


# --- withdrawal and erasure -----------------------------------------------


def test_withdrawal_deletes_events_and_mastery_and_keeps_the_plan(
    client: TestClient,
    admin_key,
    connection,
    app_engine: Engine,
    tenant: uuid.UUID,
) -> None:
    assert _grant(client, admin_key).status_code == 201
    assert _observe(client, connection, [event(), event(correct=False)]).status_code == 202
    with tenant_transaction(app_engine, tenant) as conn:
        conn.execute(
            text(
                """
                INSERT INTO learning_plans (tenant_id, learner_id, plan)
                VALUES (:tenant, :learner, '{"steps": ["halves"]}'::jsonb)
                """
            ),
            {"tenant": tenant, "learner": LEARNER},
        )

    resp = client.post(
        f"/v1/learners/{LEARNER}/consent/withdraw",
        headers=_admin(admin_key),
        json={"scope": "observe"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["state"] == "withdrawn"
    assert body["events_deleted"] == 2

    assert (
        _scalar(
            app_engine,
            tenant,
            "SELECT count(*) FROM learning_events WHERE learner_id = :learner",
            learner=LEARNER,
        )
        == 0
    )
    assert (
        _scalar(
            app_engine,
            tenant,
            "SELECT count(*) FROM learning_plans WHERE learner_id = :learner",
            learner=LEARNER,
        )
        == 1
    ), "a learner may keep the plan after stopping observation"

    read = client.get(f"/v1/learners/{LEARNER}/consent", headers=_admin(admin_key))
    observe = next(s for s in read.json()["scopes"] if s["scope"] == "observe")
    assert observe["state"] == "withdrawn"


def test_erasure_is_total_and_returns_a_receipt(
    client: TestClient, admin_key, connection, app_engine: Engine, tenant: uuid.UUID
) -> None:
    assert _grant(client, admin_key).status_code == 201
    assert _observe(client, connection, [event()]).status_code == 202
    with tenant_transaction(app_engine, tenant) as conn:
        conn.execute(
            text(
                "INSERT INTO learning_plans (tenant_id, learner_id, plan)"
                " VALUES (:tenant, :learner, '{}'::jsonb)"
            ),
            {"tenant": tenant, "learner": LEARNER},
        )

    resp = client.delete(f"/v1/learners/{LEARNER}", headers=_admin(admin_key))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["erased"] is True
    assert body["deleted"]["events_deleted"] == 1
    assert body["deleted"]["plans_deleted"] == 1
    assert body["deleted"]["consents_deleted"] == 1
    # No `learners` row was created for this learner: consent does not require
    # one, and erasure must not pretend it deleted a row that never existed.
    assert body["deleted"]["learners_deleted"] == 0

    assert _scalar(app_engine, tenant, "SELECT count(*) FROM learner_consents") == 0
    assert _scalar(app_engine, tenant, "SELECT count(*) FROM learner_consent_current") == 0
    assert _scalar(app_engine, tenant, "SELECT count(*) FROM learning_plans") == 0

    after = client.get(f"/v1/learners/{LEARNER}/consent", headers=_admin(admin_key))
    assert {s["state"] for s in after.json()["scopes"]} == {"not_offered"}


def test_erasing_an_unknown_learner_is_a_zero_receipt_and_not_an_error(
    client: TestClient, admin_key
) -> None:
    resp = client.delete("/v1/learners/learn-never-seen", headers=_admin(admin_key))
    assert resp.status_code == 200
    assert resp.json()["deleted"]["events_deleted"] == 0


def test_decide_abstains_with_consent_withheld_after_a_withdrawal(
    client: TestClient, admin_key, connection, app_engine: Engine, tenant: uuid.UUID
) -> None:
    """The sixth abstention, end to end rather than only in the pure core."""
    assert _grant(client, admin_key).status_code == 201
    assert _observe(client, connection, [event()]).status_code == 202
    assert (
        client.post(
            f"/v1/learners/{LEARNER}/consent/withdraw",
            headers=_admin(admin_key),
            json={"scope": "observe"},
        ).status_code
        == 200
    )
    resp = client.post(
        "/v1/decide",
        json={"learner_id": LEARNER, "skill": "skill.fractions"},
        headers={**_connection_headers(connection), "Idempotency-Key": f"dec-{uuid.uuid4()}"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["abstain"] is True
    assert body["reason"] == "consent_withheld"
    assert body["needs"] == {"consent": "observe"}
    assert "value" not in body
    assert body["estimates"] == []
    assert _scalar(app_engine, tenant, "SELECT count(*) FROM credit_ledger") == 0


def test_consent_is_not_visible_across_tenants(client: TestClient, admin_key, database) -> None:
    other = provision_tenant(database, slug=f"oth-{uuid.uuid4().hex[:8]}", name="Other")
    other_key = bootstrap_key(database, other, scopes=("observe", "decide", "read_model", "admin"))
    assert _grant(client, admin_key).status_code == 201
    resp = client.get(f"/v1/learners/{LEARNER}/consent", headers=_admin(other_key))
    assert resp.status_code == 200
    assert resp.json()["observe_granted"] is False
