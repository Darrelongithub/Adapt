"""Structured input: a click, a tap, a typed answer. The M1 shape, named."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from adapt_engine.adapters.base import Adapted, _parse
from adapt_engine.observe.schema import MODALITIES, EventInvalid

POINTER_MODALITIES = frozenset({"touch", "keyboard", "mouse"})


@dataclass(frozen=True)
class StructuredAdapter:
    """A pointer or keyboard answer with an already-structured body."""

    adapter_id: str = "structured.v1"
    modality: str | None = "keyboard"

    def adapt(self, raw: dict[str, Any], *, index: int, now: datetime) -> Adapted:
        modality = raw.get("input_modality")
        if modality is None:
            raw = {**raw, "input_modality": self.modality}
        elif modality not in POINTER_MODALITIES:
            raise EventInvalid(
                index,
                "input_modality",
                "structured.v1 accepts touch, keyboard or mouse; use another adapter",
            )
        return Adapted(event=_parse(raw, index=index, now=now), adapter_id=self.adapter_id)


__all__ = ["MODALITIES", "POINTER_MODALITIES", "StructuredAdapter"]
