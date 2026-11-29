# Adapt engine

The learning-intelligence engine behind Adapt. A host (a school, a learning
product) sends us a learner and an interaction; we answer with what to do next,
how confident we are, and — when we are not — that we abstain. We do not
operate learners: the tenant owns identity, rosters and content, and hands us an
opaque `learner_id`.

It is past the skeleton. Tenancy with row-level security, API keys, a metered
credit ledger, encryption at rest, per-construct mastery with intervals, an
**abstention** when the evidence does not support an answer, a decision log that
replays byte-identically, an abstention/served metrics report with counted
exclusions, generated SDKs, and a console that renders all of it without inventing
a number. What it still does not have — probe instruments, calibration, the
reference host — is in `KNOWN_GAPS.md`, and that file is the honest one.

Two claims a review should test, because they are the product. **We abstain rather
than guess**, and every abstention names the one thing that would change the
answer. **A number is only served when it is defensible**: below the evidence
floor the answer is a count and a need, not a value.

Read these three files before writing code:

| File | What it decides |
|---|---|
| `DECISIONS.md` | every choice a reader could reasonably have made differently, with the reason and what would make it wrong |
| `KNOWN_GAPS.md` | what is not built, not tested, or not true yet — one table at the top, detail below |
| `../docs/v2/INTEGRATION.md` | the host-facing contract: error codes, response shapes, what a host may rely on |

## What exists, precisely

The engine is an HTTP service with a closed surface. Everything below is
implemented, migrated and covered by a test that fails if it stops being true;
`KNOWN_GAPS.md` is the list of what is *not*, and it is the honest one.

| Surface | What it does | Where |
|---|---|---|
| `POST /v1/observe` | up to 500 events per batch, idempotent by key; free text is hashed at the door, never stored | `api/observe.py`, `observe/` |
| mastery | a shrunk BKT estimate with a Wilson interval, or an abstention that names the count that would unlock it | `mastery/`, `api/mastery.py` |
| `POST /v1/decide` | one of four actions (`next_item_difficulty`, `spaced_review`, `worked_example`, `abstain`) with the claims that justify it | `decide/`, `api/decide.py` |
| `/v1/decisions/{id}/replay` | recomputes a stored decision from its frozen inputs and fails on a single differing byte | `decide/service.py` |
| metrics | abstention and served rate from one denominator, every exclusion counted, Wilson intervals | `metrics/` |
| tenancy | `FORCE` row-level security, an owner role with no runtime grants, an app role that cannot run DDL | `migrations/`, `db/` |
| keys, credits, webhooks | minted once and stored as a digest; `granted = available + held + consumed + forfeited`; Standard Webhooks signatures | `auth/`, `credits/`, `webhooks/` |
| console | three screens (overview, connections, learner) at `/console` from the same process, reading four endpoints with the tenant key | `console/` |
| SDKs | generated clients with a quickstart each | `../sdk/` |

**What it is not.** No learner-facing product, no authored content, no model
training, no diagnosis. A host keeps identity and content and hands us an opaque
`learner_id`; we answer with what to do next and how sure we are. When we are not
sure, we abstain and say why — that abstention is a product feature, not an error
path, and `METRICS.md` is how it is measured.

## From clone to a served decision

Linux or macOS, **Python 3.12** (not 3.13, not 3.14 — the pins are 3.12), and no
Docker: the bundled PostgreSQL ships with the dev extras. Every command below was
run as written against a fresh database while this section was written.

```bash
# 1. install — check the interpreter, do not assume it
cd ~/Adapt/engine            # absolute path; `ls pyproject.toml` must succeed here
rm -rf .venv                 # a .venv left by an earlier attempt keeps its old interpreter
python3.12 --version         # must print Python 3.12.x  (Fedora: dnf install python3.12)
python3.12 -m venv .venv
.venv/bin/python --version   # must print Python 3.12.x — verify, do not assume
.venv/bin/pip install -e ".[dev]"
```

```bash
# 2. PostgreSQL, in its own terminal — leave it running
.venv/bin/python scripts/dev_postgres.py
# prints: postgresql://postgres:@/postgres?host=/tmp/adapt_pg_dev
#         export ADAPT_TEST_DATABASE_URL='postgresql://postgres:@/postgres?host=/tmp/adapt_pg_dev'
```

```bash
# 3. the two roles — adapt_owner (migrations) and adapt_app (runtime, DML only)
export ADAPT_TEST_DATABASE_URL='postgresql://postgres:@/postgres?host=/tmp/adapt_pg_dev'
ADAPT_BOOTSTRAP_DATABASE_URL="$ADAPT_TEST_DATABASE_URL" .venv/bin/python scripts/bootstrap_db.py
# roles ready: adapt_owner (owner, migrations), adapt_app (runtime, DML only)
```

```bash
# 4. the schema — 17 migrations, all reversible, up to 0017_replays_append_only
export ADAPT_MIGRATION_DATABASE_URL='postgresql://adapt_owner:@/postgres?host=/tmp/adapt_pg_dev'
.venv/bin/alembic upgrade head
```

```bash
# 5. the environment the sandbox and the server both read
export ADAPT_ENV=test
export ADAPT_DATABASE_URL='postgresql://adapt_app:@/postgres?host=/tmp/adapt_pg_dev'
export ADAPT_MASTER_KEY=dev-master-key-32-bytes-long-xxxx
export ADAPT_KEY_PEPPER=dev-pepper-synthetic-only
```

`ADAPT_ENV=test` and not `development` because key issuance accepts only `live`
and `test` today, so `sandbox seed` fails under `development` with
`KeyFormatError` — a reported defect, `KNOWN_GAPS.md` §41. It is also why
`make dev` does not run: see the note below.

```bash
# 6. a throwaway tenant, three synthetic learners, and the loop in one command
.venv/bin/adapt sandbox seed
```

Seed ends with the three lines a stranger needs — where the screen is, how to get
the key it asks for, and which learner to type in:

```
next: adapt sandbox demo
      adapt console          # then open http://127.0.0.1:8000/console
      key: python -c "import json;print(json.load(open('.adapt-sandbox.json'))['key'])"
      learner to try: learn-sandbox-steady (seeded with 24 events; the console's learner panel takes a learner id)
```

```bash
# 7. the console, in its own terminal — API and screens from one process
.venv/bin/adapt console
# console: http://127.0.0.1:8000/console
```

Paste the key from step 6's `key:` line (`python -c "import json;print(json.load(open('.adapt-sandbox.json'))['key'])"`).
`.adapt-sandbox.json` is mode 600 and git-ignored; the tenant is disposable. The
learner panel takes `learn-sandbox-steady` — a *seeded* learner, because
`/v1/decide` for a learner the tenant has never observed is a `404
learner_unknown`, which is the correct answer rather than a bug.

`/v1/version` needs no key: an operator checking a deploy should not need a
credential. `/v1/health` needs none either, and on this sandbox it answers **503**
with `{"status":"unavailable","db":true,"redis":false}` — it treats Redis as
required, and the dev path ships none (`KNOWN_GAPS.md` §3). The onboarding
consequence, including why it breaks `make dev`, is §42 and §43.

### `make dev` exists and does not run yet

`scripts/dev_up.py` (207 lines, added in PR #69) is meant to do steps 2–7 in one
command. It does not, for three compounding reasons, all reported in
`KNOWN_GAPS.md` §43 and none fixed here — each is a behaviour change:

```
— serving on http://127.0.0.1:8021
usage: adapt sandbox [-h] {seed,demo} ...
adapt sandbox: error: argument action: invalid choice: 'console' (choose from 'seed', 'demo')
error: the app did not answer /v1/health
```

It calls `adapt sandbox console`, which is a top-level command (`adapt console`);
it gates on a `/v1/health` **200**, which this sandbox cannot return (§42); and it
defaults `ADAPT_ENV=development`, which cannot mint a key (§41). With the first
line patched in a scratch copy, the server starts and the health poll returns 503
until the 45-second timeout. Until those land, use the seven steps above.

## The demo, in one command

```bash
.venv/bin/adapt sandbox demo   # abstain -> needs -> serve -> replay, every number from a response
```

It re-runs the loop with timestamps against the seeded tenant and prints an
abstention rather than hiding one — if the engine declines, the transcript says so
and names what it needs (`needs: {"trials": 7}` is a real line from it). The
learners are **synthetic and labelled as such**: a guesser (right about one time in
five), a steady learner, and an over-confident one. The whole run takes under a
second on the seeded tenant.

The SDKs live one level up, in `sdk/` (`sdk/README.md`): generated from this app's
OpenAPI document, thin by design, with a `curl` example next to them. Against the
sandbox above, from the repository root:

```bash
python3 -m venv /tmp/sdkvenv && /tmp/sdkvenv/bin/pip install -q ./sdk/python
/tmp/sdkvenv/bin/python - <<'SNIP'
import json
from adapt_sdk import Client

sandbox = json.load(open("engine/.adapt-sandbox.json"))
client = Client("http://127.0.0.1:8000", sandbox["connection_key"])
d = client.decide({"learner_id": "learn-sandbox-steady", "skill": "skill.fractions"})
print(d["action"], d.get("reason"), d["claim_ids"])
SNIP
# next_item_difficulty None ['clm_0002', 'clm_0004']
```

The sandbox writes two credentials and they are not interchangeable: `key` is the
tenant credential the console reads admin routes with, `connection_key` belongs to
a connection and is what `observe` and `decide` accept — the split is the point
(`DECISIONS.md` §8).

Provision a tenant and get its first key (owner credential):

```bash
export ADAPT_MIGRATION_DATABASE_URL='postgresql://adapt_owner:@/postgres?host=/tmp/adapt_pg_dev'
.venv/bin/python scripts/provision_tenant.py --slug acme --name "Acme College"
# prints tenant_id and one API key; the key is stored only as a digest
curl -s -H "Authorization: Bearer <key>" localhost:8000/v1/whoami | jq
```

### When it goes wrong, it is one of these five

| Symptom | Cause |
|---|---|
| `does not appear to be a Python project: neither 'setup.py' nor 'pyproject.toml' found` | you are not in `engine/`. `cd ~/Adapt/engine` with the absolute path |
| `No module named 'adapt_engine'` | the install half-finished, or you are in the wrong directory. Reinstall from `engine/` |
| `error: ADAPT_BOOTSTRAP_DATABASE_URL is required` | run step 3 as written, or export `ADAPT_TEST_DATABASE_URL` first — the script falls back to it |
| uvicorn imports from a `python3.14` path, or `ModuleNotFoundError` under `.venv` | a stale `.venv` from an earlier attempt. `rm -rf .venv`, recreate, check `.venv/bin/python --version` |
| `KeyFormatError: env must be one of ('live', 'test')` | `ADAPT_ENV` is `development` or `staging`. Use `test` for the sandbox (`KNOWN_GAPS.md` §41) |

The bundled server hands out a **socket** URL (`...?host=/tmp/adapt_pg_dev`) with
trust auth, so no password appears in it. If you point the variables at
`localhost:5432` instead, you need your own server and its passwords.

## Where the invariants live

Each of these is enforced by something that fails, not by a comment:

| Invariant | Enforced by | Proved by |
|---|---|---|
| One tenant cannot see another's rows | `FORCE` RLS + `SET LOCAL adapt.tenant_id` in every transaction | `tests/test_tenancy_isolation.py`, sabotage modes in `tests/conftest.py` |
| Routes never filter by tenant themselves | `tenant_connection` dependency | `tests/test_auth_http.py` (another tenant's id is a 404, not a 403) |
| No API-key hash leaves the database | `adapt_resolve_api_key(text, bytea)` returns no hash; no table privileges on `api_keys` | `tests/test_schema.py::test_no_definer_function_returns_a_hash` |
| Credits balance: `granted = available + held + consumed + forfeited` | derived on read; consumption only from `entry_type='settle'` | `tests/test_credits.py` (every money-moving test asserts it) |
| Personal data is ciphertext at rest, bound to its cell | AES-GCM, AAD = tenant + row + column | `tests/test_crypto.py` (swap, move, AAD mismatch all raise) |
| A master key can actually be retired | header carries a data key version; `kid` lives on the wrapped-key row | `tests/test_crypto.py::test_a_master_key_can_be_retired_after_rewrap` |
| A retired key cannot be dropped too early | startup refuses when a kid in use has no key | `tests/test_crypto.py::test_startup_still_refuses_when_a_key_is_dropped_before_rewrap` |
| Errors carry one shape and only documented codes | one handler; `scripts/check_openapi.py` against the contract doc, read as written | `tests/test_check_openapi.py` |
| Migrations are reversible and schema-only | `up → down → up` in CI; no `INSERT`/`UPDATE` in a migration | `tests/test_migrations.py` |
| A paused connection says so, and a revoked one stops authenticating | `403 connection_paused` raised in `ingest_connection`; revoke revokes the key in the same transaction | `tests/test_connections.py::test_pause_is_an_explicit_403_and_resume_lifts_it` |
| A webhook signature cannot be forged or replayed | Standard Webhooks HMAC + a five-minute window + a bounded seen-set | `tests/test_webhooks.py` (forged, other-secret, stale, duplicate) |
| One event is delivered once | derived `webhook-id` + `UNIQUE (tenant_id, webhook_id)` | `tests/test_connections.py::test_a_duplicate_enqueue_is_a_no_op` |
| A delivery log never holds a payload | no body column exists | `tests/test_connections.py::test_the_delivery_log_has_no_place_for_a_payload` |
| A batch is stored once, however many times it is sent | `UNIQUE (tenant_id, idempotency_key)` + the stored response replayed verbatim | `tests/test_observe.py::test_the_same_batch_twice_returns_the_original_response_and_writes_nothing` |
| A guesser is never served mastery (G2, blocks release) | shrinkage toward the cohort prior + a cap at `p_guess + 0.05` when the evidence does not clear guessing | `tests/test_mastery.py::test_a_guesser_is_never_served_mastery` (plus two adversarial constructs) |
| Below eight observations the answer is a count, never a number | `insufficient_evidence` + `needs.trials`, raised before the estimator runs | `tests/test_mastery.py::test_below_the_floor_the_answer_is_a_count_not_a_number` |
| The same history serves the same bytes | stored counters + stored prior version + a total order on trials; no RNG, no ambient clock | `tests/test_mastery.py::test_the_same_history_serves_the_same_bytes`, `tests/golden/mastery/` |
| A refit cannot quietly change what a customer is told | a new `skill_priors` version per fit, refused below 20 learners / 200 observations | `tests/test_mastery.py::test_the_refit_writes_a_version_and_logs_the_fit`, `test_the_refit_refuses_a_cohort_below_the_floor` |
| A replayed or duplicated batch is not evidence | the fold runs on the batch's `fresh` list, inside the batch transaction | `tests/test_mastery.py::test_a_replayed_batch_does_not_move_mastery` |
| Every recommendation cites a claim that resolves | `claims` rows are gated by CHECK (construct, evidence floor, boundary) and seeded before use | `tests/test_decide.py::test_a_claim_below_its_evidence_floor_cannot_be_written` |
| Advice is reproducible from its own inputs | `decisions.inputs` is frozen at serve time; replay recomputes and raises on mismatch | `tests/test_decide.py::test_a_hundred_stored_decisions_replay_byte_identically`, `test_replay_fails_loudly_when_a_stored_body_is_tampered` |
| An abstention is free and carries no number | credits are reserved only for a served decision; the abstention body has no `value` key | `tests/test_decide.py::test_an_abstention_is_free_and_a_serve_is_not`, `test_an_abstention_has_no_value_field_and_names_its_need` |
| Nothing is billed except a served decision | abstentions, failures, retries, replays, reads and `X-Adapt-Test` traffic write **no** ledger rows — asserted as an empty ledger, not as a flag | `tests/test_metering.py` (four zero-ledger cases, one row-count test, one 200-decision corpus) |
| A served decision bills exactly once | one `reserve` and one `settle` in the request transaction; `credit_consumption` reads `entry_type='settle'` only | `tests/test_metering.py::test_a_served_decision_reserves_and_settles_exactly_once`, `::test_a_retry_writes_no_additional_ledger_rows` |
| Abstention is always reported with served rate, from one denominator | `metrics/service.py::report` computes both from `decide_requests_valid`; removing `served` turns a test red | `tests/test_metrics.py::test_served_rate_is_reported_from_the_same_denominator` |
| The metric denominator is the fixture's, not the code's | 30-call fixture in `tests/fixtures/metrics_abstention.json`; the test asserts the literal 20 and `rows = denominator + exclusions` | `tests/test_metrics.py::test_the_thirty_decision_fixture_reproduces_the_rate` |
| Replays, test traffic and paused connections are excluded and counted | `exclusions` counts each one; a replay bumps `decisions.replay_count` so the count is measured, not assumed | `tests/test_metrics.py`, `tests/test_metering.py::test_a_retry_writes_no_additional_ledger_rows` |
| A validity flag never fires on good performance | `straight_line` reads the `response`, not `correct`; `rapid_guess` needs an incorrect answer; severity is published and only `uninformative` flags can gate serving | `tests/test_observe.py::test_a_run_of_correct_answers_is_never_flagged`, `::test_a_fast_correct_answer_is_fluency_not_a_guess`, `::test_flag_severity_is_published_for_every_flag` |
| Over quota is a free 402 that writes nothing | one conditional upsert; the batch row is written after it returns a seat | `tests/test_observe.py::test_over_quota_is_402_with_resets_at_and_writes_nothing` |
| A paused connection's events are refused, not dropped and not stored | the pause refusal happens before the idempotency row and before quota | `tests/test_observe.py::test_a_paused_connection_cannot_ingest_and_nothing_is_stored` |
| No learner's free text is stored | `response` is hashed at ingest; only `response_digest` and `response_length` exist | `tests/test_observe.py::test_the_free_text_answer_is_hashed_and_not_stored` |
| An unknown field is refused, and the error names it | a closed allowlist in `observe/schema.py` | `tests/test_observe.py::test_an_unknown_key_in_an_event_is_rejected_and_named` |

## Routine operations

```bash
make check          # lint + format + types + contract + tests (what CI runs)
make ci             # the whole gate, including migrations and the in-tree contract
make test           # pytest only
make migrate        # alembic upgrade head (owner URL)
make roundtrip      # alembic up → down → up on a scratch database
```

**Create a connection.** Control-plane: an `admin` key, not a host runtime key.

```bash
curl -s -X POST localhost:8000/v1/admin/connections \
  -H "Authorization: Bearer $ADMIN_KEY" -H 'content-type: application/json' \
  -d '{"host_name":"acme-web","environment":"test","event_quota_monthly":250000,
       "webhook_url":"https://hooks.example.test/adapt"}' | jq
# 201: {connection, key{full_key shown once}, webhook_secret{shown once}}
curl -s -X PATCH localhost:8000/v1/admin/connections/$ID \
  -H "Authorization: Bearer $ADMIN_KEY" -H 'content-type: application/json' \
  -d '{"status":"paused"}'        # ingest now answers 403 connection_paused
curl -s -X DELETE localhost:8000/v1/admin/connections/$ID \
  -H "Authorization: Bearer $ADMIN_KEY"   # its key now answers 401
```

**Send events.** `POST /v1/observe` takes up to 500 events per batch (1 MB), an
`Idempotency-Key` derived from the logical operation, and nothing else. `202`
returns the counts, the flags that fired and the month's usage; the same key
replays the stored response; a key with a different body is `409`.

```bash
curl -s -X POST localhost:8000/v1/observe \
  -H "Authorization: Bearer $CONNECTION_KEY" -H 'content-type: application/json' \
  -H "Idempotency-Key: $DERIVED_KEY" \
  -d '{"events":[{"learner_id":"learner-0001","skill":"skill.fractions",
       "item_id":"item-001","correct":true,"ts":"2026-11-17T09:00:00Z",
       "decision_id":"dcn_…"}]}' | jq
# 202: {batch_id, accepted, duplicates, flags, decision_attribution, usage{…,resets_at}}
# 402 quota_exhausted (free, nothing written) | 403 connection_paused | 413 | 422
```

**Keep the partitions ahead.** `learning_events` is partitioned by month, and the
runtime role cannot run DDL. Run `python -m scripts.ensure_event_partitions`
monthly (as the owner) and `--check` nightly: it exits 1 when an event has landed
in the default partition, which is the only warning the design gives.

**Read a mastery estimate.** `GET /v1/mastery/{skill}?learner_id=...` returns
either a calibrated value with an interval, or an abstention that names the count
that would unlock it. `GET /v1/mastery?learner_id=...` returns every skill the
learner has evidence on. Reads need the `read_model` scope.

```bash
curl -s -H "Authorization: Bearer <key>" \
  "localhost:8000/v1/mastery/skill.fractions?learner_id=learn-0001" | jq
# { "value": 0.54, "interval": {"low":0.3256,"high":0.7469,"mass":0.95},
#   "estimator": "shrunk_rate", "prior": {"source":"cohort_prior","strength":12},
#   "n": 12, "served": "L1", "limited_by": null, ... }
# { "abstain": true, "reason": "insufficient_evidence", "needs": {"trials": 3}, "n": 5 }
```

**Ask what to do next.** `POST /v1/decide` returns one of three actions with the
claim that justifies it, or an abstention that names what would change the answer.
A served decision reserves and settles one credit (`X-Adapt-Billed: 1`); an
abstention is free, always (`X-Adapt-Billed: 0`). `X-Adapt-Test: 1` — set
automatically when `ADAPT_ENV=staging` — serves the same answer, bills nothing and
stores the row as test traffic so metrics exclude it.

```bash
curl -s -X POST localhost:8000/v1/decide \
  -H "Authorization: Bearer <key>" -H "Idempotency-Key: decide-learn-0001-1" \
  -d '{"learner_id":"learn-0001","skill":"skill.fractions"}' | jq
# { "action": "next_item_difficulty", "abstain": false,
#   "recommendations": [{"action":"…","confidence":{"point":0.54,"interval":{…}},
#                        "why":"…","cites":["clm_0002","clm_0004"],"expires_at":"…"}],
#   "claim_ids": ["clm_0002","clm_0004"], "reason_codes": ["mastery_band_mid"],
#   "level": {"served":"L1","limited_by":null,…}, "estimate": {…} }
# { "action": "abstain", "reason": "insufficient_evidence",
#   "needs": {"trials": 5}, "reason_codes": ["insufficient_evidence"] }
```

Replay any stored decision from its own frozen inputs — CI does this for a hundred
of them and fails on a single differing byte:

```bash
curl -s -X POST localhost:8000/v1/decisions/<decision_id>/replay \
  -H "Authorization: Bearer <key>" -D- | jq   # X-Adapt-Replayed: identical
```

**Read the abstention metric.** Abstention and served rate come back together,
from one denominator, and every exclusion carries its own count — so a number in
a slide can be traced to the query that made it.

```bash
curl -s -H "Authorization: Bearer <admin key>" \
  "localhost:8000/v1/admin/metrics/abstention?from=2026-11-01T00:00:00Z&to=2026-12-01T00:00:00Z" | jq
# { "rate": 0.6, "numerator": 12, "denominator": 20,
#   "interval": {"low":0.3866,"high":0.7812,"confidence":0.95},
#   "served": {"numerator": 8, "rate": 0.4, "denominator": 20, "interval": {...}},
#   "reasons": {"insufficient_evidence": 3, …},
#   "exclusions": {"test_traffic": 3, "paused_or_revoked": 2, "replays": 5},
#   "by_construct": [...], "abstention_polling": {"alerting": [], …},
#   "metric_version": "abstention@1", "unmeasured": ["refusals", "errors", …] }
```

**Refit the priors (nightly, owner credential).** A cohort below 20 learners or
200 new observations is *refused*, not fitted — the previous version keeps
serving and the refusal is printed with its counts.

```bash
.venv/bin/python -m scripts.refit_cohorts --database-url "$ADAPT_MIGRATION_DATABASE_URL"
```

**Golden files.** `tests/golden/mastery/*.json` pin the served number for three
histories. They are not fixtures to regenerate: a changed number is a changed
customer-facing value and needs a version bump (DECISIONS §19.6).

**Measure ingest before believing a number.** `python -m scripts.load_observe
--events 400000 --workers 4 --admin-key …` against a running server prints
p50/p95/p99 per batch and µs/event against METERING §1.1.

**Add a migration.** `migrations/versions/` is hand-written: autogenerate
cannot express `FORCE ROW LEVEL SECURITY`, the two policy clauses or the grants,
and those are the parts that decide whether a tenant can see another's rows.
Number the file, set `down_revision` to the current head, write the `downgrade`
first, and run `make roundtrip`. A migration carries schema, not data.

**Rotate the master key.** Re-wrapping touches one column on one row per tenant
and no learner data. The full lifecycle, the preflight question and its answer
are in `DECISIONS.md` §13 and at the top of `scripts/rotate_master_key.py`:

```bash
.venv/bin/python scripts/rotate_master_key.py status
# start the service with ADAPT_MASTER_KEY=<new> ADAPT_MASTER_KEY_ID=k2
#                and   ADAPT_MASTER_KEY_PREVIOUS=<old> ADAPT_MASTER_KEY_PREVIOUS_ID=k1
.venv/bin/python scripts/rotate_master_key.py rewrap
.venv/bin/python scripts/rotate_master_key.py preflight k1   # must answer 0
# then drop ADAPT_MASTER_KEY_PREVIOUS and restart
```

**Reset.** `dropdb adapt && createdb adapt && alembic upgrade head`, then
provision again. There is no seed data: tenants are created by provisioning,
never by a migration.

**Read the audit log.** `scripts/audit_query.py` is owner-only and read-only:

```bash
.venv/bin/python scripts/audit_query.py --auth-failures --minutes 60
.venv/bin/python scripts/audit_query.py --key-events --tenant <uuid>
```

## What is open

See `KNOWN_GAPS.md` for the table and the detail. The short version: Redis has
never been reachable, the rate limiter is per process, the console screens are
owed, rotation has a command but no scheduler, data-key rotation does not exist,
webhooks have never reached a real receiver and nothing schedules the dispatcher
(§1a), and the learning model itself is increment 3.
