"""Sequenced input: a session — or a batch — that has an order.

The value of this adapter is the identity it insists on. `(session_id, seq)` is
what makes a re-sent event a duplicate instead of a second trial, so an adapter
for ordered input refuses an event that cannot be deduplicated: storing it would
be trading a measurable number for an unmeasurable one.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from adapt_engine.adapters.base import Adapted, _parse, require_str
from adapt_engine.observe.schema import EventInvalid


@dataclass(frozen=True)
class SequenceAdapter:
    adapter_id: str = "sequence.v1"
    modality: str | None = None

    def adapt(self, raw: dict[str, Any], *, index: int, now: datetime) -> Adapted:
        session_id = require_str(raw, "session_id", index=index, hi=64)
        seq = raw.get("seq")
        if not isinstance(seq, int) or isinstance(seq, bool) or seq < 0:
            raise EventInvalid(index, "seq", "sequence.v1 requires a non-negative integer seq")
        return Adapted(
            event=_parse({**raw, "session_id": session_id}, index=index, now=now),
            adapter_id=self.adapter_id,
        )


__all__ = ["SequenceAdapter"]
