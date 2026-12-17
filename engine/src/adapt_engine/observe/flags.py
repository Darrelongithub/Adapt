"""Validity flags, evaluated at ingest and stored on the event.

MEASUREMENT §4 lists six flags, and two rules govern all of them: **never
imputed, never dropped**. A flagged event is still real data — it happened —
and the honest move is to record that we do not trust it for a particular
purpose, not to delete it or to invent a "clean" version.

| Flag | Rule | Reachable at M1? |
|---|---|---|
| `rapid_guess` | `latency_ms < 300` | yes |
| `straight_line` | 8+ identical **response digests** in a row on one skill | yes |
| `device_change` | device differs from that learner's previous event | yes |
| `assisted` | the host says help was present | yes, as a passthrough |
| `repeated_item` | the same learner has seen this item already | yes |
| `tab_hidden` | the host reports the document was not visible mid-trial | yes, declared |

`tab_hidden` became settable in 0018: the event allowlist carries an optional
`tab_hidden: bool`, so the flag is recorded when a host reports it and is
**absent** when the host says nothing. Absent is "not reported", never
"visible" — the distinction is what stops a missing field from becoming an
imputed clean trial (KNOWN_GAPS §2b).

The lookback is bounded on purpose: the last 16 stored events per learner, not
their whole history. A run of eight identical outcomes is a local pattern, and
scanning a learner's lifetime at ingest would make ingest cost grow with tenure.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Connection

from adapt_engine.observe.schema import Event

#: Below this a response cannot be a genuine attempt on a non-trivial item.
RAPID_GUESS_MS = 300

#: Above this, an item is expected to be answered right most of the time, so a
#: fast answer is fluency rather than a guess (MEASUREMENT §4: "non-trivial item").
TRIVIAL_BAND_HIGH = 0.85

#: Eight identical *responses* in a row is a pattern, not a coincidence.
#:
#: `response` — the option the learner chose — not `correct`. A run of identical
#: correctness is what a learner on a roll produces, and flagging it made the
#: honesty machinery abstain on the learners who were progressing fastest
#: (MEASUREMENT §4, METRICS §1.3). Correctness is never a flag.
STRAIGHT_LINE_RUN = 8

#: How severe each flag is, published so a host can see what it is being asked to
#: fix (METRICS §1.3). Only `uninformative` flags gate serving: a `device_change`
#: is a context note, `assisted` is recorded as data (ADR-001), and
#: `undeterminable` is an admission, not an accusation.
SEVERITY: dict[str, str] = {
    "rapid_guess": "uninformative",
    "straight_line": "uninformative",
    # MEASUREMENT §4: "session marked reduced-validity" — a trial the learner
    # may not have been looking at is uninformative, like a rapid guess. Since
    # 0018 a host can report it with `tab_hidden: true`, and it gates serving
    # through the same 0.30 share as the other uninformative flags.
    "tab_hidden": "uninformative",
    "device_change": "context",
    "undeterminable": "context",
    "assisted": "scoring",
    "repeated_item": "scoring",
}

#: The flags that mean "this answer may not be the learner's".
UNINFORMATIVE_FLAGS: tuple[str, ...] = tuple(
    name for name, severity in SEVERITY.items() if severity == "uninformative"
)

#: How much history the flag rules may read, per learner.
LOOKBACK_EVENTS = 16

#: How many timed trials in one modality make a personal baseline. Fewer than
#: this and the absolute threshold is used, because two samples are a mood.
MIN_BASELINE_EVENTS = 3

#: A latency below this fraction of the learner's own median in the same
#: modality is fast *for them*. Switch and screen-reader users have baselines
#: where 300 ms is an ordinary answer, so the absolute rule alone would flag
#: them for answering normally.
RELATIVE_RAPID_FRACTION = 0.5

#: And never below this: a personal baseline of 60 ms would otherwise make 40 ms
#: the bar, which is measuring the harness rather than the learner.
RAPID_FLOOR_MS = 100

#: How far back `repeated_item` looks. A month is long enough to catch a
#: repeated item inside a course unit and short enough to stay cheap.
REPEAT_WINDOW = timedelta(days=30)


@dataclass(frozen=True)
class History:
    """What the flags need to know about one learner's recent past."""

    last_correct: bool | None = None
    last_skill: str | None = None
    last_device: str | None = None
    last_modality: str | None = None
    #: Median latency per `input_modality` over the bounded lookback, when there
    #: are at least `MIN_BASELINE_EVENTS` timed trials in that modality.
    latency_baselines: Mapping[str | None, float] = field(default_factory=dict)
    #: Trailing run of identical *response digests*, most recent last.
    run_length: int = 0
    run_digest: bytes | None = None
    seen_items: frozenset[str] = frozenset()


def load_history(
    conn: Connection,
    learners: Sequence[str],
    items: Sequence[str],
    *,
    now: datetime,
) -> dict[str, History]:
    """The last events and recent items for the learners and items in a batch.

    Two queries, not two per event: a bounded tail per learner, and one item
    lookup restricted to the items this batch mentions. A batch of 500 events
    costs the same as a batch of 1, and neither query's cost grows with the
    learner's history — both are index probes.
    """
    if not learners:
        return {}

    # LATERAL, not a window function over the whole history: `row_number()`
    # partitioned by learner still *scans* every event that learner has, which
    # at 400k events per connection turned a 500-event batch into a full table
    # sort (the load test found it: 752 µs/event). A lateral `ORDER BY ts DESC
    # LIMIT 16` is an index scan of sixteen rows per learner, which is the cost
    # the design always claimed.
    #
    # The tie-break is total: `ts` alone ties whenever a client sends a batch
    # with one timestamp (our own fixtures do), and `id` is a random uuid, so
    # ordering by it alone made the tail — and therefore the run length —
    # different from tenant to tenant for identical input. `created_at` (server
    # ingest time) then `seq` (client order within a batch) then `id` resolves
    # ties reproducibly; the sort is still bounded by one learner's rows because
    # the lateral has already filtered to that learner.
    tail = conn.execute(
        text(
            """
            SELECT e.learner_id, e.skill, e.response_digest, e.device,
                   e.input_modality, e.latency_ms, e.ts, e.id
              FROM unnest(CAST(:learners AS text[])) AS l(learner_id)
              CROSS JOIN LATERAL (
                    SELECT learner_id, skill, response_digest, device,
                           input_modality, latency_ms, ts, id, created_at, seq
                      FROM learning_events
                     WHERE learner_id = l.learner_id
                     ORDER BY ts DESC, created_at DESC, seq DESC NULLS LAST, id DESC
                     LIMIT :limit
              ) e
             ORDER BY e.learner_id, e.ts, e.created_at, e.seq, e.id
            """
        ),
        {"learners": list(learners), "limit": LOOKBACK_EVENTS},
    ).all()

    per_learner: dict[str, list[Any]] = {}
    for row in tail:
        per_learner.setdefault(row.learner_id, []).append(row)

    history: dict[str, History] = {}
    for learner_id, rows in per_learner.items():
        last = rows[-1]
        run_digest = last.response_digest
        run_length = 0
        for row in reversed(rows):
            # A missing response breaks the run: "no answer recorded" is not the
            # same value as another missing answer, and treating it as one would
            # flag every host that does not send responses.
            if run_digest is None or row.response_digest != run_digest:
                break
            if row.skill != last.skill:
                break
            run_length += 1
        history[learner_id] = History(
            last_skill=last.skill,
            last_device=last.device,
            last_modality=last.input_modality,
            run_length=run_length,
            run_digest=run_digest,
            latency_baselines=_baselines(rows),
        )

    wanted = sorted(set(items))
    seen_rows = conn.execute(
        text(
            """
            SELECT DISTINCT learner_id, item_id
              FROM learning_events
             WHERE learner_id = ANY(:learners)
               AND item_id = ANY(:items)
               AND ts >= :since
            """
        ),
        {"learners": list(learners), "items": wanted, "since": now - REPEAT_WINDOW},
    ).all()
    seen: dict[str, set[str]] = {}
    for row in seen_rows:
        seen.setdefault(row.learner_id, set()).add(row.item_id)
    for learner_id, found in seen.items():
        base = history.get(learner_id, History())
        history[learner_id] = History(
            last_skill=base.last_skill,
            last_device=base.last_device,
            last_modality=base.last_modality,
            run_length=base.run_length,
            run_digest=base.run_digest,
            latency_baselines=base.latency_baselines,
            seen_items=frozenset(found),
        )
    return history


def _baselines(rows: Sequence[Any]) -> dict[str | None, float]:
    """Median latency per modality, within this learner only.

    Scoped within-user *and* within-modality on purpose: pooling across learners
    makes a slow population the reference for a fast one, and pooling across
    modalities makes a keyboard the reference for a switch.
    """
    samples: dict[str | None, list[float]] = {}
    for row in rows:
        if row.latency_ms is None:
            continue
        samples.setdefault(row.input_modality, []).append(float(row.latency_ms))
    medians: dict[str | None, float] = {}
    for modality, values in samples.items():
        if len(values) < MIN_BASELINE_EVENTS:
            continue
        ordered = sorted(values)
        middle = len(ordered) // 2
        median = (
            ordered[middle] if len(ordered) % 2 else (ordered[middle - 1] + ordered[middle]) / 2
        )
        medians[modality] = median
    return medians


def _rapid_threshold(event: Event, previous: History) -> float:
    """The threshold below which a *wrong* answer on this event is a guess.

    Bounded on both sides: never above the absolute 300 ms (a learner who takes
    four seconds on everything is not accused of guessing at one), never below
    100 ms (a 60 ms baseline would make the bar a property of the harness). With
    no baseline for this modality, the absolute rule stands.
    """
    median = previous.latency_baselines.get(event.input_modality)
    if median is None:
        return float(RAPID_GUESS_MS)
    return min(
        float(RAPID_GUESS_MS),
        max(float(RAPID_FLOOR_MS), median * RELATIVE_RAPID_FRACTION),
    )


def _is_trivial(difficulty_band: str | None) -> bool:
    """ "0.55-0.75" style band: true when even its low end is nearly certain."""
    if difficulty_band is None:
        return False
    high = difficulty_band.split("-")[-1]
    try:
        return float(high) >= TRIVIAL_BAND_HIGH
    except ValueError:
        return False


def apply_flags(events: Sequence[Event], history: dict[str, History]) -> list[tuple[str, ...]]:
    """One flag tuple per event, in batch order.

    Within a batch the running state advances, so eight identical outcomes
    split across two batches are still caught by the second one — the batch is
    a transport unit, not a unit of meaning.
    """
    state: dict[str, History] = dict(history)
    seen_in_batch: dict[str, set[str]] = {}
    out: list[tuple[str, ...]] = []

    for event in events:
        previous = state.get(event.learner_id, History())
        flags: list[str] = []

        # A fast *correct* answer is fluency, and a fast answer on an item
        # everyone gets right is the item's fault. Correctness is used here only
        # to exonerate — never to accuse — so a strong, quick learner is not
        # turned into a data-quality abstention.
        if (
            event.latency_ms is not None
            and event.latency_ms < _rapid_threshold(event, previous)
            and not event.correct
            and not _is_trivial(event.difficulty_band)
        ):
            flags.append("rapid_guess")

        if event.assisted:
            flags.append("assisted")

        # A declared loss of visibility is uninformative, not an accusation:
        # the trial is stored and the decision gate decides what to do with it.
        if event.tab_hidden:
            flags.append("tab_hidden")

        if (
            previous.last_device is not None
            and event.device is not None
            and event.device != previous.last_device
        ):
            flags.append("device_change")

        # A change of input modality is context, never a penalty: an assistive
        # user switching to a switch mid-session is not producing worse data.
        if (
            previous.last_modality is not None
            and event.input_modality is not None
            and event.input_modality != previous.last_modality
        ) and "device_change" not in flags:
            flags.append("device_change")

        seen = seen_in_batch.setdefault(event.learner_id, set())
        if event.item_id in previous.seen_items or event.item_id in seen:
            flags.append("repeated_item")
        seen.add(event.item_id)

        # Straight-lining is a property of the *response*, and when there is no
        # response it is undeterminable — never inferred from correctness.
        digest = event.response_digest
        run_length = 0
        if digest is None:
            flags.append("undeterminable")
        else:
            run_length = 1
            if (
                previous.run_digest is not None
                and previous.last_skill == event.skill
                and previous.run_digest == digest
            ):
                run_length = previous.run_length + 1
            if run_length >= STRAIGHT_LINE_RUN:
                flags.append("straight_line")

        out.append(tuple(flags))
        baselines = dict(previous.latency_baselines)
        state[event.learner_id] = History(
            last_skill=event.skill,
            last_device=event.device if event.device is not None else previous.last_device,
            last_modality=(
                event.input_modality if event.input_modality is not None else previous.last_modality
            ),
            run_length=run_length,
            run_digest=digest,
            latency_baselines=baselines,
            seen_items=previous.seen_items | frozenset({event.item_id}),
        )
    return out
