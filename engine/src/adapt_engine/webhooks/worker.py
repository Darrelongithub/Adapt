"""The out-of-process half of webhook delivery.

``dispatch.run(now=...)`` has always been the testable unit: it attempts what is
due at a moment you choose, so the retry schedule is reproducible and no test
sleeps. What was missing is the thing that calls it — until this module existed,
a delivery stayed ``pending`` forever (KNOWN_GAPS §1a).

The worker answers one question without a tenant context: *which tenants have
something due?* It reads ``webhook_due``, the id-and-time catalogue 0018 adds,
because ``webhook_deliveries`` is FORCEd RLS and a cross-tenant read there is
exactly what row-level security exists to prevent. Then it opens each tenant's
transaction and lets the dispatcher work inside it, so the RLS boundary is
respected where data is actually touched.

What is deliberately absent: a second retry loop, a second backoff, and a
second definition of "due". All three live in ``dispatch``; this module is a
scheduler, a tenant loop and a counter.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import structlog
from sqlalchemy import text
from sqlalchemy.engine import Engine

from adapt_engine.connections.service import webhook_target
from adapt_engine.crypto.store import DataKeyStore
from adapt_engine.db.tenant import tenant_transaction
from adapt_engine.webhooks import dispatch

#: How many tenants one cycle will visit. Bounded so one busy deployment cannot
#: turn a cycle into an unbounded scan; the next cycle picks up where this one
#: stopped because `due_at` ordering is stable.
MAX_TENANTS_PER_CYCLE = 50

#: Default seconds between cycles. Short enough that a five-minute replay window
#: is not consumed by scheduling; long enough that an idle deployment is quiet.
DEFAULT_INTERVAL_SECONDS = 5.0


@dataclass(frozen=True)
class DrainResult:
    """One cycle, counted. No tenant id, no URL, no payload."""

    tenants: int = 0
    attempted: int = 0
    delivered: int = 0
    failed: int = 0
    pending: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "tenants": self.tenants,
            "attempted": self.attempted,
            "delivered": self.delivered,
            "failed": self.failed,
            "pending": self.pending,
        }


@dataclass
class _Counts:
    tenants: int = 0
    attempted: int = 0
    delivered: int = 0
    failed: int = 0
    pending: int = 0

    def add(self, result: dispatch.Attempted) -> None:
        self.attempted += 1
        if result.final_status == "delivered":
            self.delivered += 1
        elif result.final_status == "failed":
            self.failed += 1
        else:
            self.pending += 1


def tenants_due(
    conn: Any,
    *,
    now: datetime,
    limit: int = MAX_TENANTS_PER_CYCLE,
    only: list[uuid.UUID] | None = None,
) -> list[uuid.UUID]:
    """Tenants with at least one delivery due at ``now``, soonest first.

    ``only`` scopes a cycle to named tenants. It exists for an operator
    draining one customer after an incident, and for a test that shares a
    database with other tests (without it, the worker would honestly drain
    their leftovers too).
    """
    filter_sql = " AND tenant_id = ANY(:only)" if only else ""
    rows = conn.execute(
        text(
            f"""
            SELECT tenant_id
              FROM webhook_due
             WHERE due_at <= :now{filter_sql}
             GROUP BY tenant_id
             ORDER BY min(due_at), tenant_id
             LIMIT :limit
            """
        ),
        {"now": now, "limit": limit, "only": only},
    ).all()
    return [uuid.UUID(str(row.tenant_id)) for row in rows]


def drain_once(
    *,
    engine: Engine,
    store: DataKeyStore,
    transport: dispatch.WebhookTransport,
    now: datetime,
    limit: int = MAX_TENANTS_PER_CYCLE,
    only: list[uuid.UUID] | None = None,
) -> DrainResult:
    """Attempt every delivery due at ``now``, once each, per tenant."""
    with engine.connect() as conn:
        tenants = tenants_due(conn, now=now, limit=limit, only=only)

    dispatcher = dispatch.Dispatcher(
        transport,
        target_for=lambda conn, connection_id: webhook_target(conn, store, connection_id),
    )
    counts = _Counts(tenants=len(tenants))
    for tenant_id in tenants:
        with tenant_transaction(engine, tenant_id) as conn:
            for result in dispatcher.run(conn, now=now):
                counts.add(result)
    return DrainResult(
        tenants=counts.tenants,
        attempted=counts.attempted,
        delivered=counts.delivered,
        failed=counts.failed,
        pending=counts.pending,
    )


def run_forever(
    *,
    engine: Engine,
    store: DataKeyStore,
    transport: dispatch.WebhookTransport,
    interval_seconds: float = DEFAULT_INTERVAL_SECONDS,
    limit: int = MAX_TENANTS_PER_CYCLE,
    sleep: Callable[[float], None] = time.sleep,
    now: Callable[[], datetime] | None = None,
    cycles: int | None = None,
    on_cycle: Callable[[DrainResult], None] | None = None,
    only: list[uuid.UUID] | None = None,
) -> None:
    """Drain, sleep, repeat — the shape ``docker compose`` runs.

    ``cycles`` and ``sleep`` are injectable so a test can run two cycles without
    a clock or a real wait; the production call site passes neither.
    """
    from datetime import UTC

    logger = structlog.get_logger("adapt_engine.worker")
    current = now if now is not None else (lambda: datetime.now(UTC))
    done = 0
    while cycles is None or done < cycles:
        result = drain_once(
            engine=engine,
            store=store,
            transport=transport,
            now=current(),
            limit=limit,
            only=only,
        )
        logger.info("webhook_cycle", **result.as_dict())
        if on_cycle is not None:
            on_cycle(result)
        done += 1
        if cycles is not None and done >= cycles:
            break
        sleep(interval_seconds)


@dataclass
class WorkerConfig:
    """What the CLI hands the loop, kept plain so it is easy to log."""

    interval_seconds: float = DEFAULT_INTERVAL_SECONDS
    limit: int = MAX_TENANTS_PER_CYCLE
    once: bool = False
    extra: dict[str, Any] = field(default_factory=dict)
