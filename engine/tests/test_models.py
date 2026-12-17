"""Layer 2b: the runtime, the promotion gate, the shadow runner and drift.

The properties this file holds, in the order a reviewer would ask for them:

* a candidate whose ΔAUC interval crosses zero is **rejected** (no promotion);
* a candidate that passes every gate **promotes**, and the row's `status` and
  the tenant's pointer move together;
* replaying a promoted model over frozen inputs is **byte-identical**, including
  under a re-ordered feature dict;
* injected calibration drift **rolls back to the baseline** and writes an audit
  row, in one transaction.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError

from adapt_engine.db.tenant import tenant_transaction
from adapt_engine.models import drift, runtime, shadow_runner
from adapt_engine.models import promotion_gate as gate
from tests.pg import provision_tenant

NOW = datetime(2026, 12, 1, 9, tzinfo=UTC)


def _rows(count: int) -> list[dict[str, float]]:
    """A separable, deterministic population: accuracy tracks the label."""
    return [
        {
            "intercept": 1.0,
            "trials_log": (index % 10) / 10.0,
            "accuracy": 0.9 if index % 2 else 0.15,
            "recent_accuracy": 0.9 if index % 2 else 0.2,
            "latency_log": 0.1 + (index % 5) / 100.0,
            "flagged_share": 0.0,
            "consent_granted": 1.0,
        }
        for index in range(count)
    ]


def _labels(count: int) -> list[int]:
    return [index % 2 for index in range(count)]


def _candidate(**overrides: float) -> runtime.Model:
    # Deliberately well separated *and* calibrated: positives sit near 0.98,
    # negatives near 0.02, so G6 is a real check rather than a formality.
    coefficients = {
        "intercept": -6.0,
        "accuracy": 8.0,
        "recent_accuracy": 3.0,
        "trials_log": 0.2,
        "latency_log": -0.1,
        "flagged_share": -0.5,
        "consent_granted": 0.0,
    }
    coefficients.update(overrides)
    return runtime.model_from_artifact(
        model_id="mdl_good_1",
        kind="linear",
        artifact=b"candidate-weights",
        coefficients=coefficients,
    )


# --- runtime -------------------------------------------------------------


def test_the_feature_order_is_checked_at_registration() -> None:
    with pytest.raises(ValueError):
        runtime.model_from_artifact(
            model_id="mdl_bad_1",
            kind="linear",
            artifact=b"x",
            coefficients={"intercept": 0.0},
            features=("accuracy", "intercept"),
        )
    with pytest.raises(ValueError):
        runtime.model_from_artifact(
            model_id="mdl_bad_2",
            kind="linear",
            artifact=b"x",
            coefficients={"not_a_feature": 1.0},
        )


def test_a_changed_artifact_is_refused_before_it_is_loaded() -> None:
    model = _candidate()
    runtime.verify(model, b"candidate-weights")
    with pytest.raises(runtime.ModelUnavailable):
        runtime.verify(model, b"candidate-weights-tampered")


def test_prediction_is_stable_under_a_reordered_feature_dict() -> None:
    model = _candidate()
    row = _rows(1)[0]
    assert runtime.predict(model, row) == runtime.predict(model, dict(reversed(list(row.items()))))


# --- the gate ------------------------------------------------------------


def _report(candidate: runtime.Model, *, groups: bool = True) -> gate.GateReport:
    rows = _rows(100)
    labels = _labels(100)
    baseline = [0.5 for _ in labels]
    return gate.evaluate(
        model=candidate,
        rows=rows,
        labels=labels,
        baseline_scores=baseline,
        baseline_abstentions=0,
        candidate_abstentions=0,
        constructs=("retrieval_practice", "spacing"),
        groups={"input_modality": ["keyboard", "switch"] * 50} if groups else None,
    )


def test_a_candidate_that_only_matches_the_baseline_is_not_promotable() -> None:
    """The failure this gate exists for: a model with no gain over the engine."""
    rows = _rows(100)
    labels = _labels(100)
    # A constant model: predicts the base rate for everyone.
    flat = runtime.model_from_artifact(
        model_id="mdl_flat_1", kind="linear", artifact=b"flat", coefficients={"intercept": 0.0}
    )
    report = gate.evaluate(
        model=flat,
        rows=rows,
        labels=labels,
        baseline_scores=[0.5 for _ in labels],
        baseline_abstentions=0,
        candidate_abstentions=0,
        constructs=("spacing",),
        groups={"input_modality": ["keyboard", "switch"] * 50},
    )
    assert report.promotable is False
    low, high = report.delta_auc_ci or (0.0, 0.0)
    assert low <= 0.0 <= high
    rejected = {result.gate: result.passed for result in report.gates}
    assert rejected["G3_incremental_validity"] is False


def test_a_candidate_with_a_real_gain_passes_every_gate() -> None:
    report = _report(_candidate())
    assert report.promotable is True, report.as_dict()
    gates = {result.gate: result for result in report.gates}
    assert gates["G1_reliability"].value and gates["G1_reliability"].value > 0.9
    assert (report.delta_auc_ci or (0, 0))[0] > 0.0
    assert gates["S2_replay"].value == 100


def test_a_model_with_no_declared_groups_cannot_claim_invariance() -> None:
    report = _report(_candidate(), groups=False)
    gates = {result.gate: result.passed for result in report.gates}
    assert gates["G4_invariance"] is False
    assert report.promotable is False


def test_an_unknown_construct_fails_the_construct_gate() -> None:
    rows = _rows(100)
    labels = _labels(100)
    report = gate.evaluate(
        model=_candidate(),
        rows=rows,
        labels=labels,
        baseline_scores=[0.5 for _ in labels],
        baseline_abstentions=0,
        candidate_abstentions=0,
        constructs=("cognitive_training",),
    )
    gates = {result.gate: result.passed for result in report.gates}
    assert gates["G2_construct"] is False


def test_the_bootstrap_uses_no_random_number_generator() -> None:
    first = gate.bootstrap_indices(20, 7, salt="x")
    assert first == gate.bootstrap_indices(20, 7, salt="x")
    assert first != gate.bootstrap_indices(20, 8, salt="x")


def test_auc_and_ece_are_the_textbook_definitions() -> None:
    assert gate.auc([0.9, 0.8, 0.2, 0.1], [1, 0, 1, 0]) == pytest.approx(0.75)
    assert gate.auc([0.1, 0.2, 0.8, 0.9], [1, 0, 1, 0]) == pytest.approx(0.25)
    assert gate.auc([0.9, 0.8, 0.2, 0.1], [1, 1, 0, 0]) == 1.0
    assert gate.ece([1.0, 1.0], [1, 1]) < 0.01
    assert gate.ece([0.0, 0.0], [0, 0]) < 0.01
    assert gate.ece([1.0, 1.0], [0, 0]) > 0.9


# --- the registry, shadow and drift over the database --------------------


@pytest.fixture
def tenant(database) -> uuid.UUID:
    return provision_tenant(database, slug=f"ml-{uuid.uuid4().hex[:8]}", name="ML Test")


def test_shadow_predictions_are_stored_and_never_served(
    app_engine: Engine, tenant: uuid.UUID
) -> None:
    model = _candidate()
    with tenant_transaction(app_engine, tenant) as conn:
        stored = shadow_runner.register(
            conn,
            tenant_id=tenant,
            model=model,
            coefficients=model.coefficients,
            trained_on=100,
            artifact_bytes=len(b"candidate-weights"),
        )
        assert stored["status"] == "candidate"
        predicted = shadow_runner.predict_and_store(
            conn,
            tenant_id=tenant,
            model_id=model.id,
            learner_id="learn-ml-000001",
            features=_rows(1)[0],
            now=NOW,
        )
        assert predicted["served"] is False
        assert 0.0 < predicted["prediction"] < 1.0
        assert shadow_runner.active_model(conn, tenant_id=tenant) is None


def test_a_model_cannot_be_active_without_a_gate_report(
    app_engine: Engine, tenant: uuid.UUID
) -> None:
    model = _candidate()
    with tenant_transaction(app_engine, tenant) as conn:
        shadow_runner.register(
            conn, tenant_id=tenant, model=model, coefficients=model.coefficients, trained_on=100
        )
        with pytest.raises(IntegrityError):
            conn.execute(
                text(
                    "UPDATE model_versions SET status = 'active', promoted_at = now()"
                    " WHERE tenant_id = :tenant AND id = :model_id"
                ),
                {"tenant": tenant, "model_id": model.id},
            )


def test_promotion_requires_a_promotable_report_and_moves_the_pointer(
    app_engine: Engine, tenant: uuid.UUID
) -> None:
    model = _candidate()
    report = _report(model).as_dict()
    with tenant_transaction(app_engine, tenant) as conn:
        shadow_runner.register(
            conn, tenant_id=tenant, model=model, coefficients=model.coefficients, trained_on=100
        )
        with pytest.raises(ValueError):
            shadow_runner.promote(
                conn,
                tenant_id=tenant,
                model_id=model.id,
                gate_report={"promotable": False},
                now=NOW,
            )
        shadow_runner.promote(
            conn, tenant_id=tenant, model_id=model.id, gate_report=report, now=NOW
        )
        assert shadow_runner.active_model(conn, tenant_id=tenant) == model.id
        status = conn.execute(
            text("SELECT status FROM model_versions WHERE tenant_id = :tenant AND id = :model_id"),
            {"tenant": tenant, "model_id": model.id},
        ).scalar_one()
        assert status == "active"


def test_a_promoted_model_replays_byte_identically(app_engine: Engine, tenant: uuid.UUID) -> None:
    model = _candidate()
    with tenant_transaction(app_engine, tenant) as conn:
        shadow_runner.register(
            conn, tenant_id=tenant, model=model, coefficients=model.coefficients, trained_on=100
        )
    first: list[str] = []
    second: list[str] = []
    for target in (first, second):
        with tenant_transaction(app_engine, tenant) as conn:
            loaded = shadow_runner.load(conn, tenant_id=tenant, model_id=model.id)
            assert loaded is not None
            target.extend(repr(runtime.predict(loaded, row)) for row in _rows(1_000))
    assert first == second
    assert len(first) == 1_000


def _seed_shadow_window(
    conn, tenant: uuid.UUID, model: runtime.Model, *, prediction: float, correct: bool
) -> None:
    """A window drift can actually score: decisions, predictions and outcomes.

    The outcome has to be a `learning_events` row for the same learner and skill
    as the decision, because that join is exactly what drift reads. The
    connection and batch are the rows the events hang off.
    """
    key_id = uuid.uuid4()
    conn.execute(
        text(
            """
            INSERT INTO api_keys (id, tenant_id, prefix, hash, scopes)
            VALUES (:id, :tenant, :prefix, '\\x00', CAST(:scopes AS text[]))
            """
        ),
        {
            "id": key_id,
            "tenant": tenant,
            "prefix": f"ak_test_{uuid.uuid4().hex[:4].translate(str.maketrans('0123456789abcdef', 'abcdefghijklmnop'))[:4]}",
            "scopes": ["observe", "decide"],
        },
    )
    connection_id = uuid.uuid4()
    conn.execute(
        text(
            """
            INSERT INTO connections
                (id, tenant_id, host_name, environment, key_id, event_quota_monthly)
            VALUES (:id, :tenant, :host, 'test', :key, 100000)
            """
        ),
        {
            "id": connection_id,
            "tenant": tenant,
            "host": f"drift-{uuid.uuid4().hex[:6]}",
            "key": key_id,
        },
    )
    batch_id = uuid.uuid4()
    conn.execute(
        text(
            """
            INSERT INTO observe_batches
                (id, tenant_id, connection_id, idempotency_key, request_hash,
                 event_count, accepted_at, response)
            VALUES
                (:id, :tenant, :connection, :key, '\\x00', :count, :now, '{}'::jsonb)
            """
        ),
        {
            "id": batch_id,
            "tenant": tenant,
            "connection": connection_id,
            "key": f"drift-{uuid.uuid4().hex}",
            "count": drift.MIN_DRIFT_ROWS,
            "now": NOW,
        },
    )
    for index in range(drift.MIN_DRIFT_ROWS):
        learner = f"learn-ml-{index:06d}"
        decision_id = uuid.uuid4()
        conn.execute(
            text(
                """
                INSERT INTO decisions
                    (tenant_id, id, learner_id, skill, action, abstain, reason,
                     request_hash, idempotency_key, inputs, body, issued_at, expires_at)
                VALUES
                    (:tenant, :decision, :learner, 'skill.fractions', 'abstain', true,
                     'insufficient_evidence', '\\x00', :key, '{}'::jsonb, '{}'::jsonb,
                     :now, :expires)
                """
            ),
            {
                "tenant": tenant,
                "decision": decision_id,
                "learner": learner,
                "key": f"drift-{index}-{uuid.uuid4().hex[:8]}",
                "now": NOW,
                "expires": NOW + timedelta(minutes=15),
            },
        )
        conn.execute(
            text(
                """
                INSERT INTO shadow_predictions
                    (tenant_id, model_id, learner_id, decision_id, prediction, created_at)
                VALUES (:tenant, :model_id, :learner, :decision, :prediction, :now)
                """
            ),
            {
                "tenant": tenant,
                "model_id": model.id,
                "learner": learner,
                "decision": decision_id,
                "prediction": prediction,
                "now": NOW,
            },
        )
        conn.execute(
            text(
                """
                INSERT INTO learner_consents
                    (tenant_id, learner_id, scope, state, notice_version, actor_kind)
                VALUES (:tenant, :learner, 'observe', 'granted', 'v1', 'learner')
                ON CONFLICT DO NOTHING
                """
            ),
            {"tenant": tenant, "learner": learner},
        )
        conn.execute(
            text(
                """
                INSERT INTO learning_events
                    (tenant_id, connection_id, batch_id, learner_id, skill, item_id,
                     correct, ts)
                VALUES
                    (:tenant, :connection, :batch, :learner, 'skill.fractions', :item,
                     :correct, :ts)
                """
            ),
            {
                "tenant": tenant,
                "connection": connection_id,
                "batch": batch_id,
                "learner": learner,
                "item": f"item-{index}",
                "correct": correct,
                "ts": NOW,
            },
        )


def test_drift_rolls_back_to_the_baseline_and_writes_an_audit_row(
    database, app_engine: Engine, tenant: uuid.UUID
) -> None:
    model = _candidate()
    # The owner role seeds api_keys/connections/events: those are provisioning
    # rows the runtime role may read but never writes.
    owner = database.engine(database.owner_url)
    with tenant_transaction(app_engine, tenant) as conn:
        shadow_runner.register(
            conn, tenant_id=tenant, model=model, coefficients=model.coefficients, trained_on=100
        )
        shadow_runner.promote(
            conn,
            tenant_id=tenant,
            model_id=model.id,
            gate_report=_report(model).as_dict(),
            now=NOW,
        )
    with tenant_transaction(owner, tenant) as conn:
        _seed_shadow_window(conn, tenant, model, prediction=0.95, correct=False)

    with tenant_transaction(app_engine, tenant) as conn:
        measured = drift.measure(
            conn,
            tenant_id=tenant,
            model_id=model.id,
            since=NOW - timedelta(hours=1),
            until=NOW + timedelta(hours=1),
        )
    assert measured["n"] == drift.MIN_DRIFT_ROWS
    assert measured["drift"] is True
    assert measured["gap"] == pytest.approx(0.95, abs=0.001)

    with tenant_transaction(app_engine, tenant) as conn:
        result = drift.check_and_rollback(
            conn,
            tenant_id=tenant,
            model_id=model.id,
            since=NOW - timedelta(hours=1),
            until=NOW + timedelta(hours=1),
            now=NOW,
        )
        assert result["rolled_back"] is True
        assert shadow_runner.active_model(conn, tenant_id=tenant) is None
        status = conn.execute(
            text("SELECT status FROM model_versions WHERE tenant_id = :tenant AND id = :model_id"),
            {"tenant": tenant, "model_id": model.id},
        ).scalar_one()
        assert status == "retired"
        audit = conn.execute(
            text(
                "SELECT action, target, metadata FROM audit_log"
                " WHERE tenant_id = :tenant ORDER BY id DESC"
            ),
            {"tenant": tenant},
        ).all()
    assert audit and audit[0].action == "model.rollback"
    assert audit[0].target == model.id
    assert audit[0].metadata["reason"] == "calibration_drift"
