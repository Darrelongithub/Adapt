# Pilot validation — what moves `validation` from 1 to 2

`levels.py` publishes three axes: entitlement (contract), capability (code) and
validation (gates). Phases 0–6 moved **capability** to 2 and left **validation at
1** on purpose. This document is the checklist that would change that, written so
it can be argued with before any data exists.

---

## 1. What validation 1 means today, exactly

| Axis | Value | Evidence |
|---|---|---|
| `capability` | 2 | Layer 2a shipped: probes, factors, dimensions, hypotheses, spacing state, stuck detection (`tests/test_l2.py`, 0021) |
| `validation` | 1 | G1–G3 of `AGENT_M1` §8 pass **on pinned goldens and synthetic corpora**; no learner outcomes have been observed |
| Served | `min(requested, entitlement, 2, 1)` | so a tenant entitled to L2/L3 is served L2 only where `limited_by` is `capability`, and L1 with `limited_by: "validation"` otherwise |

Nothing in Phases 3–5 changed `served` for a real tenant. The capability bump is
a statement about code and tests; it is not a claim about learners.

---

## 2. The gates, and what each needs

| Gate | Question | Passes when | Data needed |
|---|---|---|---|
| **G1 reliability** | Does the estimate reproduce? | Byte-identical replay over ≥ 1,000 frozen decisions; golden set covers every branch | none beyond the repo |
| **G2 construct** | Is it measuring what it says? | Every served action cites a claim; every claim's `does_not_apply_when` is respected by the rule it gates | none beyond the repo |
| **G3 incremental validity** | Does L2 beat L1? | Held-out ΔAUC (L2 factors + PGLR interval vs L1 BKT alone) with a bootstrap interval excluding 0, on **unseen learners** | ≥ 300 learners with ≥ 20 trials each, split by learner not by trial |
| **G4 calibration** | Are the numbers probabilities? | ECE ≤ 0.05 and a reliability diagram that is not a diagonal line only in one bin | the G3 cohort, with a pre-registered binning |
| **G5 fairness / invariance** | Does it work for the populations it serves? | ΔAUC ≤ 0.05 across declared groups (input modality, profile, supporter-present) | the cohort must include switch/audio users and `cognitive_support` learners in numbers that can be compared |
| **G6 engagement / safety** | Does it help without pressuring? | Abstention rate does not rise beyond +2 points; no streak, countdown or "come back tomorrow" surface in any served body | a served-surface audit over a full pilot week, plus the console screenshot set |

Two gates are **blocking**, not scored:

* **Adversarial learners** — the `models/promotion_gate.py` S1 rows (never right,
  always right, alternating, saturated) must stay inside `(0, 1)`.
* **Consent integrity** — every pilot row must be traceable to an `observe` (and,
  for `cognitive_support`, a `cognitive_support`) grant that was live at write
  time; a single row without one invalidates that row and is counted.

---

## 3. Prerequisites before the first pilot row

1. **DPIA signed** (`docs/v2/DPIA.md`) with the `cognitive_support` profile in
   scope: disability data is sensitive under the Kenya DPA 2019, and the profile
   is single-case by design.
2. **Co-design session** (ADR-001 §6): learners with intellectual disabilities,
   support workers and teachers review the consent flow, the wording and the
   probe mechanics **before** any data is collected. This is not a usability
   review; it is a precondition.
3. **Assistive-technology audit**: screen reader, switch access and AAC actually
   in use — not simulated — against the declared contract in
   `accessibility/contract.py`.
4. **Institutional partner**: an adult education centre, TVET institution,
   supported-employment programme or NGO (ADR-001 §5). Not a generic "special
   needs" setting.
5. **Human in the loop**: a named supporter or teacher per participant, recorded
   in `learner_consents.nominee_supporter_id`, with scope limited to helping the
   learner decide.

---

## 4. The analysis, fixed in advance

Pre-registering the analysis is what stops a pilot from becoming a search for a
significant subgroup.

* **Unit of analysis**: the learner. Not the trial, not the session.
* **Primary outcome**: ΔAUC on held-out learners for the L2 estimate against the
  L1 BKT estimate, both computed on the same frozen rows.
* **Interval**: paired bootstrap, 2,000 draws, 95 %, resampling **learners**
  (`models/promotion_gate.bootstrap_indices` is the deterministic version used in
  the unit tests; the pilot analysis uses the same algorithm with a published
  salt so the result is reproducible).
* **Secondary outcomes**: ECE, abstention rate, refusal (`no` + `contest`) rate,
  independence-level change under `cognitive_support` (single-case, reported with
  `replications: n`).
* **Stopping rule**: fixed sample, decided before the first row. No interim
  peeking; a pilot stopped early is a pilot that found a fluctuation.
* **Replication**: a strategy effect is reported as "effective for *n* of *m*
  participants", never as a population claim (ADR-001 §6).

---

## 5. What would fail the pilot

Stated up front, because these are the outcomes a team is most tempted to
reinterpret:

* ΔAUC interval that includes 0 → **L2 stays unvalidated**, and the capability
  bump stands as a statement about code only.
* ECE above 0.05 → the estimate is a label, not a probability, and every served
  interval must be re-derived before the next pilot.
* Any group gap above 5 points → the model is not served to that group until the
  gap is explained, which is a blocking finding, not a caveat.
* A single row written without live consent → the consent gate is broken, and
  every number in the pilot is suspect until it is explained.
* A served body containing a streak, countdown, percentile or ability score → the
  profile CHECK was bypassed somewhere, which is a schema failure and stops the
  pilot.

---

## 6. What "validation 2" would then mean, and what it would not

It would mean: on this cohort, under this design, the L2 estimate beat the L1
estimate with an interval excluding zero, stayed calibrated, did not raise
abstentions, and did not differ across the groups we declared.

It would **not** mean: that the engine is validated for intellectual disability
in general, that a single-case effect generalises, that the model is clinically
meaningful, or that a host may drop the human in the loop. `KNOWN_GAPS` §35–§37
are the list of things this build still does not claim, and a pilot does not
shorten it — it adds evidence to it.
