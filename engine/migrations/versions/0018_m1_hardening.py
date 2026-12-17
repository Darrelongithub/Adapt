"""M1 hardening: a database-level event identity, and a read-back index

Revision ID: 0018_m1_hardening
Revises: 0017_replays_append_only
Create Date: 2026-12-17

Two gaps from ``KNOWN_GAPS.md`` that were closed in code rather than by the
schema, and one that was a stale sentence:

* **§2c — event dedupe was a query, not a constraint.** ``learning_events`` is
  ``PARTITION BY RANGE (ts)``, and a unique index on a partitioned table must
  include the partition key. A unique index over
  ``(tenant_id, learner_id, session_id, seq, ts)`` would only refuse a re-send
  that repeated the *timestamp*, which is not the rule. So the identity lives in
  its own non-partitioned table, ``learning_event_keys``, with the unique
  constraint the rule actually needs, and a ``BEFORE INSERT`` trigger on
  ``learning_events`` claims the key and **returns NULL** (skips the row) when
  the key is already claimed.

  The trigger also refuses a re-send of an event that predates this migration:
  when no key row exists but a stored event with the same triple does, the row
  is skipped and no key is created. That is what makes this a constraint rather
  than a forward-only change, without a data statement in the migration.

  The migration carries no ``INSERT``: the table starts empty and the trigger
  is the only writer. A backfill is unnecessary because the "does this triple
  exist in ``learning_events``?" arm covers the rows that predate the trigger.

* **§2e — bounded read-back.** ``_recent_answers`` and ``_flagged_share`` both
  order by ``ts DESC, created_at DESC, seq DESC NULLS LAST, id DESC``. A
  covering index with exactly that order turns the two lookaheads into one
  index scan each instead of a sort of the learner's history.

It also adds the scheduling catalogue a webhook worker needs (``webhook_due``):
ids and times only, so the worker can answer "which tenants have something due"
without a bypass-RLS role, and without a second write path in application code —
a trigger on ``webhook_deliveries`` keeps them in step.

The key table is tenant-scoped, RLS-enabled and FORCEd like every other table
holding a learner id. Its ``event_id``/``event_ts`` foreign key is
``DEFERRABLE INITIALLY DEFERRED`` because the trigger writes the key *before*
the event row exists; the check happens at commit, in the same transaction that
inserted both. ``ON DELETE CASCADE`` keeps the two in step when an event is
erased (PRIVACY §5).
"""

from __future__ import annotations

from alembic import op

revision = "0018_m1_hardening"
down_revision = "0017_replays_append_only"
branch_labels = None
depends_on = None

TENANT_PREDICATE = "tenant_id = nullif(current_setting('adapt.tenant_id', true), '')::uuid"


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE learning_event_keys (
            tenant_id  uuid NOT NULL REFERENCES tenants (id) ON DELETE CASCADE,
            learner_id text NOT NULL,
            session_id text NOT NULL,
            seq        integer NOT NULL,
            event_id   uuid NOT NULL,
            event_ts   timestamptz NOT NULL,
            PRIMARY KEY (tenant_id, learner_id, session_id, seq),
            CONSTRAINT learning_event_keys_seq_non_negative CHECK (seq >= 0),
            CONSTRAINT learning_event_keys_event
                FOREIGN KEY (event_id, event_ts)
                REFERENCES learning_events (id, ts)
                ON DELETE CASCADE
                DEFERRABLE INITIALLY DEFERRED
        )
        """
    )

    op.execute("ALTER TABLE learning_event_keys ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE learning_event_keys FORCE ROW LEVEL SECURITY")
    op.execute(
        f"""
        CREATE POLICY tenant_isolation ON learning_event_keys
          USING      ({TENANT_PREDICATE})
          WITH CHECK ({TENANT_PREDICATE})
        """
    )
    op.execute("GRANT INSERT ON learning_event_keys TO adapt_app")

    # The trigger body is schema, not data: it runs at insert time, never during
    # the migration. `RETURN NULL` is how a BEFORE ROW trigger skips a row.
    op.execute(
        """
        CREATE FUNCTION learning_event_key_claim() RETURNS trigger
        LANGUAGE plpgsql AS $claim$
        DECLARE
            claimed integer;
        BEGIN
            -- An event without a session or a sequence has no identity to
            -- deduplicate on; it is stored as sent.
            IF NEW.session_id IS NULL OR NEW.seq IS NULL THEN
                RETURN NEW;
            END IF;

            -- Plain INSERT plus a unique_violation handler, rather than
            -- ON CONFLICT: conflict inference needs SELECT on the identity
            -- table and the app role holds INSERT only. The subtransaction is
            -- the cost of keeping that privilege surface to one verb.
            BEGIN
                INSERT INTO learning_event_keys
                    (tenant_id, learner_id, session_id, seq, event_id, event_ts)
                SELECT NEW.tenant_id, NEW.learner_id, NEW.session_id, NEW.seq,
                       NEW.id, NEW.ts
                 WHERE NOT EXISTS (
                       SELECT 1
                         FROM learning_events e
                        WHERE e.tenant_id  = NEW.tenant_id
                          AND e.learner_id = NEW.learner_id
                          AND e.session_id = NEW.session_id
                          AND e.seq        = NEW.seq
                 );
            EXCEPTION WHEN unique_violation THEN
                -- A concurrent insert claimed the identity first.
                RETURN NULL;
            END;

            -- Zero rows means a stored event already owns this triple (the
            -- NOT EXISTS arm found it). Either way the event is a duplicate.
            GET DIAGNOSTICS claimed = ROW_COUNT;

            IF claimed = 0 THEN
                -- Either the key was claimed by a concurrent insert, or a stored
                -- event with this triple predates the identity table. Both mean
                -- "this event is already stored": refuse it at the database.
                RETURN NULL;
            END IF;
            RETURN NEW;
        END
        $claim$
        """
    )
    op.execute(
        """
        CREATE TRIGGER learning_event_key_claim
            BEFORE INSERT ON learning_events
            FOR EACH ROW EXECUTE FUNCTION learning_event_key_claim()
        """
    )

    op.execute(
        "CREATE INDEX learning_events_readback_idx ON learning_events"
        " (tenant_id, learner_id, skill, ts DESC, created_at DESC,"
        " seq DESC NULLS LAST, id DESC)"
    )

    _webhook_due_catalogue()


def _webhook_due_catalogue() -> None:
    """A scheduling catalogue a worker can read without a tenant context.

    ``webhook_deliveries`` is FORCEd RLS, so a worker with no tenant setting
    sees zero rows — and a SECURITY DEFINER function with ``row_security = off``
    is refused for the same reason (0007 records that). The alternative to
    weakening that isolation is a catalogue that holds **only ids and times**
    (``data_key_ids`` is the precedent): no learner, no skill, no payload, no
    status a customer would care about.

    ``adapt_app`` holds **no privilege at all** on it: the sync trigger is
    SECURITY DEFINER, so the only way a row appears is the trigger firing on a
    ``webhook_deliveries`` row the caller already wrote under its own RLS. A
    request cannot read the catalogue (so it cannot learn which other tenants
    have deliveries pending) and cannot forge an entry for another tenant. The
    worker connects as the owner and still attempts every delivery inside that
    tenant's transaction, so the RLS boundary is respected where data is
    actually touched.

    The trigger is what keeps the two tables in step, which is why there is no
    second write path in application code to forget.
    """
    op.execute(
        """
        CREATE TABLE webhook_due (
            delivery_id uuid PRIMARY KEY
                REFERENCES webhook_deliveries (id) ON DELETE CASCADE,
            tenant_id   uuid NOT NULL REFERENCES tenants (id) ON DELETE CASCADE,
            due_at      timestamptz NOT NULL
        )
        """
    )
    op.execute("CREATE INDEX webhook_due_due_idx ON webhook_due (due_at, tenant_id)")
    # No GRANT to adapt_app: the trigger below is the only writer, and it is
    # SECURITY DEFINER. Privilege is replaced by one narrow, auditable path.

    op.execute(
        """
        CREATE FUNCTION webhook_due_sync() RETURNS trigger
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = public, pg_temp
        AS $sync$
        BEGIN
            DELETE FROM webhook_due WHERE delivery_id = NEW.id;
            IF NEW.status = 'pending' THEN
                INSERT INTO webhook_due (delivery_id, tenant_id, due_at)
                VALUES (NEW.id, NEW.tenant_id,
                        coalesce(NEW.next_attempt_at, NEW.created_at));
            END IF;
            RETURN NULL;
        END
        $sync$
        """
    )
    op.execute(
        """
        CREATE TRIGGER webhook_due_sync
            AFTER INSERT OR UPDATE ON webhook_deliveries
            FOR EACH ROW EXECUTE FUNCTION webhook_due_sync()
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS webhook_due_sync ON webhook_deliveries")
    op.execute("DROP FUNCTION IF EXISTS webhook_due_sync()")
    op.execute("DROP TABLE IF EXISTS webhook_due")
    op.execute("DROP INDEX IF EXISTS learning_events_readback_idx")
    op.execute("DROP TRIGGER IF EXISTS learning_event_key_claim ON learning_events")
    op.execute("DROP FUNCTION IF EXISTS learning_event_key_claim()")
    op.execute("DROP TABLE IF EXISTS learning_event_keys")
