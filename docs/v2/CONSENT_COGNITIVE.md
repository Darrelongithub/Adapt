# CONSENT_COGNITIVE — consent for the `cognitive_support` profile

**Status:** normative. The engine **must not compute or serve** the `cognitive_support` profile without a
recorded grant. This file answers `PRIVACY.md` §10.4: **yes, explicit and separate** — and it answers
`ADR-001` §3 with the mechanism the ADR left open.

**Scope note:** that profile is 18+ by product decision (`SPEC.md`, `ADR-001`). There is no guardian
path because there are no minors on this surface; the adults' consent question is **capacity**, not age,
and capacity is presumed, decision-specific, and supportable (CRPD Art. 12). Minors appear only in
school deployments of core constructs, where the controller's guardian process applies and the engine
enforces a per-learner consent record it cannot itself verify (`DPIA.md` §4 row 10).

---

## 1. Why this needs its own consent, un-bundled

The profile does not measure ability. It targets **presentation**: how much text, how much fading, how
much feedback, what pacing (`ADR-001` §1–2). On a strict reading that is not health data.

But a reader who sees the parameter set — high support, low load tolerance, dense feedback — can infer
a disability from it, and the inference is available without our ever writing a condition name. Two
consequences:

1. **Where the context makes the inference obvious, the data is health data** in all but label. We treat
   it as special category rather than arguing the label.
2. **Consent to learn is not consent to be profiled for accommodation.** Bundling them means a learner
   who wants the app has to accept the inference, which is not a free choice. So the grant is separate,
   explicit, and un-bundled — one toggle that can be off while everything else works.

The engine cannot tell which tenant context makes the inference obvious. So it requires the grant
**always**, and never relies on a deployment's judgement about its own risk.

---

## 2. What the profile is — and what it is never

**Computed:** the presentation parameters in `ADR-001` §2's strategy catalogue, each with the evidence
behind it and an abstention when the evidence is thin.

**Never computed, never stored, never returned:**

* a diagnosis, a condition name, or a category of disability;
* an ability, IQ or intelligence score;
* a label any member of staff can read off a screen ("needs support", "low ability", "SLD");
* a comparison with other learners;
* a recommendation about eligibility, funding, placement, or support level;
* a prediction about a learner's future performance outside this app.

If a host needs any of those, it does not need this engine, and `PRIVACY.md` §9 refuses the use.

---

## 3. The consent object — the engine contract

One record per learner per scope, append-only, tenant-scoped, readable by nobody outside the tenant:

| Field | Why it exists |
|---|---|
| `learner_id` | the subject; pseudonymous, PII-rejected at ingest |
| `scope` | `"cognitive_support"` — a string, so a second sensitive construct cannot reuse this grant |
| `granted_at` | when, and therefore which text version they agreed to |
| `text_version` | the exact easy-read text shown; a consent to a wording nobody can produce again is not evidence |
| `comprehension_passed` | the check result, not a literacy test (`ADR-001` §3.1) — recorded, never used to gate learning |
| `supporter_id`, `supporter_scope` | who may help, and whether they may receive probe data; nominee, not substitute decision-maker |
| `withdrawn_at`, `withdrawal_reason` | withdrawal needs no reason; the field is optional by design |
| `reconfirmed_at` | per-session reconfirmation, because `ADR-001` §3.3 makes consent continuous |

**The read path is the whole point.** Before serving anything for that construct, `decide` reads the
grant. No grant, expired, or withdrawn → **abstain with reason `consent_withheld`**.

That reason code already exists in `METRICS.md` §1.3 and is currently **unreachable, because no consent
store exists**. This document is the requirement that creates it. Shipping the profile before the store
would mean the code that is supposed to stop the inference has nothing to read.

---

## 4. The five states, and what each one does

| State | Engine behaviour | What the host sees |
|---|---|---|
| **Not offered** | nothing computed | `abstain`, `insufficient_evidence` or `consent_withheld`; no difference in the app's behaviour |
| **Offered, declined** | nothing computed, nothing stored beyond the decline | identical to not offered, except the reason code |
| **Granted** | profile computed for that construct only | recommendations with citations |
| **Withdrawn** | computed state deleted at the next purge (daily); prior decisions marked | identical to declined from that moment |
| **Expired / not reconfirmed** | treated as declined until reconfirmed | identical to declined |

**Declining must be indistinguishable from "we have no data yet"** in every field the host reads, apart
from the reason code. A decline that degrades the learning experience turns consent into a toll gate;
a decline that changes nothing visible is the only version a person can genuinely refuse.

---

## 5. Withdrawal

* **Immediate, unexplained, unsigned.** One tap. No confirmation dialogue, no "are you sure", no
  co-signature — `ADR-001` §3.4, and it is a mechanism, not a courtesy.
* **It deletes derived state, not the learning plan.** The learner keeps their plan, their history and
  their access. Losing accommodation is not a consequence of refusing to be profiled; the presentation
  reverts to the default and says so plainly.
* **Prior decisions are marked, not silently kept.** Each decision record computed under the profile is
  stamped `consent_withdrawn_at`. The parameter values derived from the profile are removed at the end
  of the audit retention; what remains is the timestamp, the codes and the fact that a recommendation was
  given — enough for a dispute, not enough to reconstruct the profile.
* **No re-approach.** Declining or withdrawing does not trigger a prompt to reconsider. Asking again in a
  week is coercion with extra steps.

---

## 6. What the learner is told — the text rules

Easy-read, read aloud, one idea per screen, "tell me more" at each step (`ADR-001` §3.1). Four questions
the flow must answer before the toggle:

1. **What will you learn about me?** — "how much text and help works best for you here."
2. **What will you do with it?** — "choose how the next question looks. Nothing else."
3. **What happens if I say no?** — "you keep everything; the app just uses its usual settings."
4. **How do I stop?** — "press stop. It stops straight away, and you don't have to say why."

Constraints on that text: no numeric uncertainty (no intervals, no percentages — `NOTES.md`, uncertainty
display for lay readers); no words from a diagnostic vocabulary; and the comprehension check confirms
understanding without becoming a test the learner can fail their way out of the app.

**The sentence that carries the ethics is question 3.** Its answer must be true, which is why §4 and §5
constrain what the engine may do with a decline.

---

## 7. Prohibited uses — contract level, not etiquette

With a recorded grant, the profile may be used **only** to select presentation parameters for that
learner in this app. It may not be:

* shown to staff as a label, a level, or a "support need";
* used to determine eligibility for support, funding, placement, or admission;
* exported, sold, or included in a report about an individual;
* compared against another learner, or aggregated into a ranking;
* reused to train any model outside the tenant's explicit, revocable opt-in;
* retained after withdrawal beyond the audit minimum in §5.

`PRIVACY.md` §9 enumerates the wider refusals; this list is the subset that a grant does **not** unlock.

---

## 8. Rights, mapped to mechanism

| Right | How it works here |
|---|---|
| Access | the raw events and the derived profile, in a readable form, through the controller |
| Rectification | correct the observations; the profile is derived, so it recomputes. A probability is not corrected by editing the probability |
| Erasure | delete the events; the derived state goes with them |
| Portability | **raw events only.** The inferences are ours and exporting them invites them being treated as fact |
| Restriction | freeze serving for that learner without deleting anything |
| Objection | withdraw the grant (§5) |

---

## 9. What must exist before M3.5 ships

Not a wish list — a gate. The profile is not buildable until these exist and are tested:

1. a `consents` table, RLS-forced, append-only, with the fields in §3;
2. `consent_withheld` reachable from `decide` and covered by a test that fails if the read is removed;
3. a test proving **no parameter value from the profile appears in a response when the grant is absent**
   — not just that the recommendation is absent;
4. versioned easy-read texts stored with the record, so a grant can be shown against the words shown;
5. the supporter scope, as a nominee with a recorded limit, never a substitute decision-maker;
6. an audit trail of grants, reconfirmations and withdrawals, readable by the controller and by us.

Until (1)–(3) exist, `ADR-001` is a design and not a commitment, and the DPIA's row 1 residual risk is
unmitigated.
