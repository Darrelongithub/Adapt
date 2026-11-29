# Numeric claims — every threshold a document states, against the constant that enforces it

Written in increment 11. The purpose is narrow: a threshold in prose is a promise,
and a promise that is not wired to the constant that enforces it drifts the first
time somebody tunes the constant. Each row below was checked by opening both files,
not by reading one and remembering the other.

**How to re-run this audit.** There are three kinds of row, and each has a one-liner:

```bash
# 1. a match: the constant, and the line that states it
grep -rn "EVIDENCE_FLOOR\s*[:=]" engine/src/adapt_engine      # the constant
grep -rn "8 trials\|eight trials" docs/v2 engine/DECISIONS.md  # the claim

# 2. a match with no normative claim (a "doc gap" below)
grep -rn "LOOKBACK_EVENTS\s*=" engine/src/adapt_engine         # the constant
grep -rn "sixteen\|16 events" docs/v2                          # no hits

# 3. a mismatch
grep -rn "identical outcomes\|identical response" engine/src/adapt_engine/observe/flags.py \
                                                  docs/v2/MEASUREMENT.md
```

## The table

Verdicts: **MATCH** (doc and code agree), **DOC GAP** (the code enforces a number
and the normative set does not state it — the constant is the only source),
**CONSISTENT** (doc states a range, code a point inside it), **MISMATCH** (they
disagree; reported, not edited).

| # | Claim as a document states it | Where the claim is | Constant | Where it is enforced | Verdict |
|---|---|---|---|---|---|
| 1 | "Evidence floor: 8 trials" — below it, abstain | `AGENT_M1.md:122`, `INTEGRATION.md:623`, `MEASUREMENT.md:64` | `EVIDENCE_FLOOR = 8` | `mastery/bkt.py:75`, used as `MIN_TRIALS` at `mastery/service.py:44` | **MATCH** |
| 2 | Interval **full width** (`high − low`) above **0.45** ⇒ `low_confidence` | `DECISIONS.md:949`; **docs/v2 states the reason, never the number** (`METRICS.md:60`) | `MAX_INTERVAL_WIDTH = 0.45` | `decide/constructs.py:64`, compared at `decide/service.py:306` | **MATCH / DOC GAP** |
| 3 | Validity-flag share above **0.30** ⇒ `data_quality` | `DECISIONS.md:949`, `DECISIONS.md:1050`; docs/v2 names the reason only (`METRICS.md:63`) | `MAX_FLAGGED_SHARE = 0.30` | `decide/constructs.py:68`, compared at `decide/service.py:286` | **MATCH / DOC GAP** |
| 3a | …the share is taken over the learner's **last 20 trials** | `DECISIONS.md:950`; **docs/v2 silent** | `QUALITY_SAMPLE = 20` | `decide/service.py:66`, used at `decide/service.py:232` | **MATCH / DOC GAP** |
| 4 | `rapid_guess`: response **< 300 ms** and incorrect and a non-trivial item | `MEASUREMENT.md:87` | `RAPID_GUESS_MS = 300`, compared with `<` | `observe/flags.py:40`, `observe/flags.py:234` | **MATCH** — all three conditions are in the `if` |
| 5 | "…and a **non-trivial** item" (trivial left undefined) | `MEASUREMENT.md:87` | `TRIVIAL_BAND_HIGH = 0.85` — a band whose high end is ≥ 0.85 is trivial | `observe/flags.py:44`, `observe/flags.py:202-210` | **DOC GAP** — the word is normative, the number is not published |
| 6 | `straight_line`: identical **responses** across **8+** consecutive items | `MEASUREMENT.md:89` | `STRAIGHT_LINE_RUN = 8`, counted on `response_digest`, same skill | `observe/flags.py:52`, `observe/flags.py:269` | **MATCH** |
| 7 | "8+ identical **outcomes** in a row on one skill" | `observe/flags.py:11` (the module's own table) | — the code counts identical *responses*, and deliberately not outcomes (`DECISIONS.md:1084`) | — | **MISMATCH** — one word in a code docstring contradicts `MEASUREMENT.md:89` and the code under it |
| 8 | `abstention_polling`: above **5×** the baseline | `METRICS.md:124`, `METRICS.md:129` | `POLLING_MULTIPLE = 5.0` | `metrics/service.py:48` | **MATCH** |
| 9 | …and at least **10 repeats** | `METRICS.md:129` | `POLLING_MIN_REPEATS = 10` | `metrics/service.py:52` | **MATCH** |
| 10 | The baseline is the **median** repeat ratio across connections with **at least 10 pairs** | `METRICS.md:126` | `POLLING_BASELINE_PAIRS = 10` | `metrics/service.py:55` | **MATCH** |
| 11 | The flag rules read the last **16** events per learner | `DECISIONS.md:740`; **docs/v2 silent** | `LOOKBACK_EVENTS = 16` | `observe/flags.py:79` | **MATCH / DOC GAP** |
| 12 | `next_item_difficulty` targets **70–85 %** success | `AGENT_M1.md:147` | `TARGET_SUCCESS = 0.78` | `decide/constructs.py:71`, reported at `decide/service.py:477` | **CONSISTENT** — 0.78 is inside the band; the API publishes `target_success: 0.78`, which is narrower than the doc |
| 13 | Intervals are **Wilson** intervals; the example shows `"mass": 0.95` | `MEASUREMENT.md:179` (the example), `AGENT_M1.md:181` ("Wilson intervals"); the confidence level is never stated as a requirement | `WILSON_Z = 1.959963984540054` | `metrics/service.py:45`, `metrics/service.py:85` | **DOC GAP** — the constant is the two-sided 95 % normal quantile, so the code is right and the requirement is implied by an example rather than stated |

## Findings, not edits

Four things are worth acting on later, and none of them is a change this
increment's diff should carry:

1. **Row 7 is a real contradiction** — `observe/flags.py`'s module table says
   "identical **outcomes**", while `MEASUREMENT.md` §4 and the code both say
   identical **responses**. The code is right (a learner who picks the same option
   eight times is flagged whether or not the answer is correct — that is the whole
   point of the fix in `DECISIONS.md` §21.3), so the docstring is the defect. It is
   a one-word change in a code file, which is why it is *not* in this diff: it is a
   code change, and this increment is housekeeping. **Reported.**
2. **Rows 2, 3, 3a, 5, 11 and 13 are thresholds the normative set does not
   publish.** An integrator reading `METRICS.md` learns that `low_confidence`
   exists and never learns the width; a reader of `MEASUREMENT.md` learns that
   rapid guesses need a "non-trivial item" and never learns what trivial means;
   and no `docs/v2` page says how many events the flag rules read (16) or how many
   trials the flag share is taken over (20). Those two numbers are different on
   purpose — the flag rules look at a learner's last 16 events *per learner*, the
   share is over the last 20 *for one skill* — and a reader cannot tell that from
   any normative page, only from `DECISIONS.md`. That is a documentation decision
   for the doc's owner, not something to patch here.
3. **Row 12 is a specificity difference, not a mismatch.** The doc gives a band and
   the API returns a point. Neither is wrong; the pair is worth stating so that the
   next tuning of `TARGET_SUCCESS` is not read as a contract change.

**What this audit does not cover:** product claims that are not thresholds (the
`x-rate-*` bucket sizes, the retry schedule in `INTEGRATION.md` §8, the credit
weights in `METERING.md`). They are candidate for the same treatment and are out of
scope for the minimum list this increment was given.
