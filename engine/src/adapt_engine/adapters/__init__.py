"""Input adapters: one normaliser per way a learner can answer (Layer 1)."""

from __future__ import annotations

from typing import Any

from adapt_engine.adapters.assistive import AssistiveAdapter
from adapt_engine.adapters.base import Adapted, InputAdapter, UnknownAdapter
from adapt_engine.adapters.probe import ProbeAdapter
from adapt_engine.adapters.sequence import SequenceAdapter
from adapt_engine.adapters.structured import StructuredAdapter
from adapt_engine.adapters.transient_semantic import TransientSemanticAdapter

#: The closed registry. A host names one of these; anything else is a 422 that
#: says which ids exist, because a typo should not look like a server error.
_STRUCTURED = StructuredAdapter()
_SEQUENCE = SequenceAdapter()
_ASSISTIVE = AssistiveAdapter()
_PROBE = ProbeAdapter()
_TRANSIENT = TransientSemanticAdapter()

ADAPTERS: dict[str, InputAdapter] = {
    _STRUCTURED.adapter_id: _STRUCTURED,
    _SEQUENCE.adapter_id: _SEQUENCE,
    _ASSISTIVE.adapter_id: _ASSISTIVE,
    _PROBE.adapter_id: _PROBE,
    _TRANSIENT.adapter_id: _TRANSIENT,
}

#: Which adapter to use when the host names none: the M1 shape.
DEFAULT_ADAPTER = "structured.v1"


def adapter_for(adapter_id: str | None) -> InputAdapter:
    key = adapter_id or DEFAULT_ADAPTER
    adapter = ADAPTERS.get(key)
    if adapter is None:
        raise UnknownAdapter(key)
    return adapter


def adapt_event(
    raw: dict[str, Any], *, index: int, now: Any, adapter_id: str | None = None
) -> Adapted:
    """Adapt one raw event, preferring the id carried on the event itself."""
    named = raw.get("adapter_id") or adapter_id
    return adapter_for(named).adapt(raw, index=index, now=now)


__all__ = [
    "ADAPTERS",
    "DEFAULT_ADAPTER",
    "Adapted",
    "AssistiveAdapter",
    "InputAdapter",
    "ProbeAdapter",
    "SequenceAdapter",
    "StructuredAdapter",
    "TransientSemanticAdapter",
    "UnknownAdapter",
    "adapt_event",
    "adapter_for",
]
