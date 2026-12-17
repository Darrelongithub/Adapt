"""Layer 2a: PGLR, probes, detectors, hypotheses, stuck detection and the routes.

The four claims this file exists to hold:

* **A probe resumes exactly.** Rebuilding the stimulus from `(seed, task_id,
  index)` gives the identical item, which is what makes a session resumable on
  another device and a replay meaningful.
* **A factor/dimension is a range.** No response here carries a scalar about a
  person, and the database CHECK refuses a reversed pair.
* **Trait language cannot be stored**, not even by the database bypassing the
  service.
* **Preferences never move model state**, and a key that tries is reported.
"""

from __future__ import annotations

import math
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError

from adapt_engine.auth.rate_limit import FailureLimiter
from adapt_engine.clock import SystemClock
from adapt_engine.db.tenant import tenant_transaction
from adapt_engine.decide import stuck as stuck_rules
from adapt_engine.hypotheses import service as hypotheses
from adapt_engine.l2 import service as l2
from adapt_engine.main import create_app
from adapt_engine.patterns import detectors
from adapt_engine.probes import engine as probes
from adapt_engine.probes import tasks as probe_tasks
from adapt_engine.spacing import pglr
from tests.conftest import make_settings
from tests.pg import bootstrap_key, provision_tenant

LEARNER = "learn-l2-000001"


# --- PGLR (pure) ----------------------------------------------------------


def test_the_target_lag_is_half_life_times_log2_one_over_p() -> None:
    assert pglr.lag_for_target(100.0, 0.85) == pytest.approx(100 * math.log2(1 / 0.85))
    assert pglr.expected_recall(100.0, pglr.lag_for_target(100.0, 0.85)) == pytest.approx(0.85)


def test_half_lives_are_clamped_and_labels_follow_the_convention() -> None:
    model = pglr.HalfLifeModel(weights=(20.0, *pglr.DEFAULT_WEIGHTS[1:]))
    features = pglr.features(reps=1, prev_lag_hours=1, difficulty=0.5, recent_success=0.5)
    assert model.predict_hours(features) == pglr.MAX_HALF_LIFE_H
    assert pglr.label_half_life(10.0, True) == pytest.approx(15.0)
    assert pglr.label_half_life(10.0, False) == pytest.approx(5.0)
    assert pglr.label_half_life(0.0, False) == pglr.MIN_HALF_LIFE_H


def test_the_fit_is_deterministic_and_shrinks_toward_the_prior() -> None:
    rows = [
        pglr.Review(
            reps_before=reps,
            lag_hours=24.0,
            difficulty=0.5,
            recent_success=0.7,
            recalled=reps % 2 == 0,
        ).as_row()
        for reps in range(12)
    ]
    first = pglr.fit_half_life(rows)
    second = pglr.fit_half_life(rows)
    assert first.weights == second.weights
    assert first.n == 12
    assert first.rmse_log2 is not None

    tiny = pglr.fit_half_life(rows[:2])
    assert tiny.weights == pglr.DEFAULT_WEIGHTS, "fewer than three rows is a prior"


# --- probes (pure) --------------------------------------------------------


def test_every_task_is_registered_and_seeded_under_62_bits() -> None:
    assert len(probe_tasks.TASKS) == 6
    seed = probe_tasks.seed_of("probe", "tenant", "learner", "task", "nonce")
    assert 0 <= seed < (1 << 62)
    assert seed == probe_tasks.seed_of("probe", "tenant", "learner", "task", "nonce")


@pytest.mark.parametrize("task_id", sorted(probe_tasks.TASKS))
def test_a_probe_resumes_to_the_identical_next_stimulus(task_id: str) -> None:
    seed = probe_tasks.seed_of(task_id, "resume")
    first = probes.next_stimulus(seed=seed, task_id=task_id, trial_index=0)
    again = probes.next_stimulus(seed=seed, task_id=task_id, trial_index=0)
    assert first == again
    assert first["practice"] is True
    assert first["scored"] is False

    second = probes.next_stimulus(seed=seed, task_id=task_id, trial_index=1)
    assert second["practice"] is False and second["scored"] is True
    assert second != first


@pytest.mark.parametrize("task_id", sorted(probe_tasks.TASKS))
def test_the_correct_answer_scores_and_a_wrong_one_does_not(task_id: str) -> None:
    stimulus = probes.next_stimulus(
        seed=probe_tasks.seed_of(task_id), task_id=task_id, trial_index=1
    )
    assert probes.score(task_id=task_id, stimulus=stimulus, response={"answer": stimulus["answer"]})
    assert not probes.score(task_id=task_id, stimulus=stimulus, response={"answer": "nonsense"})


def test_factors_are_ordered_ranges_and_calibration_is_absent() -> None:
    trials = [
        probes.TrialRecord(
            trial_index=index,
            correct=index % 2 == 0,
            scored=True,
            latency_ms=9000 + index * 500,
            stimulus_kind="estimation" if index % 2 else "ordering",
        )
        for index in range(8)
    ]
    estimates = probes.estimate_factors(trials)
    assert estimates
    for estimate in estimates:
        assert 0.0 <= estimate.low <= estimate.high <= 1.0
    assert {estimate.factor for estimate in estimates} <= set(probes.FACTORS)
    assert "calibration" not in {estimate.factor for estimate in estimates}


# --- detectors and hypotheses (pure) --------------------------------------


def test_all_fourteen_detectors_are_named_and_documented() -> None:
    assert len(detectors.DETECTORS) == 14
    catalog = detectors.catalog()
    assert len(catalog) == 14
    assert all(entry["needs"] for entry in catalog)
    assert set(detectors.DIMENSIONS) == {
        "accuracy",
        "speed",
        "consistency",
        "independence",
        "retention",
        "transfer",
        "calibration",
        "persistence",
    }


def test_a_detector_below_the_floor_says_nothing() -> None:
    evidence = detectors.Evidence(
        attempts=[
            detectors.Attempt(skill="skill.fractions", item_id=f"i-{n}", correct=n % 2 == 0)
            for n in range(4)
        ]
    )
    assert detectors.run_all(evidence) == []
    assert detectors.dimension_ranges(evidence) == {}


def test_a_prerequisite_gap_needs_a_declared_prerequisite() -> None:
    attempts = [
        detectors.Attempt(skill="skill.fractions", item_id=f"i-{n}", correct=False)
        for n in range(10)
    ]
    without = detectors.Evidence(attempts=attempts, mastery={"skill.fractions": 0.1})
    assert not any(o.detector == "prerequisite_gap" for o in detectors.run_all(without))
    with_prereq = detectors.Evidence(
        attempts=attempts,
        mastery={"skill.fractions": 0.1, "skill.whole_numbers": 0.2},
        prerequisites={"skill.fractions": ["skill.whole_numbers"]},
    )
    found = detectors.run_all(with_prereq)
    assert any(observation.detector == "prerequisite_gap" for observation in found)


def test_banned_language_is_refused_at_construction() -> None:
    with pytest.raises(hypotheses.BannedLanguage):
        hypotheses.ensure_language("the learner is lazy")
    draft = hypotheses.draft_from_observation(
        {
            "detector": "hint_dependency",
            "dimension": "independence",
            "metric": "accuracy",
            "value": 0.4,
            "baseline": 0.7,
            "n": 10,
            "n_baseline": 12,
            "strength": 0.5,
            "facts": {},
            "evidence": "signal",
        }
    )
    assert draft is not None
    assert not hypotheses.check_language(draft.statement, draft.falsification)
    assert 0.3 <= draft.confidence <= 0.85


def test_the_lifecycle_moves_with_replications() -> None:
    assert hypotheses.posterior(0, 0) == pytest.approx(0.3)
    assert hypotheses.next_status(supports=0, refutes=0) == "testing"
    assert hypotheses.next_status(supports=9, refutes=0) == "supported"
    assert hypotheses.next_status(supports=0, refutes=4) == "refuted"
    assert hypotheses.next_status(supports=2, refutes=2) == "inconclusive"
    assert hypotheses.next_status(supports=4, refutes=0, current="retired") == "retired"


# --- stuck detection (pure) -----------------------------------------------


def _trial(correct: bool, latency: int) -> stuck_rules.Trial:
    return stuck_rules.Trial(correct=correct, latency_ms=latency, skill="skill.fractions")


def _baseline() -> list[stuck_rules.Trial]:
    """Mostly right, at a normal pace, with the natural spread a z-score needs."""
    return [_trial(n < 11, 3900 + 20 * n) for n in range(12)]


def test_stuck_needs_both_axes_and_enough_evidence() -> None:
    baseline = _baseline()
    recent = [_trial(False, 600) for _ in range(6)]
    verdict = stuck_rules.analyse(recent=recent, baseline=baseline, session_minutes=5)
    assert verdict.stuck is True
    assert verdict.cause == "rapid_answering"

    short = stuck_rules.analyse(recent=recent[:2], baseline=baseline, session_minutes=5)
    assert short.stuck is False
    assert short.evidence["reason"] == "insufficient_evidence"


def test_fatigue_is_checked_before_the_method_is_blamed() -> None:
    baseline = _baseline()
    recent = [_trial(False, 600) for _ in range(6)]
    verdict = stuck_rules.analyse(
        recent=recent,
        baseline=baseline,
        session_minutes=70,
        prerequisites={"skill.whole_numbers": 0.1},
        tried_strategies=["worked_example"],
        available_strategies=["worked_example", "retrieval_practice"],
    )
    assert verdict.cause == "fatigue"


def test_the_cause_order_is_prerequisite_then_rapid_then_method() -> None:
    assert stuck_rules.CAUSE_ORDER == ("prerequisite", "rapid_answering", "untried_method")
    baseline = _baseline()
    recent = [_trial(False, 600) for _ in range(6)]
    verdict = stuck_rules.analyse(
        recent=recent,
        baseline=baseline,
        session_minutes=5,
        prerequisites={"skill.whole_numbers": 0.2},
        tried_strategies=["worked_example"],
        available_strategies=["worked_example", "retrieval_practice"],
    )
    assert verdict.cause == "prerequisite"


# --- over HTTP ------------------------------------------------------------


@pytest.fixture
def tenant(database) -> uuid.UUID:
    return provision_tenant(database, slug=f"l2-{uuid.uuid4().hex[:8]}", name="L2 Test")


@pytest.fixture
def admin_key(database, tenant: uuid.UUID):
    return bootstrap_key(database, tenant, scopes=("observe", "decide", "read_model", "admin"))


@pytest.fixture(autouse=True)
def _consented(client: TestClient, admin_key) -> None:
    """Probes and preferences are observation; the learner has to have agreed."""
    client.post(
        f"/v1/learners/{LEARNER}/consent",
        json={"scope": "observe", "state": "granted", "notice_version": "v1"},
        headers=_headers(admin_key),
    )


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


def _headers(key) -> dict[str, str]:
    return {"Authorization": f"Bearer {key.full_key}"}


def test_a_probe_runs_from_practice_to_completion(
    client: TestClient, admin_key, app_engine: Engine, tenant: uuid.UUID
) -> None:
    started = client.post(
        "/v1/probes/start",
        json={"learner_id": LEARNER, "task_id": "probes.estimation", "nonce": "n-1"},
        headers=_headers(admin_key),
    )
    assert started.status_code == 201, started.text
    body = started.json()
    assert body["practice"] is True
    session_id = body["session_id"]
    stimulus = body["stimulus"]

    # The practice round is unscored but still advances the sequence.
    trial = client.post(
        f"/v1/probes/{session_id}/trial",
        json={"response": {"answer": stimulus["answer"]}, "latency_ms": 4000},
        headers=_headers(admin_key),
    )
    assert trial.status_code == 200, trial.text
    assert trial.json()["scored"] is False
    assert trial.json()["completed"] is False

    completed = False
    for _ in range(20):
        current = trial.json()
        if current.get("completed"):
            completed = True
            break
        stimulus = current["stimulus"]
        trial = client.post(
            f"/v1/probes/{session_id}/trial",
            json={"response": {"answer": stimulus["answer"]}, "latency_ms": 5000},
            headers=_headers(admin_key),
        )
        assert trial.status_code == 200, trial.text
    assert completed, "a session must finish in its declared length"

    factors = client.get(f"/v1/learners/{LEARNER}/factors", headers=_headers(admin_key))
    assert factors.status_code == 200
    for factor in factors.json()["factors"]:
        assert factor["range"]["low"] <= factor["range"]["high"]
        assert "value" not in factor


def test_the_same_nonce_resumes_the_same_probe(client: TestClient, admin_key) -> None:
    first = client.post(
        "/v1/probes/start",
        json={"learner_id": LEARNER, "task_id": "probes.pattern_sequence", "nonce": "same"},
        headers=_headers(admin_key),
    )
    second = client.post(
        "/v1/probes/start",
        json={"learner_id": LEARNER, "task_id": "probes.pattern_sequence", "nonce": "same"},
        headers=_headers(admin_key),
    )
    assert first.json()["seed"] == second.json()["seed"]
    assert first.json()["stimulus"] == second.json()["stimulus"]


def test_probes_require_observe_consent(client: TestClient, database, tenant: uuid.UUID) -> None:
    key = bootstrap_key(database, tenant, scopes=("observe", "read_model", "admin"))
    resp = client.post(
        "/v1/probes/start",
        json={"learner_id": "learn-l2-noconsent", "task_id": "probes.estimation"},
        headers=_headers(key),
    )
    assert resp.status_code == 403
    assert resp.json()["error"]["details"]["consent"] == "observe"


def test_a_prerequisite_cycle_is_refused_with_its_path(client: TestClient, admin_key) -> None:
    first = client.put(
        "/v1/skills/skill.fractions/prerequisites",
        json={"prerequisites": ["skill.whole_numbers"]},
        headers=_headers(admin_key),
    )
    assert first.status_code == 200, first.text
    cycle = client.put(
        "/v1/skills/skill.whole_numbers/prerequisites",
        json={"prerequisites": ["skill.fractions"]},
        headers=_headers(admin_key),
    )
    assert cycle.status_code == 422
    assert "circular" in cycle.json()["error"]["message"]


def test_preferences_report_what_they_cannot_set(client: TestClient, admin_key) -> None:
    resp = client.put(
        f"/v1/learners/{LEARNER}/preferences",
        json={
            "preferences": {
                "reading_mode": "audio",
                "mastery": "0.9",
                "favourite_colour": "green",
                "text_size": "enormous",
            }
        },
        headers=_headers(admin_key),
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["preferences"] == {"reading_mode": "audio"}
    ignored = {entry["key"]: entry["reason"] for entry in body["ignored"]}
    assert set(ignored) == {"mastery", "favourite_colour", "text_size"}
    assert "cannot set model state" in ignored["mastery"]


def test_dimensions_are_ranges_with_absent_calibration(client: TestClient, admin_key) -> None:
    resp = client.get(f"/v1/learners/{LEARNER}/dimensions", headers=_headers(admin_key))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["dimensions"] == []
    assert "null" in body["note"]


def test_the_database_refuses_a_reversed_factor_range(
    app_engine: Engine, tenant: uuid.UUID
) -> None:
    with tenant_transaction(app_engine, tenant) as conn:
        with pytest.raises(IntegrityError):
            conn.execute(
                text(
                    "INSERT INTO learner_factors (tenant_id, learner_id, factor, low, high)"
                    " VALUES (:tenant, :learner, 'prior_knowledge', 0.8, 0.2)"
                ),
                {"tenant": tenant, "learner": LEARNER},
            )


def test_the_database_refuses_trait_language(app_engine: Engine, tenant: uuid.UUID) -> None:
    with tenant_transaction(app_engine, tenant) as conn:
        with pytest.raises(IntegrityError):
            conn.execute(
                text(
                    """
                    INSERT INTO learner_hypotheses
                        (tenant_id, learner_id, detector, statement, mechanism,
                         falsification, strategy)
                    VALUES (:tenant, :learner, 'hint_dependency',
                            'This learner is lazy about practice.',
                            'mechanism', 'falsifier', 'fading_hints')
                    """
                ),
                {"tenant": tenant, "learner": LEARNER},
            )


def test_spacing_state_round_trips(
    client: TestClient, admin_key, app_engine: Engine, tenant: uuid.UUID
) -> None:
    with tenant_transaction(app_engine, tenant) as conn:
        first = l2.record_review(
            conn,
            tenant_id=tenant,
            learner_id=LEARNER,
            skill="skill.fractions",
            recalled=True,
            lag_hours=24.0,
            difficulty=0.5,
            recent_success=0.7,
            now=datetime.now(UTC),
        )
    assert first["reps"] == 1
    assert pglr.MIN_HALF_LIFE_H <= first["half_life_hours"] <= pglr.MAX_HALF_LIFE_H

    with tenant_transaction(app_engine, tenant) as conn:
        state = l2.spacing_state(
            conn, tenant_id=tenant, learner_id=LEARNER, skill="skill.fractions"
        )
        due = datetime.fromisoformat(state["due_at"])
    assert due > datetime.now(UTC) + timedelta(minutes=1)
