"""Layer 3: `cognitive_support`, accessibility contracts, approval and shadow A/B (0022)

Eight tables, and each one exists to make a rule enforceable rather than
remembered.

* `learner_profiles` — which bundle of measurement rules a learner is served
  under. The table carries a CHECK calling `adapt_settings_clean`, so a settings
  document that names an ability score, percentile, streak or countdown cannot
  be written by *any* code path, including a console or a migration.
* `declared_surfaces` — what a host's surface says it can render: response
  modes, reading level, audio, adjustable timing, targets per screen. The engine
  refuses to serve an instrument whose requirements the surface does not list.
* `single_case_observations` — the seven outcomes ADR-001 measures instead of
  ability, with the phase (baseline / intervention / maintenance /
  generalisation) and whether the trial was assisted. Independence is computed
  only from unassisted trials, so the flag has to be on the row.
* `decision_responses` — `accept` / `later` / `no` / `contest`, one per decision.
  `later` must carry a snooze time (the default is seven days, computed in the
  service); `no` suppresses that suggestion for that skill.
* `approved_adaptations` — the only thing that may be applied. The composite
  foreign key `(tenant_id, response_id, response)` points at a response whose
  `response` is `accept`, so "apply without accept" fails in the database even
  if a service forgets to check.
* `observation_annotations` — contest / context / retraction, with a weight.
  Annotations **add**; nothing here can delete an observation, because
  down-weighting is the most a disagreement is allowed to do.
* `experiment_assignments` and `matched_checks` — shadow A/B: a deterministic
  arm per (learner, experiment), and the paired pre/post numbers that decide
  whether the shadow arm is better.

Cross-profile refusal is a foreign key, not a check: every learner-scoped table
references `(tenant_id, learner_id, profile)` on `learner_profiles`, so a
`cognitive_support` observation cannot hang off an `adult_general` learner.

Every table uses `ENABLE` + `FORCE ROW LEVEL SECURITY` and both `USING` and
`WITH CHECK` policies on `current_setting('adapt.tenant_id', true)::uuid`.

Schema-only: no INSERT/UPDATE/DELETE.
"""

from __future__ import annotations

from alembic import op

revision = "0022_profiles_a11y_contestation"
down_revision = "0021_l2_behavioural_model"
branch_labels = None
depends_on = None

TENANT_PREDICATE = "tenant_id = nullif(current_setting('adapt.tenant_id', true), '')::uuid"

PROFILES = ("adult_general", "cognitive_support")

#: ADR-001 §1: measured instead of ability. The list is closed here so a route
#: cannot invent "iq" as an outcome.
OUTCOMES = (
    "independence_level",
    "prompt_fading_rate",
    "time_to_criterion",
    "errors_to_acquisition",
    "maintenance",
    "generalisation",
    "engagement",
)

PHASES = ("baseline", "intervention", "maintenance", "generalisation")
RESPONSES = ("accept", "later", "no", "contest")
ANNOTATION_KINDS = ("contest", "context", "retraction")

TABLES = (
    "learner_profiles",
    "declared_surfaces",
    "single_case_observations",
    "decision_responses",
    "approved_adaptations",
    "observation_annotations",
    "experiment_assignments",
    "matched_checks",
)

#: Key stems ADR-001 forbids in a profile's settings. Matched case-insensitively
#: against each top-level JSON key, so `ability_score`, `abilityScore` and
#: `core_ability_score_v2` all hit the same wall.
PROHIBITED_KEY_PATTERN = (
    "ability_?score|abilityscore|percentile|mental_?age|"
    "(^|_)(iq|rank)(_|$)|streak|countdown|composite_score"
)


def _in_list(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{value}'" for value in values)


def upgrade() -> None:
    # The pure predicate is a function rather than a CHECK expression because a
    # CHECK may not contain a subquery, and "no key in this object matches" is
    # exactly a subquery over `jsonb_object_keys`.
    op.execute(
        f"""
        CREATE FUNCTION adapt_settings_clean(doc jsonb) RETURNS boolean
        LANGUAGE sql IMMUTABLE AS $$
            SELECT NOT EXISTS (
                SELECT 1
                  FROM jsonb_object_keys(doc) AS key
                 WHERE key ~* '{PROHIBITED_KEY_PATTERN}'
            )
        $$
        """
    )

    op.execute(
        f"""
        CREATE TABLE learner_profiles (
            tenant_id  uuid NOT NULL REFERENCES tenants (id) ON DELETE CASCADE,
            learner_id text NOT NULL,
            profile    text NOT NULL,
            version    integer NOT NULL DEFAULT 1,
            settings   jsonb NOT NULL DEFAULT '{{}}'::jsonb,
            created_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, learner_id),
            -- The parent key child tables reference, so a cross-profile row is a
            -- referential violation rather than a convention.
            CONSTRAINT learner_profiles_identity UNIQUE (tenant_id, learner_id, profile),
            CONSTRAINT learner_profiles_known
                CHECK (profile IN ({_in_list(PROFILES)})),
            CONSTRAINT learner_profiles_version_positive CHECK (version >= 1),
            CONSTRAINT learner_profiles_id_length
                CHECK (length(learner_id) BETWEEN 8 AND 64),
            CONSTRAINT learner_profiles_object
                CHECK (jsonb_typeof(settings) = 'object'),
            -- ADR-001 §1/§8: no ability scores, percentiles, mental age, ranks,
            -- streaks or countdowns. The wall is here, in the table.
            CONSTRAINT learner_profiles_no_prohibited_keys
                CHECK (adapt_settings_clean(settings))
        )
        """
    )

    op.execute(
        """
        CREATE TABLE declared_surfaces (
            tenant_id   uuid NOT NULL REFERENCES tenants (id) ON DELETE CASCADE,
            surface_id  text NOT NULL,
            capabilities jsonb NOT NULL,
            updated_at  timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, surface_id),
            CONSTRAINT declared_surfaces_id_shape
                CHECK (surface_id ~ '^[a-z0-9][a-z0-9_.-]{1,63}$'),
            CONSTRAINT declared_surfaces_object
                CHECK (jsonb_typeof(capabilities) = 'object')
        )
        """
    )

    op.execute(
        f"""
        CREATE TABLE single_case_observations (
            tenant_id   uuid NOT NULL REFERENCES tenants (id) ON DELETE CASCADE,
            id          uuid NOT NULL DEFAULT gen_random_uuid(),
            learner_id  text NOT NULL,
            profile     text NOT NULL,
            outcome     text NOT NULL,
            phase       text NOT NULL DEFAULT 'intervention',
            value       double precision NOT NULL,
            target      double precision,
            trials      integer,
            session_id  text,
            -- Independence is computed only from unassisted trials; recording
            -- assistance is what keeps a facilitator's help from reading as
            -- ability (ADR-001 §7, "facilitator-driven data").
            assisted    boolean NOT NULL DEFAULT false,
            note        text,
            recorded_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (id),
            CONSTRAINT single_case_observations_identity UNIQUE (tenant_id, id),
            CONSTRAINT single_case_observations_profile_fk
                FOREIGN KEY (tenant_id, learner_id, profile)
                REFERENCES learner_profiles (tenant_id, learner_id, profile)
                ON DELETE CASCADE,
            CONSTRAINT single_case_observations_outcome_known
                CHECK (outcome IN ({_in_list(OUTCOMES)})),
            CONSTRAINT single_case_observations_phase_known
                CHECK (phase IN ({_in_list(PHASES)})),
            CONSTRAINT single_case_observations_value_range
                CHECK (value >= 0 AND (target IS NULL OR target >= 0)),
            CONSTRAINT single_case_observations_trials_sane
                CHECK (trials IS NULL OR trials >= 0)
        )
        """
    )
    op.execute(
        """
        CREATE INDEX single_case_observations_window_idx
            ON single_case_observations (tenant_id, learner_id, outcome, recorded_at DESC)
        """
    )

    # `decisions` has `id` as its primary key; the composite key is what lets a
    # tenant-scoped response reference it without a second tenant check.
    op.execute(
        "ALTER TABLE decisions ADD CONSTRAINT decisions_tenant_identity UNIQUE (tenant_id, id)"
    )

    op.execute(
        f"""
        CREATE TABLE decision_responses (
            tenant_id   uuid NOT NULL REFERENCES tenants (id) ON DELETE CASCADE,
            id          uuid NOT NULL DEFAULT gen_random_uuid(),
            decision_id uuid NOT NULL,
            learner_id  text NOT NULL,
            profile     text NOT NULL,
            response    text NOT NULL,
            -- `later` is a snooze, and a snooze without a time is a no-op that
            -- looks like an answer. The service defaults it to +7 days.
            snooze_until timestamptz,
            note        text,
            created_at  timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (id),
            -- The accept-only foreign key in `approved_adaptations` targets this
            -- pair, so `response` has to be part of a unique key.
            CONSTRAINT decision_responses_identity UNIQUE (tenant_id, id, response),
            CONSTRAINT decision_responses_once UNIQUE (tenant_id, decision_id),
            CONSTRAINT decision_responses_profile_fk
                FOREIGN KEY (tenant_id, learner_id, profile)
                REFERENCES learner_profiles (tenant_id, learner_id, profile)
                ON DELETE CASCADE,
            CONSTRAINT decision_responses_decision_fk
                FOREIGN KEY (tenant_id, decision_id)
                REFERENCES decisions (tenant_id, id)
                ON DELETE CASCADE,
            CONSTRAINT decision_responses_known
                CHECK (response IN ({_in_list(RESPONSES)})),
            CONSTRAINT decision_responses_snooze_shape
                CHECK (response <> 'later' OR snooze_until IS NOT NULL)
        )
        """
    )

    op.execute(
        """
        CREATE TABLE approved_adaptations (
            tenant_id   uuid NOT NULL REFERENCES tenants (id) ON DELETE CASCADE,
            id          uuid NOT NULL DEFAULT gen_random_uuid(),
            decision_id uuid NOT NULL,
            learner_id  text NOT NULL,
            profile     text NOT NULL,
            response_id uuid NOT NULL,
            -- Always 'accept'. It is a column so it can be part of the foreign
            -- key: the database refuses an adaptation approved by anything else.
            response    text NOT NULL DEFAULT 'accept',
            strategy    text NOT NULL,
            status      text NOT NULL DEFAULT 'approved',
            created_at  timestamptz NOT NULL DEFAULT now(),
            applied_at  timestamptz,
            PRIMARY KEY (id),
            CONSTRAINT approved_adaptations_profile_fk
                FOREIGN KEY (tenant_id, learner_id, profile)
                REFERENCES learner_profiles (tenant_id, learner_id, profile)
                ON DELETE CASCADE,
            CONSTRAINT approved_adaptations_accept_only
                FOREIGN KEY (tenant_id, response_id, response)
                REFERENCES decision_responses (tenant_id, id, response)
                ON DELETE CASCADE,
            CONSTRAINT approved_adaptations_response_accept CHECK (response = 'accept'),
            CONSTRAINT approved_adaptations_status_known
                CHECK (status IN ('approved', 'applied', 'expired')),
            CONSTRAINT approved_adaptations_applied_shape
                CHECK (status <> 'applied' OR applied_at IS NOT NULL)
        )
        """
    )

    op.execute(
        f"""
        CREATE TABLE observation_annotations (
            tenant_id      uuid NOT NULL REFERENCES tenants (id) ON DELETE CASCADE,
            id             uuid NOT NULL DEFAULT gen_random_uuid(),
            learner_id     text NOT NULL,
            profile        text NOT NULL,
            observation_id uuid NOT NULL,
            kind           text NOT NULL,
            -- Weight multiplies the observation's contribution. It never
            -- reaches zero: a disagreement down-weights, it does not delete.
            weight         double precision NOT NULL DEFAULT 0.5,
            note           text,
            created_at     timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (id),
            CONSTRAINT observation_annotations_profile_fk
                FOREIGN KEY (tenant_id, learner_id, profile)
                REFERENCES learner_profiles (tenant_id, learner_id, profile)
                ON DELETE CASCADE,
            CONSTRAINT observation_annotations_observation_fk
                FOREIGN KEY (tenant_id, observation_id)
                REFERENCES single_case_observations (tenant_id, id)
                ON DELETE CASCADE,
            CONSTRAINT observation_annotations_kind_known
                CHECK (kind IN ({_in_list(ANNOTATION_KINDS)})),
            CONSTRAINT observation_annotations_weight_range
                CHECK (weight > 0 AND weight <= 1)
        )
        """
    )

    op.execute(
        """
        CREATE TABLE experiment_assignments (
            tenant_id     uuid NOT NULL REFERENCES tenants (id) ON DELETE CASCADE,
            id            uuid NOT NULL DEFAULT gen_random_uuid(),
            experiment_id text NOT NULL,
            learner_id    text NOT NULL,
            arm           text NOT NULL,
            assigned_at   timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (id),
            CONSTRAINT experiment_assignments_once
                UNIQUE (tenant_id, experiment_id, learner_id),
            CONSTRAINT experiment_assignments_shape
                CHECK (experiment_id ~ '^[a-z0-9][a-z0-9_.-]{1,63}$'),
            CONSTRAINT experiment_assignments_arm_known CHECK (arm IN ('a', 'b'))
        )
        """
    )

    op.execute(
        """
        CREATE TABLE matched_checks (
            tenant_id     uuid NOT NULL REFERENCES tenants (id) ON DELETE CASCADE,
            id            uuid NOT NULL DEFAULT gen_random_uuid(),
            experiment_id text NOT NULL,
            learner_id    text NOT NULL,
            arm           text NOT NULL,
            metric        text NOT NULL,
            value         double precision NOT NULL,
            recorded_at   timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (id),
            CONSTRAINT matched_checks_arm_known CHECK (arm IN ('a', 'b')),
            CONSTRAINT matched_checks_metric_shape
                CHECK (metric ~ '^[a-z][a-z0-9_.-]{0,63}$')
        )
        """
    )
    op.execute(
        """
        CREATE INDEX matched_checks_experiment_idx
            ON matched_checks (tenant_id, experiment_id, arm, recorded_at DESC)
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
        "GRANT SELECT, INSERT, UPDATE, DELETE ON learner_profiles, declared_surfaces,"
        " single_case_observations, decision_responses, approved_adaptations,"
        " observation_annotations, experiment_assignments, matched_checks TO adapt_app"
    )


def downgrade() -> None:
    for table in reversed(TABLES):
        op.execute(f"DROP TABLE IF EXISTS {table}")
    op.execute("ALTER TABLE decisions DROP CONSTRAINT IF EXISTS decisions_tenant_identity")
    op.execute("DROP FUNCTION IF EXISTS adapt_settings_clean(jsonb)")
