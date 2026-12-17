"""The outbox has a worker, and the worker leaves the process on purpose.

Everything here runs without egress: the transport is a fake, so what is
verified is the part that was missing — a loop that finds due deliveries, opens
each tenant's transaction, attempts each one once, and keeps the scheduling
catalogue in step.

The last two tests are the SSRF guard: a target that is not https, or that
resolves inside the network, is refused before a socket is opened.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.engine import Engine

from adapt_engine.auth.rate_limit import FailureLimiter
from adapt_engine.clock import SystemClock
from adapt_engine.crypto.store import DataKeyStore
from adapt_engine.db.tenant import tenant_transaction
from adapt_engine.main import create_app
from adapt_engine.webhooks import dispatch, worker
from adapt_engine.webhooks.transport import UrllibTransport, _is_public_host
from tests.conftest import make_settings
from tests.pg import TEST_KEYRING, bootstrap_key, provision_tenant

NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
_STORE = DataKeyStore(keyring=TEST_KEYRING)


@pytest.fixture
def tenant(database) -> uuid.UUID:
    return provision_tenant(database, slug=f"wh-{uuid.uuid4().hex[:8]}", name="Webhook Worker")


@pytest.fixture
def admin_key(database, tenant: uuid.UUID):
    return bootstrap_key(database, tenant, scopes=("observe", "admin"))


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
def connection(client: TestClient, admin_key):
    resp = client.post(
        "/v1/admin/connections",
        json={
            "host_name": f"host-{uuid.uuid4().hex[:6]}",
            "environment": "test",
            "event_quota_monthly": 1000,
            "scopes": ["observe"],
            "webhook_url": "https://hooks.example.test/adapt",
        },
        headers={"Authorization": f"Bearer {admin_key.full_key}"},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


class FakeTransport:
    """Counts attempts, answers what the test asks, never opens a socket."""

    def __init__(self, outcomes: list[int]) -> None:
        self._outcomes = list(outcomes)
        self.calls: list[tuple[str, dict[str, str], bytes]] = []

    def post(self, url: str, headers: dict[str, str], body: bytes):
        self.calls.append((url, headers, body))
        status = self._outcomes.pop(0) if self._outcomes else 200
        return dispatch.TransportResult(status_code=status, duration_ms=3)


def _enqueue(owner_engine: Engine, tenant: uuid.UUID, connection_id: uuid.UUID):
    with tenant_transaction(owner_engine, tenant) as conn:
        return dispatch.enqueue(
            conn,
            tenant_id=tenant,
            connection_id=connection_id,
            event_type="decision.created",
            subject_id="dcn-worker-1",
            now=NOW,
        )


def _due_rows(owner_engine: Engine, tenant: uuid.UUID) -> int:
    with owner_engine.connect() as conn:
        return int(
            conn.execute(
                text("SELECT count(*) FROM webhook_due WHERE tenant_id = :t"),
                {"t": tenant},
            ).scalar_one()
        )


def test_a_due_delivery_is_attempted_and_the_catalogue_is_emptied(
    owner_engine: Engine, tenant: uuid.UUID, connection
) -> None:
    connection_id = uuid.UUID(connection["connection"]["id"])
    _enqueue(owner_engine, tenant, connection_id)
    assert _due_rows(owner_engine, tenant) == 1

    transport = FakeTransport([200])
    result = worker.drain_once(
        engine=owner_engine, store=_STORE, transport=transport, now=NOW, only=[tenant]
    )

    assert result.tenants == 1
    assert result.attempted == 1
    assert result.delivered == 1
    assert result.failed == 0
    assert result.pending == 0
    assert len(transport.calls) == 1

    url, headers, body = transport.calls[0]
    assert url == "https://hooks.example.test/adapt"
    assert "webhook-signature" in {name.lower() for name in headers}
    assert b'"type":"decision.created"' in body
    # A doorbell, not a payload: no learner id, no skill, no numbers.
    assert b"learner" not in body

    with tenant_transaction(owner_engine, tenant) as conn:
        row = conn.execute(text("SELECT status, attempts FROM webhook_deliveries")).one()
    assert (row.status, row.attempts) == ("delivered", 1)
    assert _due_rows(owner_engine, tenant) == 0


def test_a_failed_attempt_stays_pending_and_is_rescheduled(
    owner_engine: Engine, tenant: uuid.UUID, connection
) -> None:
    connection_id = uuid.UUID(connection["connection"]["id"])
    _enqueue(owner_engine, tenant, connection_id)

    result = worker.drain_once(
        engine=owner_engine,
        store=_STORE,
        transport=FakeTransport([500]),
        now=NOW,
        only=[tenant],
    )
    assert result.attempted == 1
    assert result.failed == 0
    assert result.pending == 1

    # The retry is scheduled in the future, so the catalogue keeps it but a
    # cycle at the same instant does not pick it up again.
    with owner_engine.connect() as conn:
        due_at = conn.execute(
            text("SELECT due_at FROM webhook_due WHERE tenant_id = :t"), {"t": tenant}
        ).scalar_one()
    assert due_at > NOW
    second = worker.drain_once(
        engine=owner_engine,
        store=_STORE,
        transport=FakeTransport([200]),
        now=NOW,
        only=[tenant],
    )
    assert second.attempted == 0


def test_five_failures_end_in_failed_and_leave_the_catalogue(
    owner_engine: Engine, tenant: uuid.UUID, connection
) -> None:
    connection_id = uuid.UUID(connection["connection"]["id"])
    _enqueue(owner_engine, tenant, connection_id)

    transport = FakeTransport([500] * dispatch.MAX_ATTEMPTS)
    clock = NOW
    for _ in range(dispatch.MAX_ATTEMPTS):
        result = worker.drain_once(
            engine=owner_engine,
            store=_STORE,
            transport=transport,
            now=clock,
            only=[tenant],
        )
        assert result.attempted == 1
        clock = clock + timedelta(seconds=120)

    with tenant_transaction(owner_engine, tenant) as conn:
        row = conn.execute(text("SELECT status, attempts FROM webhook_deliveries")).one()
    assert (row.status, row.attempts) == ("failed", dispatch.MAX_ATTEMPTS)
    assert _due_rows(owner_engine, tenant) == 0
    assert len(transport.calls) == dispatch.MAX_ATTEMPTS


def test_the_loop_can_run_a_bounded_number_of_cycles(
    owner_engine: Engine, tenant: uuid.UUID, connection
) -> None:
    connection_id = uuid.UUID(connection["connection"]["id"])
    _enqueue(owner_engine, tenant, connection_id)
    seen: list[worker.DrainResult] = []

    worker.run_forever(
        engine=owner_engine,
        store=_STORE,
        transport=FakeTransport([200]),
        interval_seconds=0,
        sleep=lambda seconds: None,
        now=lambda: NOW,
        cycles=2,
        on_cycle=seen.append,
        only=[tenant],
    )
    assert len(seen) == 2
    assert seen[0].delivered == 1
    assert seen[1].attempted == 0


def test_a_target_must_be_https() -> None:
    with pytest.raises(ValueError):
        UrllibTransport().post("http://hooks.example.test/adapt", {}, b"{}")


def test_a_private_target_is_refused_before_a_socket_is_opened() -> None:
    transport = UrllibTransport()
    with pytest.raises(ValueError):
        transport.post("https://127.0.0.1/hook", {}, b"{}")
    with pytest.raises(ValueError):
        transport.post("https://localhost/hook", {}, b"{}")
    with pytest.raises(ValueError):
        transport.post("https://169.254.169.254/latest/meta-data", {}, b"{}")


def test_the_private_check_is_about_what_the_name_resolves_to() -> None:
    # A hostname is not trusted because it looks public; the addresses are the
    # decision. `localhost` resolves to loopback, so it is refused.
    assert _is_public_host("localhost") is False
    assert _is_public_host("127.0.0.1") is False
