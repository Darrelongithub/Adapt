"""Consent, the database-level consent gate, and controlled erasure

Revision ID: 0019_consent_and_erasure
Revises: 0018_m1_hardening
Create Date: 2026-12-17

Claims 1, 2, 14 and 17 depend on one sentence being true in the schema rather
than in a service method: **no learning event is stored for a learner who has
not granted `observe` consent.** Until this migration that was a design note.

Three tables, one projection and two functions:

* ``learner_consents`` — append-only. Every transition is a row (offered,
  declined, granted, expired, withdrawn), never an UPDATE, so "what did this
  learner agree to, and when" is answerable without trusting the current row.
  ``comprehension_check`` is recorded and **never gates**: a score is evidence
  about the explanation, not a licence to refuse consent (CONSENT_COGNITIVE).
  A nominee/supporter may be named but ``supporter_scope`` exists to record what
  they cannot do — grant or withdraw.

* ``learner_consent_current`` — the projection the RLS policy reads. A trigger
  keeps it in step, so the ``WITH CHECK`` on ~500-row batches is a primary-key
  lookup rather than a correlated scan of every consent row ever written.

* ``learning_plans`` — the one derived artefact a withdrawal preserves. A
  learner may revoke observation and keep the plan they are working through.

* A **RESTRICTIVE INSERT policy** on ``learning_events`` (and on every existing
  partition, because a direct child insert does not consult the parent's
  policies) requires an active granted `observe` row. Restrictive means AND: it
  narrows the tenant policy rather than replacing it.

* ``adapt_withdraw_observe`` and ``adapt_erase_learner`` — two SECURITY DEFINER
  functions, owned by the migration role. Withdrawal deletes the events and
  derived estimates for one learner and marks prior decisions; erasure deletes
  everything that is about the learner, preserves nothing identifying, and
  returns counts so the caller can prove what happened. Both keep explicit
  tenant predicates: FORCE RLS applies to the owner too.

No data statements: the tables start empty, and a tenant's first consent is a
row written by the consent route (or by a test helper), not by this migration.
"""

from __future__ import annotations

from alembic import op

revision = "0019_consent_and_erasure"
down_revision = "0018_m1_hardening"
branch_labels = None
depends_on = None

TENANT_PREDICATE = "tenant_id = nullif(current_setting('adapt.tenant_id', true), '')::uuid"

SCOPES = (
    "observe",
    "adapt",
    "semantic_extract",
    "cognitive_support",
    "shadow_experiment",
    "model_training",
)
STATES = ("not_offered", "declined", "granted", "expired", "withdrawn")


def _in_list(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{value}'" for value in values)


def upgrade() -> None:
    op.execute(
        f"""
        CREATE TABLE learner_consents (
            id                    uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            tenant_id             uuid NOT NULL REFERENCES tenants (id) ON DELETE CASCADE,
            learner_id            text NOT NULL,
            scope                 text NOT NULL,
            state                 text NOT NULL,
            notice_version        text NOT NULL,
            notice_text_sha256    bytea,
            comprehension_check   jsonb NOT NULL DEFAULT '{{}}'::jsonb,
            nominee_supporter_id  text,
            supporter_scope       text,
            actor_kind            text NOT NULL,
            created_at            timestamptz NOT NULL DEFAULT now(),
            expires_at            timestamptz,
            reconfirmed_at        timestamptz,
            CONSTRAINT learner_consents_scope_known
                CHECK (scope IN ({_in_list(SCOPES)})),
            CONSTRAINT learner_consents_state_known
                CHECK (state IN ({_in_list(STATES)})),
            CONSTRAINT learner_consents_actor_known
                CHECK (actor_kind IN ('learner', 'system_expiry')),
            CONSTRAINT learner_consents_learner_shape
                CHECK (learner_id ~ '^[a-z0-9][a-z0-9_-]{{7,63}}$' AND learner_id !~ '[0-9]{{7,}}'),
            CONSTRAINT learner_consents_notice_version_present
                CHECK (length(notice_version) BETWEEN 1 AND 64),
            -- A supporter may be named; the scope records what they may not do.
            CONSTRAINT learner_consents_supporter_pairing
                CHECK ((nominee_supporter_id IS NULL) = (supporter_scope IS NULL))
        )
        """
    )
    op.execute(
        "CREATE INDEX learner_consents_learner_idx"
        " ON learner_consents (tenant_id, learner_id, scope, created_at DESC)"
    )

    op.execute(
        f"""
        CREATE TABLE learner_consent_current (
            tenant_id  uuid NOT NULL REFERENCES tenants (id) ON DELETE CASCADE,
            learner_id text NOT NULL,
            scope      text NOT NULL,
            state      text NOT NULL,
            expires_at timestamptz,
            updated_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, learner_id, scope),
            CONSTRAINT learner_consent_current_state_known
                CHECK (state IN ({_in_list(STATES)}))
        )
        """
    )

    op.execute(
        """
        CREATE TABLE learning_plans (
            tenant_id  uuid NOT NULL REFERENCES tenants (id) ON DELETE CASCADE,
            learner_id text NOT NULL,
            plan       jsonb NOT NULL DEFAULT '{}'::jsonb,
            updated_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, learner_id)
        )
        """
    )

    for table in ("learner_consents", "learner_consent_current", "learning_plans"):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"""
            CREATE POLICY tenant_isolation ON {table}
              USING      ({TENANT_PREDICATE})
              WITH CHECK ({TENANT_PREDICATE})
            """
        )

    # Append-only by grant: a transition is a row.
    op.execute("GRANT SELECT, INSERT ON learner_consents TO adapt_app")
    op.execute("GRANT SELECT, INSERT, UPDATE ON learner_consent_current TO adapt_app")
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON learning_plans TO adapt_app")

    # The projection. SECURITY DEFINER so the app needs no write privilege it
    # could use to forge a consent that was never given; the trigger runs on a
    # row the caller already inserted under its own RLS.
    op.execute(
        """
        CREATE FUNCTION learner_consent_project() RETURNS trigger
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = public, pg_temp
        AS $project$
        BEGIN
            INSERT INTO learner_consent_current
                (tenant_id, learner_id, scope, state, expires_at, updated_at)
            VALUES (NEW.tenant_id, NEW.learner_id, NEW.scope, NEW.state,
                    NEW.expires_at, NEW.created_at)
            ON CONFLICT (tenant_id, learner_id, scope) DO UPDATE
               SET state = EXCLUDED.state,
                   expires_at = EXCLUDED.expires_at,
                   updated_at = EXCLUDED.updated_at;
            RETURN NULL;
        END
        $project$
        """
    )
    op.execute(
        """
        CREATE TRIGGER learner_consent_project
            AFTER INSERT ON learner_consents
            FOR EACH ROW EXECUTE FUNCTION learner_consent_project()
        """
    )

    op.execute(
        """
        ALTER TABLE decisions
            ADD COLUMN consent_invalidated_at timestamptz
        """
    )

    # The gate. RESTRICTIVE + FOR INSERT means every permissive policy must
    # still allow the row (the tenant predicate), and this one must too. The
    # body is written once as a literal and reused for the parent and for every
    # existing partition.
    op.execute(
        """
        CREATE POLICY consent_required ON learning_events
            AS RESTRICTIVE FOR INSERT
            WITH CHECK (
                EXISTS (
                    SELECT 1
                      FROM learner_consent_current c
                     WHERE c.tenant_id  = tenant_id
                       AND c.learner_id = learner_id
                       AND c.scope      = 'observe'
                       AND c.state      = 'granted'
                       AND (c.expires_at IS NULL OR c.expires_at > now())
                )
            )
        """
    )
    # Partitions carry their own policies. A direct child insert (a backfill, a
    # maintenance tool) must not be able to bypass the gate, and a policy on the
    # parent is not consulted for a write aimed at the child.
    op.execute(
        """
        DO $parts$
        DECLARE
            child text;
            policy_body text := $policy$
                EXISTS (
                    SELECT 1
                      FROM learner_consent_current c
                     WHERE c.tenant_id  = tenant_id
                       AND c.learner_id = learner_id
                       AND c.scope      = 'observe'
                       AND c.state      = 'granted'
                       AND (c.expires_at IS NULL OR c.expires_at > now())
                )
            $policy$;
        BEGIN
            FOR child IN
                SELECT c.relname
                  FROM pg_inherits i
                  JOIN pg_class c ON c.oid = i.inhrelid
                  JOIN pg_class p ON p.oid = i.inhparent
                 WHERE p.relname = 'learning_events'
            LOOP
                EXECUTE format(
                    'CREATE POLICY consent_required ON %I AS RESTRICTIVE FOR INSERT '
                    'WITH CHECK (%s)', child, policy_body
                );
            END LOOP;
        END
        $parts$
        """
    )

    op.execute(
        """
        CREATE FUNCTION adapt_withdraw_observe(
            p_tenant uuid, p_learner text, p_at timestamptz
        ) RETURNS jsonb
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = public, pg_temp
        AS $withdraw$
        DECLARE
            events_deleted  integer;
            mastery_deleted integer;
            decisions_marked integer;
        BEGIN
            DELETE FROM learning_events
             WHERE tenant_id = p_tenant AND learner_id = p_learner;
            GET DIAGNOSTICS events_deleted = ROW_COUNT;

            DELETE FROM learner_mastery
             WHERE tenant_id = p_tenant AND learner_id = p_learner;
            GET DIAGNOSTICS mastery_deleted = ROW_COUNT;

            UPDATE decisions
               SET consent_invalidated_at = p_at
             WHERE tenant_id = p_tenant
               AND learner_id = p_learner
               AND consent_invalidated_at IS NULL;
            GET DIAGNOSTICS decisions_marked = ROW_COUNT;

            RETURN jsonb_build_object(
                'events_deleted', events_deleted,
                'mastery_deleted', mastery_deleted,
                'decisions_marked', decisions_marked
            );
        END
        $withdraw$
        """
    )

    op.execute(
        """
        CREATE FUNCTION adapt_erase_learner(
            p_tenant uuid, p_learner text
        ) RETURNS jsonb
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = public, pg_temp
        AS $erase$
        DECLARE
            replays_deleted   integer;
            decisions_deleted integer;
            events_deleted    integer;
            mastery_deleted   integer;
            plans_deleted     integer;
            consents_deleted  integer;
            learners_deleted  integer;
        BEGIN
            DELETE FROM decision_replays r
             USING decisions d
             WHERE r.decision_id = d.id
               AND d.tenant_id = p_tenant
               AND d.learner_id = p_learner;
            GET DIAGNOSTICS replays_deleted = ROW_COUNT;

            DELETE FROM decisions
             WHERE tenant_id = p_tenant AND learner_id = p_learner;
            GET DIAGNOSTICS decisions_deleted = ROW_COUNT;

            DELETE FROM learning_events
             WHERE tenant_id = p_tenant AND learner_id = p_learner;
            GET DIAGNOSTICS events_deleted = ROW_COUNT;

            DELETE FROM learner_mastery
             WHERE tenant_id = p_tenant AND learner_id = p_learner;
            GET DIAGNOSTICS mastery_deleted = ROW_COUNT;

            DELETE FROM learning_plans
             WHERE tenant_id = p_tenant AND learner_id = p_learner;
            GET DIAGNOSTICS plans_deleted = ROW_COUNT;

            DELETE FROM learner_consents
             WHERE tenant_id = p_tenant AND learner_id = p_learner;
            GET DIAGNOSTICS consents_deleted = ROW_COUNT;

            DELETE FROM learner_consent_current
             WHERE tenant_id = p_tenant AND learner_id = p_learner;

            DELETE FROM learners
             WHERE tenant_id = p_tenant AND learner_id = p_learner;
            GET DIAGNOSTICS learners_deleted = ROW_COUNT;

            RETURN jsonb_build_object(
                'replays_deleted', replays_deleted,
                'decisions_deleted', decisions_deleted,
                'events_deleted', events_deleted,
                'mastery_deleted', mastery_deleted,
                'plans_deleted', plans_deleted,
                'consents_deleted', consents_deleted,
                'learners_deleted', learners_deleted
            );
        END
        $erase$
        """
    )

    op.execute(
        "GRANT EXECUTE ON FUNCTION adapt_withdraw_observe(uuid, text, timestamptz) TO adapt_app"
    )
    op.execute("GRANT EXECUTE ON FUNCTION adapt_erase_learner(uuid, text) TO adapt_app")


def downgrade() -> None:
    op.execute("REVOKE EXECUTE ON FUNCTION adapt_erase_learner(uuid, text) FROM adapt_app")
    op.execute(
        "REVOKE EXECUTE ON FUNCTION adapt_withdraw_observe(uuid, text, timestamptz) FROM adapt_app"
    )
    op.execute("DROP FUNCTION IF EXISTS adapt_erase_learner(uuid, text)")
    op.execute("DROP FUNCTION IF EXISTS adapt_withdraw_observe(uuid, text, timestamptz)")

    op.execute(
        """
        DO $parts$
        DECLARE
            child text;
        BEGIN
            FOR child IN
                SELECT c.relname
                  FROM pg_inherits i
                  JOIN pg_class c ON c.oid = i.inhrelid
                  JOIN pg_class p ON p.oid = i.inhparent
                 WHERE p.relname = 'learning_events'
            LOOP
                EXECUTE format('DROP POLICY IF EXISTS consent_required ON %I', child);
            END LOOP;
        END
        $parts$
        """
    )
    op.execute("DROP POLICY IF EXISTS consent_required ON learning_events")
    op.execute("ALTER TABLE decisions DROP COLUMN consent_invalidated_at")
    op.execute("DROP TRIGGER IF EXISTS learner_consent_project ON learner_consents")
    op.execute("DROP FUNCTION IF EXISTS learner_consent_project()")
    op.execute("DROP TABLE IF EXISTS learning_plans")
    op.execute("DROP TABLE IF EXISTS learner_consent_current")
    op.execute("DROP TABLE IF EXISTS learner_consents")
