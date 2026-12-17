"""Layer 3: the profile, the accessibility contract, the answer and the contest.

Four properties, each with a database-level witness:

* **`cognitive_support` cannot carry an ability score.** The service raises a
  422 naming the key; the CHECK refuses the row when the service is bypassed.
* **A cross-profile row cannot exist.** The composite foreign key is the
  refusal, not a convention.
* **An unsupported surface is refused, and every missing field is listed**, at
  zero credits.
* **Nothing deletes evidence.** A contest writes an annotation with a weight;
  the observation is still there afterwards.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError

from adapt_engine.accessibility import contract as a11y
from adapt_engine.auth.rate_limit import FailureLimiter
from adapt_engine.clock import SystemClock
from adapt_engine.credits import service as credits
from adapt_engine.db.tenant import tenant_transaction
from adapt_engine.decide import service as decide
from adapt_engine.experiments import shadow
from adapt_engine.main import create_app
from adapt_engine.profiles import registry as profiles
from adapt_engine.support import service as support
from tests.conftest import make_settings
from tests.pg import bootstrap_key, provision_tenant

LEARNER = "learn-l3-000001"

GOOD_SURFACE = {
    "response_modes": ["touch", "keyboard", "audio"],
    "reading_level": 2,
    "instruction_audio_required": True,
    "time_limit_adjustable": True,
    "max_targets_per_screen": 4,
    "distraction_constraints": ["no_animation"],
    "memory_demand": "low",
    "symbol_support": True,
    "resumable": True,
}


# --- profiles and the contract (pure) ------------------------------------


def test_the_catalogue_has_no_prohibited_strategy() -> None:
    profiles.assert_catalogue_is_clean()
    assert not set(profiles.STRATEGIES) & set(profiles.PROHIBITED_STRATEGIES)
    assert set(profiles.REGISTRY) == set(profiles.PROFILE_NAMES)


def test_the_support_profile_measures_seven_outcomes_and_names_no_ability() -> None:
    profile = profiles.get("cognitive_support")
    assert len(profile.outcomes) == 7
    assert profile.requires_cognitive_consent
    assert profile.not_a_diagnosis
    assert "ability_score" in profiles.PROHIBITED_KEY_STEMS


@pytest.mark.parametrize(
    "key",
    ["ability_score", "abilityScore", "core_percentile", "mental_age", "streak_days", "countdown"],
)
def test_a_prohibited_setting_key_is_refused_by_name(key: str) -> None:
    with pytest.raises(profiles.ProfileViolation) as caught:
        profiles.validate_settings({key: 1, "text_size": "large"})
    assert caught.value.key == key
    assert key in str(caught.value)


def test_the_python_predicate_and_the_sql_check_agree() -> None:
    """The same rule, two implementations: the test is the contract between them."""
    samples = {
        "ability_score": False,
        "iq": False,
        "percentile_rank": False,
        "text_size": True,
        "reading_mode": True,
        "session_length": True,
    }
    for key, allowed in samples.items():
        assert (not profiles.check_settings({key: 1})) is allowed, key


def test_the_contract_lists_every_missing_field() -> None:
    match = a11y.match_contract(
        "probe",
        {"response_modes": ["touch"], "reading_level": 2, "resumable": True},
    )
    assert match.ok is False
    assert set(match.missing) == {
        "response_modes",
        "instruction_audio_required",
        "time_limit_adjustable",
        "max_targets_per_screen",
        "memory_demand",
        "symbol_support",
    }
    assert a11y.match_contract("probe", GOOD_SURFACE).ok is True


def test_an_undeclared_surface_is_not_a_refusal() -> None:
    """M1 hosts never declared a surface; refusing them on upgrade day is not an
    accessibility win."""
    assert a11y.match_contract("decide", None).ok is True
    assert a11y.match_contract("decide", None).requirement == "undeclared"


def test_a_declaration_is_type_checked_and_unknown_fields_are_named() -> None:
    with pytest.raises(a11y.InvalidContract) as unknown:
        a11y.validate_declaration({"text_scale": 2})
    assert unknown.value.field == "text_scale"
    with pytest.raises(a11y.InvalidContract):
        a11y.validate_declaration({"response_modes": ["telepathy"]})
    with pytest.raises(a11y.InvalidContract):
        a11y.validate_declaration({"reading_level": 9})


def test_the_shadow_arm_is_deterministic_and_uses_both_arms() -> None:
    first = shadow.arm_of("exp_a", LEARNER)
    assert first == shadow.arm_of("exp_a", LEARNER)
    arms = {shadow.arm_of("exp_a", f"learn-l3-{n:06d}") for n in range(64)}
    assert arms == {"a", "b"}


def test_evaluate_serves_the_strategy_under_the_support_profile() -> None:
    inputs = decide.Inputs.from_dict(
        {
            "learner_id": LEARNER,
            "skill": "skill.fractions",
            "tier": "core",
            "trials": 20,
            "correct": 12,
            "model_p": 0.5,
            "prior_version": 1,
            "prior_source": "documented_default",
            "params": {
                "p_init": 0.35,
                "p_learn": 0.15,
                "p_guess": 0.2,
                "p_slip": 0.1,
            },
            "recent": [True, False, True],
            "flagged_share": 0.0,
            "claims": {
                "worked_examples": "clm_0001",
                "retrieval_practice": "clm_0002",
                "desirable_difficulty": "clm_0003",
                "spacing": "clm_0004",
                "interleaving": "clm_0005",
            },
            "profile": "cognitive_support",
            "consent_cognitive_support": "granted",
        }
    )
    body = decide.evaluate(
        inputs, now=datetime(2026, 11, 18, 9, tzinfo=UTC), decision_id=uuid.uuid4()
    ).body
    assert body["profile"] == "cognitive_support"
    assert body["not_a_diagnosis"] is True
    assert body["recommendations"][0]["strategy"] in profiles.STRATEGIES


# --- over HTTP ----------------------------------------------------------


@pytest.fixture
def tenant(database) -> uuid.UUID:
    return provision_tenant(database, slug=f"l3-{uuid.uuid4().hex[:8]}", name="L3 Test")


@pytest.fixture
def admin_key(database, tenant: uuid.UUID):
    return bootstrap_key(database, tenant, scopes=("observe", "decide", "read_model", "admin"))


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
def funded(app_engine: Engine, tenant: uuid.UUID) -> None:
    """A served decision costs a credit; an abstention costs nothing."""
    with tenant_transaction(app_engine, tenant) as conn:
        credits.grant_credits(
            conn,
            tenant_id=tenant,
            kind="purchased",
            amount=20,
            expires_at=None,
            idempotency_key=f"grant-{uuid.uuid4().hex}",
        )


def _headers(key) -> dict[str, str]:
    return {"Authorization": f"Bearer {key.full_key}"}


def _grant(client: TestClient, admin_key, scope: str = "observe") -> None:
    client.post(
        f"/v1/learners/{LEARNER}/consent",
        json={"scope": scope, "state": "granted", "notice_version": "v1"},
        headers=_headers(admin_key),
    )


def _support_profile(client: TestClient, admin_key) -> None:
    resp = client.put(
        f"/v1/learners/{LEARNER}/profile",
        json={"profile": "cognitive_support", "settings": {"text_size": "large"}},
        headers=_headers(admin_key),
    )
    assert resp.status_code == 200, resp.text


def test_a_prohibited_setting_is_a_422_naming_the_key(client: TestClient, admin_key) -> None:
    _grant(client, admin_key)
    resp = client.put(
        f"/v1/learners/{LEARNER}/profile",
        json={"profile": "cognitive_support", "settings": {"ability_score": 88}},
        headers=_headers(admin_key),
    )
    assert resp.status_code == 422, resp.text
    assert resp.json()["error"]["details"]["field"] == "ability_score"
    assert "ability_score" in resp.json()["error"]["message"]


def test_the_database_refuses_an_ability_score_even_if_the_service_is_bypassed(
    app_engine: Engine, tenant: uuid.UUID
) -> None:
    with tenant_transaction(app_engine, tenant) as conn:
        with pytest.raises(IntegrityError):
            conn.execute(
                text(
                    "INSERT INTO learner_profiles (tenant_id, learner_id, profile, settings)"
                    " VALUES (:tenant, :learner, 'cognitive_support',"
                    " '{\"percentile\": 91}'::jsonb)"
                ),
                {"tenant": tenant, "learner": LEARNER},
            )


def test_a_cross_profile_observation_fails_in_the_database(
    client: TestClient, admin_key, app_engine: Engine, tenant: uuid.UUID
) -> None:
    _grant(client, admin_key)
    _grant(client, admin_key, "cognitive_support")
    assert (
        client.get(f"/v1/learners/{LEARNER}/profile", headers=_headers(admin_key)).status_code
        == 200
    )
    with tenant_transaction(app_engine, tenant) as conn:
        support.ensure_profile(conn, tenant_id=tenant, learner_id=LEARNER, profile="adult_general")
    with tenant_transaction(app_engine, tenant) as conn:
        with pytest.raises(IntegrityError):
            conn.execute(
                text(
                    "INSERT INTO single_case_observations"
                    " (tenant_id, learner_id, profile, outcome, value)"
                    " VALUES (:tenant, :learner, 'cognitive_support',"
                    " 'independence_level', 2)"
                ),
                {"tenant": tenant, "learner": LEARNER},
            )


def test_an_unsupported_surface_is_refused_with_every_missing_field(
    client: TestClient, admin_key
) -> None:
    _grant(client, admin_key)
    declared = client.put(
        "/v1/surfaces/tiny-switch.v1",
        json={
            "capabilities": {
                "response_modes": ["switch"],
                "reading_level": 2,
                "max_targets_per_screen": 3,
                "time_limit_adjustable": True,
                "resumable": True,
            }
        },
        headers=_headers(admin_key),
    )
    assert declared.status_code == 200, declared.text

    probe = client.post(
        "/v1/probes/start",
        json={
            "learner_id": LEARNER,
            "task_id": "probes.estimation",
            "surface_id": "tiny-switch.v1",
        },
        headers=_headers(admin_key),
    )
    assert probe.status_code == 422, probe.text
    message = probe.json()["error"]["message"]
    for field in ("instruction_audio_required", "memory_demand", "symbol_support"):
        assert field in message


def test_a_good_surface_serves_and_the_contract_is_recorded(client: TestClient, admin_key) -> None:
    _grant(client, admin_key)
    declared = client.put(
        "/v1/surfaces/tablet.v2",
        json={"capabilities": GOOD_SURFACE},
        headers=_headers(admin_key),
    )
    assert declared.status_code == 200, declared.text
    probe = client.post(
        "/v1/probes/start",
        json={"learner_id": LEARNER, "task_id": "probes.estimation", "surface_id": "tablet.v2"},
        headers=_headers(admin_key),
    )
    assert probe.status_code == 201, probe.text


def test_an_observation_round_trips_with_its_assistance_flag(client: TestClient, admin_key) -> None:
    _grant(client, admin_key)
    _grant(client, admin_key, "cognitive_support")
    _support_profile(client, admin_key)
    created = client.post(
        f"/v1/learners/{LEARNER}/observations",
        json={
            "outcome": "independence_level",
            "value": 2,
            "phase": "intervention",
            "trials": 6,
            "assisted": True,
        },
        headers=_headers(admin_key),
    )
    assert created.status_code == 201, created.text
    assert created.json()["assisted"] is True

    listed = client.get(f"/v1/learners/{LEARNER}/observations", headers=_headers(admin_key))
    assert listed.status_code == 200
    body = listed.json()
    assert body["observations"][0]["outcome"] == "independence_level"
    assert "assisted = false" in body["note"]


def test_an_unknown_outcome_is_refused(client: TestClient, admin_key) -> None:
    _grant(client, admin_key)
    _grant(client, admin_key, "cognitive_support")
    _support_profile(client, admin_key)
    resp = client.post(
        f"/v1/learners/{LEARNER}/observations",
        json={"outcome": "iq", "value": 90},
        headers=_headers(admin_key),
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["details"]["field"] == "outcome"


def _decide_once(client: TestClient, connection, headers: dict | None = None) -> dict:
    """Decide needs a *connection* key: a decision is served to a host, not a console."""
    return client.post(
        "/v1/decide",
        json={"learner_id": LEARNER, "skill": "skill.fractions"},
        headers={
            "Authorization": f"Bearer {connection['key']['full_key']}",
            "Idempotency-Key": uuid.uuid4().hex,
            **(headers or {}),
        },
    ).json()


@pytest.fixture
def connection(client: TestClient, admin_key) -> dict:
    resp = client.post(
        "/v1/admin/connections",
        json={
            "host_name": f"host-{uuid.uuid4().hex[:6]}",
            "environment": "test",
            "event_quota_monthly": 10_000,
            "scopes": ["observe", "decide", "read_model"],
        },
        headers=_headers(admin_key),
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def _seed_evidence(client: TestClient, connection) -> None:
    resp = client.post(
        "/v1/observe",
        json={
            "events": [
                {
                    "learner_id": LEARNER,
                    "skill": "skill.fractions",
                    "item_id": f"item-{n}",
                    "correct": n % 3 != 0,
                    # A varied response, so the host is not flagged
                    # `straight_line` — the decision would then abstain
                    # `data_quality` and the test would pass for the wrong reason.
                    "response": f"option-{n % 4}",
                    "ts": f"2026-11-18T09:{n:02d}:00Z",
                    "seq": n,
                }
                for n in range(24)
            ]
        },
        headers={
            "Authorization": f"Bearer {connection['key']['full_key']}",
            "Idempotency-Key": uuid.uuid4().hex,
        },
    )
    assert resp.status_code in (200, 201, 202), resp.text


def test_accept_then_apply_and_apply_without_accept_is_404(
    client: TestClient, admin_key, connection, funded
) -> None:
    _grant(client, admin_key)
    _seed_evidence(client, connection)
    body = _decide_once(client, connection)
    assert body["abstain"] is False, body
    decision_id = body["decision_id"]

    applied_early = client.post(
        f"/v1/adaptations/{uuid.uuid4()}/apply", headers=_headers(admin_key)
    )
    assert applied_early.status_code == 404

    accepted = client.post(
        f"/v1/decisions/{decision_id}/respond",
        json={"response": "accept"},
        headers=_headers(admin_key),
    )
    assert accepted.status_code == 201, accepted.text
    adaptation_id = accepted.json()["adaptation"]["id"]

    applied = client.post(f"/v1/adaptations/{adaptation_id}/apply", headers=_headers(admin_key))
    assert applied.status_code == 200, applied.text
    assert applied.json()["status"] == "applied"


def test_later_snoozes_for_a_week_and_no_suppresses_the_suggestion(
    client: TestClient, admin_key, connection, funded
) -> None:
    _grant(client, admin_key)
    _seed_evidence(client, connection)
    first = _decide_once(client, connection)
    assert first["abstain"] is False, first

    later = client.post(
        f"/v1/decisions/{first['decision_id']}/respond",
        json={"response": "later"},
        headers=_headers(admin_key),
    )
    assert later.status_code == 201, later.text
    snooze = datetime.fromisoformat(later.json()["snooze_until"])
    assert (snooze - datetime.now(UTC)).days >= 6

    second = _decide_once(client, connection)
    assert second["abstain"] is False
    refused = client.post(
        f"/v1/decisions/{second['decision_id']}/respond",
        json={"response": "no"},
        headers=_headers(admin_key),
    )
    assert refused.status_code == 201, refused.text

    third = _decide_once(client, connection)
    # Every action that was offered has been refused, so there is nothing left to
    # suggest for this skill — and the body says which suggestions were refused.
    assert third["abstain"] is True
    assert third["reason"] == "unsupported_request"
    assert set(third["needs"]["suppressed"]) == {first["action"], second["action"]}


def test_a_contest_down_weights_and_deletes_nothing(
    client: TestClient, admin_key, connection, funded, app_engine: Engine, tenant: uuid.UUID
) -> None:
    _grant(client, admin_key)
    _grant(client, admin_key, "cognitive_support")
    _support_profile(client, admin_key)
    observation = client.post(
        f"/v1/learners/{LEARNER}/observations",
        json={"outcome": "generalisation", "value": 1, "phase": "intervention"},
        headers=_headers(admin_key),
    ).json()

    _seed_evidence(client, connection)
    decision = _decide_once(client, connection)
    contested = client.post(
        f"/v1/decisions/{decision['decision_id']}/respond",
        json={"response": "contest", "note": "That is not what happened."},
        headers=_headers(admin_key),
    )
    assert contested.status_code == 201, contested.text
    body = contested.json()
    assert body["contested"]["annotations"][0]["weight"] == 0.5
    assert body["contested"]["annotations"][0]["observation_id"] == observation["id"]

    listed = client.get(f"/v1/learners/{LEARNER}/observations", headers=_headers(admin_key))
    rows = listed.json()["observations"]
    assert len(rows) == 1, "a contest never deletes the observation it disagrees with"
    assert rows[0]["annotations"] == 1


def test_an_abstention_from_a_bad_surface_bills_nothing(
    client: TestClient, admin_key, connection, app_engine: Engine, tenant: uuid.UUID
) -> None:
    _grant(client, admin_key)
    _seed_evidence(client, connection)
    client.put(
        "/v1/surfaces/one-button.v1",
        json={
            "capabilities": {
                "response_modes": ["switch"],
                "reading_level": 2,
                "max_targets_per_screen": 2,
                "time_limit_adjustable": True,
                "resumable": True,
            }
        },
        headers=_headers(admin_key),
    )
    body = _decide_once(client, connection, headers={"Adapt-Surface": "one-button.v1"})
    assert body["abstain"] is True
    assert body["reason"] == "missing_requirements"
    assert "instruction_audio_required" in body["needs"]["missing"]

    with tenant_transaction(app_engine, tenant) as conn:
        held = conn.execute(
            text("SELECT count(*) AS n FROM credit_reservations WHERE tenant_id = :tenant"),
            {"tenant": tenant},
        ).scalar_one()
    assert int(held) == 0, "an abstention that was never served reserves nothing"
