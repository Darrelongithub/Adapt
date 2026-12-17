"""Assistive input: switch, symbol board, or a partner operating the device.

`assisted` is set from the modality rather than trusted as a separate flag: a
`partner_assisted` event that does not say it was assisted is a contradiction,
and resolving it in the learner's favour (recorded as assisted) is the honest
choice. Nothing here scores the learner lower; ADR-001's whole point is that the
support is context, not a penalty.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from adapt_engine.adapters.base import Adapted, _parse
from adapt_engine.observe.schema import EventInvalid

ASSISTIVE_MODALITIES = frozenset({"switch", "symbol", "partner_assisted"})


@dataclass(frozen=True)
class AssistiveAdapter:
    adapter_id: str = "assistive.v1"
    modality: str | None = "switch"

    def adapt(self, raw: dict[str, Any], *, index: int, now: datetime) -> Adapted:
        modality = raw.get("input_modality") or self.modality
        if modality not in ASSISTIVE_MODALITIES:
            raise EventInvalid(
                index,
                "input_modality",
                "assistive.v1 accepts switch, symbol or partner_assisted",
            )
        body = {**raw, "input_modality": modality}
        if modality == "partner_assisted":
            body["assisted"] = True
        return Adapted(event=_parse(body, index=index, now=now), adapter_id=self.adapter_id)


__all__ = ["ASSISTIVE_MODALITIES", "AssistiveAdapter"]
