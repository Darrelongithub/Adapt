"""Layer 2b: the model registry, shadow predictions and the active pointer (0023)

Four things, and the smallest set that makes "a model may never change a served
response until a gate says so" a property of the database:

* `tenants.cross_tenant_training_opt_in` — **default false**. Training one
  tenant's model on another tenant's learners is a decision a tenant makes, not
  a convenience we assume. The column exists so the assumption is visible in the
  schema rather than in a config file.
* `model_versions` — an immutable description of a candidate: its kind, the
  SHA-256 of its artifact, its coefficients, the feature order, how many rows it
  saw, and the gate report. `status` moves candidate → shadow → active, and the
  CHECKs make "active without a gate report" impossible to write.
* `shadow_predictions` — what a candidate *would* have said. RLS, no serving
  path reads it, and it costs nothing (it is our measurement, not the host's
  request).
* `active_model_pointers` — one row per tenant, nullable. `NULL` means the
  deterministic baseline, which is the only state that needs no model at all.

Schema-only: no INSERT/UPDATE/DELETE.
"""

from __future__ import annotations

from alembic import op

revision = "0023_model_registry_shadow"
down_revision = "0022_profiles_a11y_contestation"
branch_labels = None
depends_on = None

TENANT_PREDICATE = "tenant_id = nullif(current_setting('adapt.tenant_id', true), '')::uuid"

STATUSES = ("candidate", "shadow", "active", "rejected", "retired")
KINDS = ("baseline", "linear", "onnx")

TABLES = (
    "model_versions",
    "shadow_predictions",
    "active_model_pointers",
)


def _in_list(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{value}'" for value in values)


def upgrade() -> None:
    op.execute(
        "ALTER TABLE tenants ADD COLUMN cross_tenant_training_opt_in boolean NOT NULL DEFAULT false"
    )

    op.execute(
        f"""
        CREATE TABLE model_versions (
            tenant_id       uuid NOT NULL REFERENCES tenants (id) ON DELETE CASCADE,
            id              text NOT NULL,
            version         integer NOT NULL DEFAULT 1,
            kind            text NOT NULL,
            artifact_sha256 bytea NOT NULL,
            artifact_bytes  integer NOT NULL DEFAULT 0,
            coefficients    jsonb NOT NULL DEFAULT '{{}}'::jsonb,
            feature_names   text[] NOT NULL,
            trained_on      integer NOT NULL DEFAULT 0,
            -- The gate's own numbers live with the model. A promotion that
            -- cannot show its report is a promotion nobody can audit.
            gate_report     jsonb,
            status          text NOT NULL DEFAULT 'candidate',
            created_at      timestamptz NOT NULL DEFAULT now(),
            promoted_at     timestamptz,
            PRIMARY KEY (tenant_id, id),
            CONSTRAINT model_versions_id_shape CHECK (id ~ '^[a-z0-9][a-z0-9_.-]{{2,63}}$'),
            CONSTRAINT model_versions_version_positive CHECK (version >= 1),
            CONSTRAINT model_versions_kind_known CHECK (kind IN ({_in_list(KINDS)})),
            CONSTRAINT model_versions_status_known CHECK (status IN ({_in_list(STATUSES)})),
            CONSTRAINT model_versions_artifact_sha
                CHECK (octet_length(artifact_sha256) = 32),
            CONSTRAINT model_versions_features_present
                CHECK (cardinality(feature_names) > 0),
            CONSTRAINT model_versions_trained_on_sane CHECK (trained_on >= 0),
            CONSTRAINT model_versions_object
                CHECK (jsonb_typeof(coefficients) = 'object'),
            -- A model can be active only with a gate report and a promotion
            -- time; the three states move together or not at all.
            CONSTRAINT model_versions_active_shape
                CHECK (status <> 'active' OR (gate_report IS NOT NULL AND promoted_at IS NOT NULL))
        )
        """
    )

    op.execute(
        """
        CREATE TABLE shadow_predictions (
            tenant_id  uuid NOT NULL REFERENCES tenants (id) ON DELETE CASCADE,
            id         uuid NOT NULL DEFAULT gen_random_uuid(),
            model_id   text NOT NULL,
            learner_id text NOT NULL,
            decision_id uuid,
            prediction double precision NOT NULL,
            features   jsonb NOT NULL DEFAULT '{}'::jsonb,
            created_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (id),
            CONSTRAINT shadow_predictions_model_fk
                FOREIGN KEY (tenant_id, model_id)
                REFERENCES model_versions (tenant_id, id)
                ON DELETE CASCADE,
            CONSTRAINT shadow_predictions_range
                CHECK (prediction >= 0 AND prediction <= 1),
            CONSTRAINT shadow_predictions_learner_length
                CHECK (length(learner_id) BETWEEN 8 AND 64)
        )
        """
    )
    op.execute(
        """
        CREATE INDEX shadow_predictions_window_idx
            ON shadow_predictions (tenant_id, model_id, created_at DESC)
        """
    )

    op.execute(
        """
        CREATE TABLE active_model_pointers (
            tenant_id  uuid PRIMARY KEY REFERENCES tenants (id) ON DELETE CASCADE,
            model_id   text,
            reason     text,
            updated_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT active_model_pointers_model_fk
                FOREIGN KEY (tenant_id, model_id)
                REFERENCES model_versions (tenant_id, id)
                ON DELETE SET NULL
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
        "GRANT SELECT, INSERT, UPDATE, DELETE ON model_versions, shadow_predictions,"
        " active_model_pointers TO adapt_app"
    )


def downgrade() -> None:
    for table in reversed(TABLES):
        op.execute(f"DROP TABLE IF EXISTS {table}")
    op.execute("ALTER TABLE tenants DROP COLUMN IF EXISTS cross_tenant_training_opt_in")
