# Implementation blueprint — from M1 to the three-layer engine

Status: **living document**. It is the ordered plan handed to the coding agent,
kept in-tree so the plan and the code move together. Each phase has a
"done when" line that is an assertion, not a sentiment. A checked box means the
assertion has been executed against this tree; an unchecked box means it has
not.

Branch of record: `arena/3dc9f395-adapt`, based on `main` @ `5a21098`.

---

## 0. Architectural rules (non-negotiable)

1. **`engine/` (v2) is the single source of truth.** New features live in
   `engine/src/adapt_engine/`. Pure Python logic is *ported* from
   `backend/src/adapt/` (v1); infrastructure is never duplicated across two
   servers.
2. **Every tenant-scoped table** is created by an Alembic migration starting at
   `0018_...`, with `ENABLE` + `FORCE ROW LEVEL SECURITY`, and both `USING` and
   `WITH CHECK` policies on
   `tenant_id = nullif(current_setting('adapt.tenant_id', true), '')::uuid`.
   Migrations run as `adapt_owner`, never the runtime `adapt_app` role.
3. **`evaluate()` stays pure.** `decide/service.py` keeps the split
   *(DB snapshot → frozen `Inputs`)* / *(pure `evaluate()` with no DB, I/O,
   clock or RNG)*. Every new decision branch gets a frozen golden JSON under
   `engine/tests/golden/decisions/`.
4. **The three-axis gate is never inflated.** `capability` (`1 → 2 → 3`) moves
   only when code *and* tests ship. `validation` moves only when the empirical
   gates G1–G6 actually pass. `levels.py` is the published claim.
5. **Backward compatibility.** The M1 `POST /v1/observe` payload (5 required +
   10 optional fields) keeps working unchanged. After any route/schema change:
   update the OpenAPI contract, run `python sdk/generate.py` with `--check`, and
   run `engine/scripts/ci.sh`.
6. **Migrations are schema-only.** Seed data belongs in idempotent service
   code (`ensure_seeded`), never in a migration.

## 1. Phase map

```text
Phase 0: M1 hardening (KNOWN_GAPS blockers)
   │
   ▼
Phase 1: Consent store, DB-level RLS consent gate & erasure   [Claims 1, 2, 14, 17]
   │
   ▼
Phase 2: Layer 1 — universal events & pluggable input adapters [Claims 2, 4, 9]
   │
   ├──────────────────────────────────────────────┐
   ▼                                              ▼
Phase 3: Layer 2a — cross-domain model,        Phase 4: Layer 3 — cognitive_support,
  probes, 14 detectors, hypotheses, PGLR          a11y contracts, approval/contest,
  [Claims 3, 4, 6, 9, 10]                         shadow A/B & UI controls [1, 5, 7, 17]
   │                                              │
   └──────────────────────┬───────────────────────┘
                          ▼
Phase 5: Layer 2b — shadow ML, promotion gate (G1–G8) & drift rollback [Claim 16]
                          │
                          ▼
Phase 6: SDKs, console, full verification & pilot validation
```

Phases 3 and 4 may run in parallel once Phase 2 is merged.

---

## Phase 0 — M1 hardening & known-gap closures

**Goal:** remove the foundational gaps in `engine/KNOWN_GAPS.md` before stacking
new layers on them.

| # | Work item | File(s) | Status |
|---|---|---|---|
| 0.1 | DB-level event dedupe: non-partitioned identity table + `BEFORE INSERT` trigger + backfill, because a unique index on a `PARTITION BY RANGE (ts)` table cannot exclude the partition key | `migrations/versions/0018_m1_hardening.py` | ☑ |
| 0.2 | Covering read-back index `(tenant_id, learner_id, skill, ts DESC, created_at DESC, seq DESC, id DESC)` | `0018_m1_hardening.py` | ☑ |
| 0.3 | Optional `tab_hidden: bool` on the event allowlist, emitted as the `tab_hidden` validity flag | `observe/schema.py`, `observe/flags.py` | ☑ |
| 0.4 | Real `learning_events` read-back in `Inputs` (last 3 outcomes; uninformative-flag share over last 20) | `decide/service.py` | ☑ already present — verified, `KNOWN_GAPS §2e` closed |
| 0.5 | Redis-backed failed-auth limiter (sliding window), with an explicit documented in-process fallback | `auth/rate_limit.py`, `main.py`, `config.py` | ☑ |
| 0.6 | Runnable webhook worker draining the outbox (CLI subcommand + compose service) with HMAC headers, replay window, backoff and SSRF guard | `cli.py`, `webhooks/worker.py`, `webhooks/transport.py`, `0018`, `docker-compose.yml` | ☑ (fake receiver only) |
| 0.7 | Scheduled partition maintenance (worker loop + compose service, `--check` alert) | `cli.py`, `scripts/ensure_event_partitions.py`, `docker-compose.yml` | ☑ |
| 0.8 | Explicit Pydantic request-body schemas on `/v1` routes so OpenAPI documents them | `api/observe.py`, `api/decide.py`, `observe/schema.py`, `decide/schema.py`, `main.py` | ☑ (`/v1/learners` already had one) |
| 0.9 | Three stale docstrings corrected (`straight_line` uses `response_digest`; 8/8 mastery is `0.6488`; recall/lapse half-life factors) | `observe/flags.py`, `mastery/bkt.py`, `backend/.../spacing.py` | ☑ |

**Done when:** `make ci` is green; a direct concurrent double-insert of the same
`(learner, session, seq)` is refused by the database; `tab_hidden: true` on an
event above the 0.30 share triggers `data_quality` abstention; the webhook
worker delivers out-of-process against a local receiver; partition maintenance
runs on a schedule and fails loudly on a non-empty default partition.

### Phase 0 progress log

**Done in this pass (all five `make ci` steps green on the sandbox interpreter,
805 tests).**

* `0018_m1_hardening.py` — `learning_event_keys` + `BEFORE INSERT` trigger (DB
  duplicate refusal, including events that predate the table, with no data
  statement in the migration); `learning_events_readback_idx`; `webhook_due`
  catalogue + `SECURITY DEFINER` sync trigger (cross-tenant scheduling without a
  bypass-RLS role); grants unchanged for the app role except the identity
  table's `INSERT`.
* `observe/schema.py` + `observe/flags.py` — optional `tab_hidden`, emitted as
  the `tab_hidden` flag; absent means "not reported". Two tests: flag storage,
  and an end-to-end `data_quality` abstention at 7/20 declared losses.
* `auth/rate_limit.py` + `main.py` — `RedisFailureWindow` (sorted-set sliding
  window, hashed key, 30 s breaker) and `FailureLimiter` using it with the local
  window as a documented fallback; `build_failure_limiter` wires it outside the
  test environment. Tested against a faithful fake, including two limiters
  sharing one budget.
* `webhooks/worker.py`, `webhooks/transport.py`, `cli.py`, `docker-compose.yml`
  — `adapt worker webhooks`, `adapt worker partitions`, a private-address SSRF
  check (with `ADAPT_WEBHOOK_ALLOW_PRIVATE` as the explicit escape hatch), and
  two compose services replacing the placeholder worker.
* `observe/schema.py`, `decide/schema.py`, `main.py` — request-body schemas in
  the OpenAPI document; `tests/test_openapi_bodies.py` pins the documented event
  fields to `ALLOWED_FIELDS`.
* Three stale docstrings corrected (flags table, BKT 8/8 = 0.6488, v1 spacing
  recall/lapse factors).
* `KNOWN_GAPS.md` §2b/§2c/§2d/§2e/§31 closed; §3/§6 moved from "not implemented"
  to "implemented, no live Redis"; §1a has a worker but still no real receiver.

**Still open in Phase 0:** the compose stack and the Docker image (no Docker in
this sandbox), a real Redis, and a real webhook receiver. Those are verification
gaps, not code gaps, and they are recorded as such in `KNOWN_GAPS.md` rather
than checked off.

### Phase 0 implementation notes (reality check against this tree)

* `decide/service.py` already reads `learning_events` back for the last three
  outcomes (`_recent_answers`) and the uninformative-flag share over twenty
  (`_flagged_share`), with a total tie-break. The gap text was stale; the code
  is the evidence, and `KNOWN_GAPS §2e` is updated to say so.
* Event-level dedupe already took an advisory lock per `(learner, session)`
  (`observe/service.py:lock_batch_sessions`). Phase 0.1 adds the *database*
  invariant on top, so correctness no longer depends on every writer remembering
  the lock.
* `tab_hidden` was previously unreachable by design (no allowlist field). Phase
  0.3 makes it reachable as an optional input, which is a contract change; the
  flag is stored in `validity_flags`, never as imputed data.

---

## Phase 1 — Consent store, DB-level RLS gate & erasure

**Claims:** 1, 2, 14, 17 (`KNOWN_GAPS` §22, §24).

* **Migration `0019_consent_and_erasure.py`**
  * Append-only `learner_consents` (RLS): `id`, `tenant_id`, `learner_id`,
    `scope` (`observe`, `adapt`, `semantic_extract`, `cognitive_support`,
    `shadow_experiment`, `model_training`), `state` (`not_offered`, `declined`,
    `granted`, `expired`, `withdrawn`), `notice_version`,
    `notice_text_sha256`, `comprehension_check` (JSONB, non-gating),
    `nominee_supporter_id` (nullable, opaque), `supporter_scope` (nullable;
    may not grant/withdraw), `actor_kind` (`learner`, `system_expiry`),
    `created_at`, `expires_at`, `reconfirmed_at`.
  * Trigger-maintained `learner_consent_current` projection
    `(tenant_id, learner_id, scope) → state`, updated atomically by the append
    trigger so RLS `WITH CHECK` stays a point lookup, never a correlated scan.
  * **DB-level consent on `learning_events`**: `INSERT` policy additionally
    requires an active `granted` row for `(tenant_id, learner_id, 'observe')`
    (and `semantic_extract` when descriptors came from unstructured text).
  * `consent_invalidated_at` marker on `decisions`; `learning_plans` table so
    withdrawal can delete derived state while keeping the learner's plan.
  * `DELETE /v1/learners/{learner_id}` via a dedicated `SECURITY DEFINER`
    erasure function, preserving only non-identifying aggregates and
    billing/audit rows with no PII/events/decisions/mastery.
* **New module** `engine/src/adapt_engine/consent/{__init__,service,schema}.py`
  and route `api/consent.py`:
  * `GET /v1/learners/{learner_id}/consent`
  * `POST /v1/learners/{learner_id}/consent` (legal transitions only)
  * `POST /v1/learners/{learner_id}/consent/withdraw` — one tap, no reason, no
    confirmation token, `actor_kind == 'nominee_supporter'` refused; deletes
    events/derived state for the scope; leaves `learning_plans`; marks prior
    `decisions`.
  * `DELETE /v1/learners/{learner_id}` (full erasure across events, mastery,
    decisions, replays, probes, hypotheses, shadow predictions, learner row).
  * Expiry transition `granted → expired` on read and on schedule.
* **`decide/service.py`:** active consent enters frozen `Inputs`;
  `consent_withheld` becomes the **second ordered abstention guard** (after
  `unsupported_request`, before `insufficient_evidence`), billing 0 credits.

**Done when:** a direct SQL `INSERT` into `learning_events` as `adapt_app`
fails without `granted` consent; withdrawal deletes events/derived state and
keeps `learning_plans`; golden `09_abstain_consent_withheld.json` passes and
writes zero `credit_ledger` rows.

### Phase 1 progress log

**Done in this pass** (`make ci` green: 821 passed, ruff/format/mypy strict
clean, contract guard and migration round-trip green).

* `0019_consent_and_erasure.py` — `learner_consents` (append-only, six scopes,
  five states, `notice_version`, `notice_text_sha256`, `comprehension_check`,
  nominee fields), `learner_consent_current` (trigger-maintained projection),
  `learning_plans`, `consent_invalidated_at` on `decisions`, a **restrictive
  INSERT policy** on `learning_events` copied onto every existing partition,
  and two `SECURITY DEFINER` functions (`adapt_withdraw_observe`,
  `adapt_erase_learner`) with explicit tenant predicates. Schema-only.
* `scripts/ensure_event_partitions.py` copies the same policy onto partitions it
  creates, so the gate does not decay month by month.
* `consent/service.py` + `api/consent.py` — `GET|POST /v1/learners/{id}/consent`,
  `POST .../consent/withdraw`, `DELETE /v1/learners/{id}`; legal transitions
  only; expiry applied (and recorded as `system_expiry`) on read; erasure
  returns counts.
* `observe/service.py` — `missing_observe_consent` one query per batch, raising
  `ConsentRequired` **before** quota; the route answers `403 not_entitled` with
  `details.consent` / `details.learners`.
* `decide/service.py` — `Inputs.consent` (default `granted`, so pre-0019
  snapshots replay byte-identically), `consent_withheld` as the second ordered
  guard with `needs.consent` and no estimate; golden `09`.
* Test support: an autouse fixture grants synthetic consent at ingest, switched
  off by `@pytest.mark.consent_gate`; `tests/test_consent.py` (16 tests) runs
  with it off, including a raw SQL insert the policy refuses.
* Docs: `INTEGRATION.md` §6 (the 403 and its `details`), §6A (four routes and the
  "consent is a gate" note), `PRIVACY.md` §10.4, `KNOWN_GAPS.md` §22 closed +
  §33 new, `DECISIONS.md` §26, regenerated SDKs (four new methods).

**Residuals:** no consent UI (the host renders it), no scheduled expiry sweep
(on-read only), supporter flow owed, `cognitive_support` scope recorded but not
yet enforced (Phase 4), and the mandatory-consent upgrade has not been rehearsed
against an M1-shaped tenant (`KNOWN_GAPS` §33).

---

## Phase 2 — Layer 1: universal behavioural events & pluggable input adapters

**Claims:** 2, 4, 9.

* **Migration `0020_universal_events.py`** — nullable/defaulted columns on
  `learning_events` (zero break to M1 rows): `event_type`
  (`attempt`, `decision`, `revision`, `strategy_switch`, `hint_or_prompt`,
  `confidence_report`, `stop_or_break`; default `attempt`), `input_modality`
  (`touch`, `keyboard`, `mouse`, `audio`, `symbol`, `switch`,
  `partner_assisted`), `access_context` (bounded JSONB), `outcome_kind`,
  `outcome_value`, `descriptors` (allowlisted `TEXT[]`, max 8),
  `extraction_source` (`deterministic`, `transient_semantic`), `adapter_id`.
* **`observe/firewall.py`** — port the 48 forbidden surveillance keys and the
  punctuation/case normaliser from `backend/src/adapt/learning/telemetry.py`
  (`keyDownCount` → `key_down` → rejected naming the **key**, never the value);
  length/count bounds on `access_context` and `descriptors`.
* **`adapters/`** — `base.py` (`InputAdapter` protocol),
  `structured.py`, `sequence.py`, `assistive.py`, `probe.py`,
  `transient_semantic.py` (optional, consent-gated, upstream of the DB; drops
  raw text/audio in memory, stores `sha256` + length only, validates against a
  closed `ALLOWED_DESCRIPTORS` set).
* **`observe/flags.py` / `service.py`** — latency baselines and `rapid_guess`
  scoped strictly within-user and within-`input_modality`; modality switches
  attach `device_change` context, never a penalty; `POST /v1/observe/adapt`;
  non-scored `event_type`s stay out of `learner_mastery` `(n, k)`.

**Done when:** all five input types normalise; every forbidden key is rejected
in camelCase and snake_case without echoing the value; raw free text/audio never
reaches Postgres, audit logs or structured logs; `confidence_report` /
`stop_or_break` never increment `learner_mastery.n`.

### Phase 2 progress log

**Done in this pass** (`make ci` green: 852 passed, ruff/format/mypy strict
clean, contract guard, migration round-trip, SDKs current).

* `0020_universal_events.py` — eight nullable/defaulted columns on
  `learning_events` with closed-set CHECKs, a bounded `access_context`, ≤8
  descriptors, and a partial index for the per-modality baseline. Schema-only.
* `observe/firewall.py` — the 48 v1 forbidden keys, normaliser, bounded
  `access_context`, closed descriptors; violations name the key and never the
  value.
* `adapters/` — `base`, `structured`, `sequence`, `assistive`, `probe`,
  `transient_semantic`, one pure registry with `structured.v1` as the default.
* `observe/schema.py` + `service.py` — the new fields parsed and stored;
  `Event.scored` keeps five of the seven types out of `learner_mastery`;
  `semantic_extract` is checked as a separate purpose before quota.
* `observe/flags.py` — per-modality latency baselines (16-event lookback, ≥3
  samples, `min(300, max(100, median/2))`), modality switch as `device_change`.
* `POST /v1/observe/adapt` — same envelope, per-event or top-level `adapter_id`,
  same ingest underneath; `ObserveAdaptBatchIn` in OpenAPI; SDK regenerated.
* Tests: `test_firewall.py` (17), `test_universal_events.py` (14) including a
  database search and a stdout search for the raw sentence.
* Docs: `AGENT_M1` §2 addendum, `INTEGRATION` §6A/§6A.1, `DECISIONS` §27,
  `KNOWN_GAPS` §34 (keyword map, no audio), `make ci` count.

**Residuals:** the extractor is deterministic keyword matching, not a model;
audio has no adapter; the new columns/index have not been load-tested.

---

## Phase 3 — Layer 2a: cross-domain model, probes, detectors, hypotheses & spacing

**Claims:** 3, 4, 6, 9, 10 (unlocks `capability = 2` for L2 constructs).

* **Migration `0021_l2_behavioural_model.py`** (RLS): `skill_prerequisites`
  (DAG, cycles rejected on write), `learner_spacing`, `probe_sessions` /
  `probe_trials`, `learner_factors` (range `low`/`high`, no scalar score),
  `learner_dimensions` (8 cross-domain dimensions, `brier_score`, `ece`),
  `learner_hypotheses` (lifecycle + CI), `learner_preferences` (physically
  separate; never joined into mastery/factor math).
* **Port pure modules** from v1: `spacing/pglr.py` (`log2(h) = w·f(x)`, clamped
  `[0.25h, 9600h]`, `d_target = h·log2(1/0.85)`); `probes/` (62-bit SHA-256
  seeds, unscored practice round, all six deterministic tasks, 8 range-based
  factors); `patterns/detectors.py` (14 detectors + 8 dimension aggregators);
  `hypotheses/service.py` (lifecycle + banned-phrase filter at construction and
  as a DB/validator guard); `decide/stuck.py` (dual median z-scores, fixed-order
  cause checker: prerequisite → rapid answering → untried method, with fatigue
  checked before blaming method).
* **Routes:** `POST /v1/probes/start`, `POST /v1/probes/{id}/trial`,
  `GET /v1/learners/{id}/factors`, `GET /v1/learners/{id}/hypotheses`,
  `GET /v1/learners/{id}/dimensions`, `GET|PUT /v1/learners/{id}/preferences`
  (returns `ignored` with reasons), `PUT /v1/skills/{skill}/prerequisites`.

**Done when:** resuming a probe from another client with the same
`(seed, task_id, prior_trials)` produces the identical next stimulus; banned
phrases raise 422/`ValueError`; preferences never move factors/mastery/
`evaluate()`; `levels.py` reports `capability = 2, validation = 1`
(`limited_by = "validation"`).

---

## Phase 4 — Layer 3: `cognitive_support`, a11y contracts, approval/contest & shadow A/B

**Claims:** 1, 5, 7, 15, 17.

* **Migration `0022_profiles_a11y_contestation.py`** (RLS): `claims.profile`
  (`adult_general`, `cognitive_support`; cross-profile attach refused at DB);
  `single_case_observations`; declared surface capabilities; `decision_responses`
  (`accept`/`later`/`no`/`contest`) + `approved_adaptations` (FK requires an
  `accept`); `observation_annotations` (down-weight, never delete);
  `experiment_assignments` + `matched_checks`.
* **`profiles/`** — registry, `adult_general`, `cognitive_support`. The
  `cognitive_support` schema **omits** ability scores, norms, percentiles,
  streaks and countdown timers; tracks the 7 single-case outcomes; implements
  the 10 `ADR-001` instructional strategies; requires active
  `cognitive_support` consent or abstains `consent_withheld` at 0 credits.
* **`accessibility/contract.py`** — required contract schema,
  `match_contract(required, declared) -> (ok, missing_fields)`; wired into
  `evaluate()` before serving and into `POST /v1/probes/start`. Missing
  requirements refuse with `missing_requirements`, 0 credits.
* **`decide/approval.py`** — `POST /v1/decisions/{id}/respond`; `later`
  defaults to +7d; `no` suppresses the same suggestion+skill; `contest` creates
  annotations + re-queues hypotheses. Daily suggestion cap (default 3/learner)
  enforced in `evaluate()`. `POST /v1/adaptations/{id}/apply` refuses without an
  `accept`.
* **`experiments/shadow.py`** — deterministic HMAC assignment to A (shown) /
  B (shadow); matched checks; `GET /v1/metrics/experiments/{id}`.
* **`metrics/service.py`** — refusal/error counts, 3-axis breakdown, exclusion
  accounting, abstention-polling anomaly (> 5× median baseline).
* **Reference UI** (`frontend/`) — `"A"` control, one recommendation + ≤2
  alternatives, reason quoting stored numbers, CI/sample count, rival
  explanation, `Accept / Later / No / Contest`, and a persistent
  `Read aloud / More time / Stop or Break` bar with zero confirmation dialogs.

**Done when:** the `cognitive_support` schema rejects any
`ability_score`/percentile/streak key; an unsupported surface is refused listing
exact missing fields at 0 credits; a cross-profile claim insert fails in the
database; applying without `accept` fails; `Contest` down-weights without
deleting and triggers hypothesis re-evaluation.

---

## Phase 5 — Layer 2b: staged shadow ML, promotion gate & drift rollback

**Claim:** 16.

* Optional extra `ml = ["scikit-learn>=1.5", "onnxruntime>=1.19"]`; base stays
  lean. Offline training, export to pinned **ONNX CPU**, single-threaded,
  deterministic.
* **Migration `0023_model_registry_shadow.py`** —
  `tenants.cross_tenant_training_opt_in` (default `false`), `model_versions`,
  `shadow_predictions` (RLS, never alters served responses, 0 credits),
  `active_model_pointers` (nullable = deterministic baseline).
* **`models/`** — `runtime.py` (verify `sha256` before load; no RNG),
  `shadow_runner.py`, `promotion_gate.py` (G1 reliability, G2 construct, G3
  incremental validity with bootstrap CI excluding 0, G4 fairness/invariance,
  G5 engagement, G6 calibration, adversarial synthetic learners, zero-RNG replay
  byte-identical over 1,000 frozen inputs), `drift.py` (atomic rollback to
  baseline + audit row).

**Done when:** a candidate with `ΔAUC` CI crossing 0 is rejected; a passing
candidate promotes; replay of a promoted-model decision is byte-identical;
injected calibration drift triggers automatic rollback.

---

## Phase 6 — SDKs, console, full verification & pilot validation

SDK regeneration (`python sdk/generate.py`, `--check`), console screens for the
new surfaces, the full `make ci` gate on Python 3.12 + PostgreSQL 16 + Redis,
and the pilot validation that is allowed to move the `validation` axis.
