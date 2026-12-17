"""Input adapters: one normaliser per way a learner can answer.

The engine's storage shape is one event, whatever produced it. An adapter's job
is to turn one host's idea of an answer — a structured click, an ordered
sequence, a switch press, a sentence typed in frustration — into that shape
**without** carrying anything the shape does not have a place for.

Two rules every adapter keeps:

* **It is pure.** No clock, no database, no network. `adapt` takes the raw dict
  and the request's `now`, and returns an `Event` or raises `EventInvalid`. That
  is what lets the same code run in a route, in a replay and in a test.
* **It drops rather than stores.** When an input carries more than the event can
  hold — a typed sentence, a paragraph of explanation — the extra is replaced by
  a digest and a length in `adapt()` and never reaches the caller's dict. The
  value is not remembered in an `Adapted` object either, because a debugger that
  prints the result should not print the learner's words.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from adapt_engine.observe.schema import Event, EventInvalid, parse_event


@dataclass(frozen=True)
class Adapted:
    """One normalised event, plus the names of what the adapter did not keep."""

    event: Event
    adapter_id: str
    #: Field *names* dropped from the input. Never values — a dropped field is
    #: frequently the one nobody should log.
    dropped: tuple[str, ...] = ()


class InputAdapter(Protocol):
    """A named normaliser for one family of inputs.

    Read-only properties rather than attributes: every adapter is a frozen
    dataclass, and a mutable attribute would let a caller change the id a stored
    event already carries.
    """

    @property
    def adapter_id(self) -> str: ...

    @property
    def modality(self) -> str | None: ...

    def adapt(
        self, raw: dict[str, Any], *, index: int, now: datetime
    ) -> Adapted:  # pragma: no cover - protocol
        ...


class UnknownAdapter(ValueError):
    """The host named an adapter the engine does not have."""

    def __init__(self, adapter_id: str) -> None:
        super().__init__(f"unknown adapter {adapter_id!r}")
        self.adapter_id = adapter_id


def _parse(raw: dict[str, Any], *, index: int, now: datetime) -> Event:
    return parse_event(raw, index=index, now=now)


def require_str(raw: dict[str, Any], name: str, *, index: int, hi: int) -> str:
    value = raw.get(name)
    if not isinstance(value, str) or not value:
        raise EventInvalid(index, name, "must be a non-empty string")
    if len(value) > hi:
        raise EventInvalid(index, name, f"must be at most {hi} characters")
    return value
