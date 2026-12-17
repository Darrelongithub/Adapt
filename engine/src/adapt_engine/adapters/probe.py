"""Probe and reflection input: behaviour that is stored and never scored.

These are the event types the mastery fold must ignore — a confidence report is
evidence about the learner's judgement, a strategy switch is a behaviour, and a
stop is a session fact. The adapter marks them `unscored` unless the host has
already said otherwise, so a mislabelled report cannot become a trial.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from adapt_engine.adapters.base import Adapted, _parse
from adapt_engine.observe.schema import SCORED_EVENT_TYPES, EventInvalid

REFLECTION_EVENT_TYPES = frozenset({"confidence_report", "strategy_switch", "stop_or_break"})


@dataclass(frozen=True)
class ProbeAdapter:
    adapter_id: str = "probe.v1"
    modality: str | None = None

    def adapt(self, raw: dict[str, Any], *, index: int, now: datetime) -> Adapted:
        event_type = raw.get("event_type")
        if event_type not in REFLECTION_EVENT_TYPES:
            raise EventInvalid(
                index,
                "event_type",
                "probe.v1 accepts confidence_report, strategy_switch or stop_or_break",
            )
        if event_type in SCORED_EVENT_TYPES:  # pragma: no cover - disjoint by construction
            raise EventInvalid(index, "event_type", "a probe is never scored")
        body = {**raw}
        body.setdefault("outcome_kind", "unscored")
        return Adapted(event=_parse(body, index=index, now=now), adapter_id=self.adapter_id)


__all__ = ["REFLECTION_EVENT_TYPES", "ProbeAdapter"]
