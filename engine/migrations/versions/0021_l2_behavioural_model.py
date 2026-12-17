"""Layer 2a: the cross-domain behavioural model (0021)

Seven tables, and one of them is deliberately apart from the rest.

* `skill_prerequisites` — a DAG per tenant. The graph is what lets the engine
  ask "is the gap below this skill?" before it blames the skill itself. Cycles
  are refused by the service on write (the alternative, a recursive trigger,
  would make a bulk import O(n²) and is harder to explain in an error).
* `learner_spacing` — PGLR state per (learner, skill): reps, half-life, due time,
  and the fitted weights as JSON so a replay can reproduce the interval.
* `probe_sessions` / `probe_trials` — a probe is resumable, so the seed, the
  task, the trial index and the stored stimuli are the record. A trial is
  `scored = false` during the practice round: the design gives the learner a
  round to learn the interface, and counting it would measure the interface.
* `learner_factors` — **ranges**, never scalars: `low` and `high` with a CHECK
  that they are ordered and inside [0, 1]. A single number would be a score, and
  a score about a person is what ADR-001 forbids.
* `learner_dimensions` — the eight cross-domain dimensions, each with the
  calibration pair (`brier_score`, `ece`) that says how much to trust it.
* `learner_hypotheses` — lifecycle, Beta counts, and a CHECK that refuses the
  banned vocabulary at the database, not only in the service. A hypothesis is an
  explanation to test, never a diagnosis.
* `learner_preferences` — physically separate, one row per learner, and never
  joined into mastery, factors or `evaluate()`. Preferences change what the UI
  offers; they do not change what we believe about ability.

Every table uses `ENABLE` + `FORCE ROW LEVEL SECURITY` and both `USING` and
`WITH CHECK` policies on `current_setting('adapt.tenant_id', true)::uuid`.

Schema-only: no INSERT/UPDATE/DELETE.
"""

from __future__ import annotations

from alembic import op

revision = "0021_l2_behavioural_model"
down_revision = "0020_universal_events"
branch_labels = None
depends_on = None

TENANT_PREDICATE = "tenant_id = nullif(current_setting('adapt.tenant_id', true), '')::uuid"

HYPOTHESIS_STATUSES = (
    "candidate",
    "active",
    "testing",
    "supported",
    "inconclusive",
    "refuted",
    "retired",
)

TABLES = (
    "skill_prerequisites",
    "learner_spacing",
    "probe_sessions",
    "probe_trials",
    "learner_factors",
    "learner_dimensions",
    "learner_hypotheses",
    "learner_preferences",
)


def _in_list(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{value}'" for value in values)


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE skill_prerequisites (
            tenant_id    uuid NOT NULL REFERENCES tenants (id) ON DELETE CASCADE,
            skill        text NOT NULL,
            prerequisite text NOT NULL,
            declared_by  text NOT NULL DEFAULT 'host',
            created_at   timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, skill, prerequisite),
            CONSTRAINT skill_prerequisites_distinct CHECK (skill <> prerequisite),
            CONSTRAINT skill_prerequisites_shape
                CHECK (skill ~ '^[a-z][a-z0-9_.-]{0,63}$'
                   AND prerequisite ~ '^[a-z][a-z0-9_.-]{0,63}$')
        )
        """
    )
    op.execute(
        """
        CREATE TABLE learner_spacing (
            tenant_id        uuid NOT NULL REFERENCES tenants (id) ON DELETE CASCADE,
            learner_id       text NOT NULL,
            skill            text NOT NULL,
            reps             integer NOT NULL DEFAULT 0,
            half_life_hours  double precision NOT NULL DEFAULT 24.0,
            last_reviewed_at timestamptz,
            due_at           timestamptz NOT NULL DEFAULT now(),
            weights          jsonb NOT NULL DEFAULT '{}'::jsonb,
            updated_at       timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, learner_id, skill),
            CONSTRAINT learner_spacing_reps_sane CHECK (reps BETWEEN 0 AND 10000),
            CONSTRAINT learner_spacing_half_life_range
                CHECK (half_life_hours BETWEEN 0.25 AND 9600)
        )
        """
    )
    op.execute(
        """
        CREATE TABLE probe_sessions (
            id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            tenant_id     uuid NOT NULL REFERENCES tenants (id) ON DELETE CASCADE,
            learner_id    text NOT NULL,
            task_id       text NOT NULL,
            seed          bigint NOT NULL,
            status        text NOT NULL DEFAULT 'open',
            practice      boolean NOT NULL DEFAULT true,
            stimulus_count integer NOT NULL DEFAULT 0,
            started_at    timestamptz NOT NULL DEFAULT now(),
            completed_at  timestamptz,
            CONSTRAINT probe_sessions_status_known
                CHECK (status IN ('open', 'completed', 'abandoned')),
            CONSTRAINT probe_sessions_seed_62bit
                CHECK (seed >= 0 AND seed < 4611686018427387904),
            CONSTRAINT probe_sessions_task_shape
                CHECK (task_id ~ '^[a-z][a-z0-9_.-]{0,63}$'),
            CONSTRAINT probe_sessions_stimulus_count_sane
                CHECK (stimulus_count BETWEEN 0 AND 1000)
        )
        """
    )
    op.execute(
        """
        CREATE INDEX probe_sessions_learner_idx
            ON probe_sessions (tenant_id, learner_id, started_at DESC)
        """
    )
    op.execute(
        """
        CREATE TABLE probe_trials (
            id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            tenant_id   uuid NOT NULL REFERENCES tenants (id) ON DELETE CASCADE,
            session_id  uuid NOT NULL REFERENCES probe_sessions (id) ON DELETE CASCADE,
            trial_index integer NOT NULL,
            stimulus    jsonb NOT NULL,
            response    jsonb NOT NULL DEFAULT '{}'::jsonb,
            correct     boolean NOT NULL,
            scored      boolean NOT NULL DEFAULT true,
            latency_ms  integer,
            created_at  timestamptz NOT NULL DEFAULT now(),
            UNIQUE (session_id, trial_index),
            CONSTRAINT probe_trials_index_sane CHECK (trial_index BETWEEN 0 AND 1000),
            CONSTRAINT probe_trials_latency_sane
                CHECK (latency_ms IS NULL OR latency_ms BETWEEN 0 AND 86_400_000)
        )
        """
    )
    op.execute(
        """
        CREATE TABLE learner_factors (
            tenant_id  uuid NOT NULL REFERENCES tenants (id) ON DELETE CASCADE,
            learner_id text NOT NULL,
            factor     text NOT NULL,
            low        double precision NOT NULL,
            high       double precision NOT NULL,
            n          integer NOT NULL DEFAULT 0,
            updated_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, learner_id, factor),
            -- A range, not a score. The CHECK is the promise: no scalar exists
            -- for a factor, so no endpoint can serve one.
            CONSTRAINT learner_factors_ordered
                CHECK (low >= 0 AND high <= 1 AND low <= high),
            CONSTRAINT learner_factors_n_sane CHECK (n >= 0)
        )
        """
    )
    op.execute(
        """
        CREATE TABLE learner_dimensions (
            tenant_id   uuid NOT NULL REFERENCES tenants (id) ON DELETE CASCADE,
            learner_id  text NOT NULL,
            dimension   text NOT NULL,
            low         double precision NOT NULL,
            high        double precision NOT NULL,
            brier_score double precision,
            ece         double precision,
            n           integer NOT NULL DEFAULT 0,
            updated_at  timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, learner_id, dimension),
            CONSTRAINT learner_dimensions_ordered
                CHECK (low >= 0 AND high <= 1 AND low <= high),
            CONSTRAINT learner_dimensions_calibration
                CHECK (
                    (brier_score IS NULL OR brier_score BETWEEN 0 AND 1)
                    AND (ece IS NULL OR ece BETWEEN 0 AND 1)
                )
        )
        """
    )
    banned = (
        r"(lazy|unmotivated|low ability|not smart|adhd|dyslexic|learning disabled"
        r"|attention deficit|gifted|fixed mindset|can''t learn|bad at"
        r"|visual learner|auditory learner|kinesthetic learner|left-brained"
        r"|right-brained|(^|[^a-z])iq([^a-z]|$))"
    )
    op.execute(
        f"""
        CREATE TABLE learner_hypotheses (
            id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            tenant_id   uuid NOT NULL REFERENCES tenants (id) ON DELETE CASCADE,
            learner_id  text NOT NULL,
            detector    text NOT NULL,
            statement   text NOT NULL,
            mechanism   text NOT NULL,
            falsification text NOT NULL,
            strategy    text NOT NULL,
            status      text NOT NULL DEFAULT 'candidate',
            supports    integer NOT NULL DEFAULT 0,
            refutes     integer NOT NULL DEFAULT 0,
            confidence  double precision NOT NULL DEFAULT 0.3,
            evidence    jsonb NOT NULL DEFAULT '{{}}'::jsonb,
            created_at  timestamptz NOT NULL DEFAULT now(),
            updated_at  timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT learner_hypotheses_status_known
                CHECK (status IN ({_in_list(HYPOTHESIS_STATUSES)})),
            CONSTRAINT learner_hypotheses_counts_sane
                CHECK (supports >= 0 AND refutes >= 0),
            CONSTRAINT learner_hypotheses_confidence_range
                CHECK (confidence BETWEEN 0 AND 1),
            -- The validator is here, in the table, because a service can be
            -- bypassed by a migration or a console and a table cannot.
            CONSTRAINT learner_hypotheses_no_trait_language
                CHECK (
                    statement !~* '{banned}'
                    AND falsification !~* '{banned}'
                )
        )
        """
    )
    op.execute(
        """
        CREATE INDEX learner_hypotheses_open_idx
            ON learner_hypotheses (tenant_id, learner_id, status, updated_at DESC)
        """
    )
    op.execute(
        """
        CREATE TABLE learner_preferences (
            tenant_id  uuid NOT NULL REFERENCES tenants (id) ON DELETE CASCADE,
            learner_id text NOT NULL,
            preferences jsonb NOT NULL DEFAULT '{}'::jsonb,
            updated_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, learner_id),
            CONSTRAINT learner_preferences_object
                CHECK (jsonb_typeof(preferences) = 'object')
        )
        """
    )

    for table in TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"""
            CREATE POLICY tenant_isolation ON {table}
              USING      ({TENANT_PREDICATE})
              WITH CHECK ({TENANT_PREDICATE})
            """
        )

    op.execute(
        "GRANT SELECT, INSERT, UPDATE, DELETE ON skill_prerequisites, learner_spacing,"
        " probe_sessions, probe_trials, learner_factors, learner_dimensions,"
        " learner_hypotheses, learner_preferences TO adapt_app"
    )


def downgrade() -> None:
    for table in reversed(TABLES):
        op.execute(f"DROP TABLE IF EXISTS {table}")
