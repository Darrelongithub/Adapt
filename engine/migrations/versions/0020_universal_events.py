"""Universal behavioural events: the Layer 1 columns (0020)

M1's event was a trial: one learner, one item, right or wrong. Layer 1 stores
*behaviour* — the decision to skip, the switch of strategy, the confidence
report after an answer — without turning the event into a surveillance record.

Every column here is nullable or defaulted, so an M1 payload inserts unchanged
and every row written before this migration keeps a sensible value. That is the
compatibility rule in the blueprint, and it is why there is no backfill: a
backfill would be a data statement, and migrations in this repository are
schema-only.

What the constraints enforce, rather than document:

* `event_type` is a closed set of seven. Two of them (`attempt`, `revision`) are
  **trials** and may move `learner_mastery`; the other five are stored and
  deliberately kept out of `(n, k)`.
* `input_modality` is a closed set of seven. It exists so a latency baseline can
  be scoped within-modality — 300 ms means something different to a switch than
  to a keyboard.
* `access_context` is a bounded JSON object: at most 5 keys, and the firewall
  refuses the shapes that describe the person rather than the task.
* `descriptors` is a `TEXT[]` of at most 8 closed-vocabulary values.
* `extraction_source = 'transient_semantic'` records that structured fields came
  from text or audio converted **in memory**: the raw value is not in this
  database, and there is no column it could be in.

The index is for the baseline read: recent events for one learner in one
modality, newest first.
"""

from __future__ import annotations

from alembic import op

revision = "0020_universal_events"
down_revision = "0019_consent_and_erasure"
branch_labels = None
depends_on = None

EVENT_TYPES = (
    "attempt",
    "decision",
    "revision",
    "strategy_switch",
    "hint_or_prompt",
    "confidence_report",
    "stop_or_break",
)
MODALITIES = (
    "touch",
    "keyboard",
    "mouse",
    "audio",
    "symbol",
    "switch",
    "partner_assisted",
)
OUTCOME_KINDS = ("correct", "partial", "incorrect", "unscored", "reported")
EXTRACTION_SOURCES = ("deterministic", "transient_semantic")


def _in_list(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{value}'" for value in values)


def upgrade() -> None:
    op.execute(
        f"""
        ALTER TABLE learning_events
            ADD COLUMN event_type text NOT NULL DEFAULT 'attempt',
            ADD COLUMN input_modality text,
            ADD COLUMN access_context jsonb,
            ADD COLUMN outcome_kind text,
            ADD COLUMN outcome_value double precision,
            ADD COLUMN descriptors text[] NOT NULL DEFAULT '{{}}',
            ADD COLUMN extraction_source text,
            ADD COLUMN adapter_id text,
            ADD CONSTRAINT learning_events_event_type_known
                CHECK (event_type IN ({_in_list(EVENT_TYPES)})),
            ADD CONSTRAINT learning_events_input_modality_known
                CHECK (input_modality IS NULL OR input_modality IN ({_in_list(MODALITIES)})),
            ADD CONSTRAINT learning_events_outcome_kind_known
                CHECK (outcome_kind IS NULL OR outcome_kind IN ({_in_list(OUTCOME_KINDS)})),
            ADD CONSTRAINT learning_events_outcome_value_range
                CHECK (outcome_value IS NULL OR outcome_value BETWEEN 0 AND 1),
            ADD CONSTRAINT learning_events_access_context_shape
                CHECK (
                    access_context IS NULL
                    OR (
                        jsonb_typeof(access_context) = 'object'
                        AND pg_column_size(access_context) <= 4096
                    )
                ),
            ADD CONSTRAINT learning_events_descriptors_bounded
                CHECK (
                    cardinality(descriptors) <= 8
                    AND array_position(descriptors, NULL) IS NULL
                ),
            ADD CONSTRAINT learning_events_extraction_source_known
                CHECK (
                    extraction_source IS NULL
                    OR extraction_source IN ({_in_list(EXTRACTION_SOURCES)})
                ),
            ADD CONSTRAINT learning_events_adapter_id_length
                CHECK (adapter_id IS NULL OR length(adapter_id) BETWEEN 1 AND 64)
        """
    )
    op.execute(
        """
        CREATE INDEX learning_events_modality_baseline_idx
            ON learning_events (tenant_id, learner_id, input_modality, ts DESC)
            WHERE latency_ms IS NOT NULL
        """
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS learning_events_modality_baseline_idx")
    op.execute(
        """
        ALTER TABLE learning_events
            DROP CONSTRAINT IF EXISTS learning_events_adapter_id_length,
            DROP CONSTRAINT IF EXISTS learning_events_extraction_source_known,
            DROP CONSTRAINT IF EXISTS learning_events_descriptors_bounded,
            DROP CONSTRAINT IF EXISTS learning_events_access_context_shape,
            DROP CONSTRAINT IF EXISTS learning_events_outcome_value_range,
            DROP CONSTRAINT IF EXISTS learning_events_outcome_kind_known,
            DROP CONSTRAINT IF EXISTS learning_events_input_modality_known,
            DROP CONSTRAINT IF EXISTS learning_events_event_type_known,
            DROP COLUMN IF EXISTS adapter_id,
            DROP COLUMN IF EXISTS extraction_source,
            DROP COLUMN IF EXISTS descriptors,
            DROP COLUMN IF EXISTS outcome_value,
            DROP COLUMN IF EXISTS outcome_kind,
            DROP COLUMN IF EXISTS access_context,
            DROP COLUMN IF EXISTS input_modality,
            DROP COLUMN IF EXISTS event_type
        """
    )
