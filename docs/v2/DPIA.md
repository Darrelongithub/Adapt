# DPIA — data protection impact assessment

**Status:** template v1, engine-side analysis complete. **Not legal advice.** The controller completes
Part B and signs Part C; we cannot sign it for them, and a processor that offers a pre-signed DPIA is
telling the DPO what it wants to hear.

**Relationship to `PRIVACY.md`:** that file holds the facts — roles, data map, retention, refused
categories. This file is the *assessment instrument*: the screening, the risk register, the mitigations
we can actually point at in code, and the blocks a DPO fills and signs. Where the two could drift, the
facts live in `PRIVACY.md` and this document cites it rather than restating it.

---

## 0. How to use it

Three parts, and the split matters:

| Part | Who completes it | What it contains |
|---|---|---|
| **A** | us, once | what the engine processes, why, and which mitigations are enforced by code |
| **B** | the controller, per deployment | scale, cohort, ages, constructs enabled, jurisdiction, sub-processors |
| **C** | the controller and its DPO | consultation, residual risk accepted, sign-off, review triggers |

A DPIA is not a document about a product. It is a document about **a deployment**: the same engine
processing 40 consenting adults in a research pilot and 30,000 schoolchildren are different risks, and
only Part B knows which one is happening.

---

## 1. Screening — is a DPIA required?

Applying the EDPB's nine criteria and the ICO's equivalent list. Each row is answered for the engine
(Part A) and flagged where the answer depends on the deployment (Part B).

| Criterion | Applies? | Why |
|---|---|---|
| Systematic and extensive evaluation of individuals | **Yes** | every learner acquires a per-construct estimate with an interval; the estimate drives what they are shown next |
| Innovative technology or novel use | **Yes** | evidence-gated adaptive sequencing with published uncertainty; not a quiz bank |
| Data on vulnerable data subjects | **Depends** | minors in a school deployment: **yes**. `cognitive_support` is 18+ by product decision (`ADR-001`), so that profile is not a minors' surface |
| Special category or highly personal data | **Depends** | `cognitive_support` is disability-adjacent: treat as special category (see `CONSENT_COGNITIVE.md`). Core mastery constructs are not, by design |
| Large scale | **Depends** | a single school is not large scale; a regional authority may be |
| Matching or combining datasets | **No** | no cross-tenant linkage, no external enrichment, no third-party analytics (`PRIVACY.md` §9) |
| Invisible processing | **Partial** | the learner does not see the model state, only its consequences; the console shows an admin the estimate |
| Tracking, or denying access to a service | **Partial** | timestamps and latency are recorded per event; a learner is never locked out for abstaining |
| Innovative use of sensitive data with automated decisions | **Partial** | recommendations are advice with citations, never an automated decision about a person's status |

**Conclusion:** for a school deployment, or any deployment enabling `cognitive_support`, **a DPIA is
required** and this template is the starting point. For a pilot with consenting adults on core
constructs, a screening record showing "no" against each criterion is acceptable — but the record has
to be made, not assumed.

---

## 2. Part A — fixed: what the engine processes

### 2.1 What it holds

Five classes, and no sixth: learning events, probe trials and validity flags, derived model state,
decision records with citations, and the credit ledger. The field-level map, and the default retention
for each class, are `PRIVACY.md` §3 and §5 — not repeated here.

One rule is worth restating because it is enforced in code: **`learner_id` is validated against
`^[a-z0-9][a-z0-9_-]{7,63}$` and rejects `@`, `+` and any 7+ digit run**, so a host that tries to send
a name or an admission number gets an error telling it not to. We never receive the mapping from
identifier to person (`PRIVACY.md` §2).

### 2.2 The exhaustive purpose list

1. **Sequence the next item** for a learner at a difficulty the evidence supports (`next_item_difficulty`
   targets 0.78 expected success — `MEASUREMENT.md`).
2. **Estimate mastery per construct with an interval**, and abstain when the evidence does not support
   an estimate (`INTEGRATION.md` §6B).
3. **Produce a cited recommendation** — or an abstention naming the trials it needs.
4. **Administer the tenant**: the console shows an administrator aggregate abstention and served rates,
   connection health, credit consumption, and a per-learner inspector for support purposes.

That is the whole list. Anything else — grading, eligibility, admissions, teacher performance,
insurance — is outside the purposes for which the data was collected, and `PRIVACY.md` §9 refuses it at
contract level.

### 2.3 Lawful basis — analysis, not a claim

The controller decides; these are the two we will support in a DPA without reservation:

* **Public task or legitimate interests** for core learning constructs in an institutional deployment,
  with the balancing test recorded by the controller. The mitigation that makes the balancing test
  defensible is minimisation: pseudonymous identifiers, no free text, no PII accepted.
* **Explicit consent** for `cognitive_support`, un-bundled and separate, because the profile is
  disability-adjacent (`CONSENT_COGNITIVE.md` argues this and specifies the mechanism).

The engine enforces the consequence of a missing basis rather than trusting the paperwork: with no
recorded grant for a construct whose consent is required, `decide` **abstains** with reason
`consent_withheld` (`METRICS.md` §1.3) instead of serving a recommendation.

### 2.4 Necessity and proportionality — the four structural choices

1. **Abstention is a minimisation measure.** When the evidence is insufficient the engine says so and
   names the trials it needs, rather than producing an inference it cannot support. Less data is turned
   into claims, not more.
2. **Uncertainty is published.** An estimate travels with an interval and its `n`; the console shows
   them; the learner surface shows three-band words. A number the reader cannot qualify is a
   proportionality problem, not just a UX one.
3. **Validity flags may exonerate and never accuse.** A learner who is succeeding is never flagged as
   inattentive (`MEASUREMENT.md` §4, `METRICS.md` §1.3). This is a design constraint against the
   inference class that most often harms people.
4. **No per-learner model fitting.** The estimator is a shrunk rate with a prior, not a per-person belief
   model, so the derived state is a defensible statistic rather than a behavioural profile.

### 2.5 Retention, transfers, security

* Retention: `PRIVACY.md` §5 — 24 months for events, 36 for probe trials, and the purge is observable
  in the console so retention is a fact rather than an aspiration.
* Transfers: `PRIVACY.md` §2 — storage region is a contractual field; SCCs plus a transfer impact
  assessment for EU; Kenya DPA s.49 safeguards otherwise.
* Security, as enforced: row-level security forced on every tenant table with the tenant set per
  request; `UPDATE` on `decisions` not granted to the runtime role, so a served decision cannot be
  rewritten; append-only replay log; the contract guard polices error codes and normative doc sections
  in CI (`INTEGRATION.md` §6, §7A).

---

## 3. Part B — per deployment (controller completes)

> Copy this block into the deployment record, answer every row, and delete the guidance in italics.

| Field | Answer |
|---|---|
| Controller (legal entity, address) | |
| DPO or privacy contact | |
| Jurisdiction(s) and the basis relied on | |
| Data subjects: who, ages, roughly how many | |
| Decision-making capacity considerations (if any) | |
| Constructs enabled | *core mastery only / + `cognitive_support` / other* |
| Retention chosen, if shorter than the defaults | |
| Consent mechanism and where the record lives | |
| Who may see the learner inspector | |
| Systems the engine is integrated with | |
| Sub-processors used (hosting, email, error tracking) | |
| Storage region and transfer mechanism | |
| Minimum cohort size before an aggregate is displayed | |
| Incident contact and notification path to the regulator | |

**Two fields carry more risk than the others.** *Ages* decides whether this is a children's-data
processing operation. *Minimum cohort size* decides whether an aggregate the console displays can
re-identify a learner who is the only one in a category — a school with eleven learners and one flagged
connection is a re-identification problem that no amount of pseudonymity fixes.

---

## 4. Risk register

Likelihood × severity is the controller's to rate in Part B; what follows is the risk, the mitigation we
can point at in code, and the residual we cannot remove.

| # | Risk | Mitigation in the engine | Residual |
|---|---|---|---|
| 1 | **The cognitive profile reveals a disability** and becomes special category data the learner did not disclose | profile targets presentation parameters only, never names a condition; explicit separate consent; no staff-facing label; derived state deleted on withdrawal (`CONSENT_COGNITIVE.md`) | **high** if a host combines outputs with outside knowledge — contract, audit, and no export of the profile |
| 2 | **Use for grading, eligibility or admissions** | purposes enumerated in §2.2; no endpoint returns a score for a decision about a person; contract refuses it (`PRIVACY.md` §9); decision evidence is auditable | medium — a determined host can copy numbers into its own system |
| 3 | **Re-identification in a small cohort** | pseudonymous identifiers, PII rejected at ingest, no cross-tenant linkage | medium — depends on Part B's cohort minimum |
| 4 | **A wrong estimate harms a learner** — false certainty drives the wrong content | intervals, evidence floors, abstention, flags that exonerate only, no per-learner belief model | low–medium, and **measured**: abstention and interval width are the headline metrics (`METRICS.md`) |
| 5 | **Automation bias** — staff treat a recommendation as a verdict | every recommendation carries citations; `needs` is published when abstaining; human in the loop is mandated by `ADR-001` §5 (CRPD Art. 24) | medium — a property of people, not code |
| 6 | **Scope creep to constructs nobody consented to** | per-construct consent scopes; missing grant → `consent_withheld` abstention | low |
| 7 | **Cross-tenant disclosure** | RLS forced per table, tenant set per request, cross-tenant tests in the suite | low |
| 8 | **Excessive retention** | purge job with observable receipts; per-class schedules | low |
| 9 | **A supporter sees probe data the learner did not name them for** | supporter scope recorded; probe data released only to a named recipient (`ADR-001` §3) | medium |
| 10 | **Minors' consent taken without a valid guardian process** | the controller's duty; the engine requires a per-learner consent record but **cannot verify capacity or guardianship** — stated so nobody assumes it does | controller-dependent, and the largest single unknown in a school deployment |

Rows 1 and 10 are the two an institution's DPO will stop on. Neither can be closed by documentation;
both are closed by not doing the thing (`cognitive_support` off, or a verified guardian process) or by
accepting the risk with the learner's interests represented in the decision.

---

## 5. Part C — consultation and sign-off

Before sign-off, the controller records:

* advice from the DPO (§4 rows 1 and 10 are the ones to put in front of them);
* the views of data subjects or their representatives — for `cognitive_support`, learners with
  intellectual disabilities or their advocacy organisations, not a proxy opinion;
* any prior consultation with a supervisory authority, if residual risk stays high.

| | Name | Role | Date |
|---|---|---|---|
| Prepared by (controller) | | | |
| Reviewed by (DPO) | | | |
| Accepted by (senior owner) | | | |
| Engine version assessed | | | *the tag or commit the assessment covers* |

**Review triggers**, any one of which reopens this document: a new construct enabled, a new age group, a
new jurisdiction or transfer route, a change to retention, a security incident, a model change that
alters what is inferred, or twelve months elapsing — whichever comes first.

---

## 6. What this document does not do

* It does not establish the controller's lawful basis; it analyses and constrains the choice.
* It does not validate the pedagogy — that is `MEASUREMENT.md` and the reference conformance suite.
* It does not certify that a particular host's use is proportionate. Part B is where that is answered,
  and an unanswered Part B means the assessment is not finished.
* It does not replace legal advice in any jurisdiction.
