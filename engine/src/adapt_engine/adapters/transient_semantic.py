"""Transient semantic input: read a sentence, keep a digest, forget the sentence.

This is the one adapter that handles free text, and it exists to make a promise
checkable: **the raw value never reaches Postgres, an audit row or a structured
log**. The conversion happens in memory, before the event is built; what leaves
is `response_digest = sha256(text)`, `response_length`, and zero or more
descriptors from a closed vocabulary.

No model is called and none is configured. Descriptors are derived by a small
deterministic keyword map, because an adapter that needs a network call cannot
be asserted byte-identical in a replay, and a semantic extractor whose output
varies per request is not a fact about the learner.

The consent it requires (`semantic_extract`) is checked by the ingest service,
which sees every event in the batch before anything is written. This module
cannot check it — it has no connection — so it is deliberately unable to be the
only gate.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

from adapt_engine.adapters.base import Adapted, _parse, require_str
from adapt_engine.observe import firewall
from adapt_engine.observe.schema import MAX_TRANSIENT_TEXT, EventInvalid

#: Deterministic, tiny, and intentionally dull. Each stem maps to one allowlisted
#: descriptor; a sentence matching nothing yields no descriptor rather than a
#: guess. Ordering is fixed so the output is stable.
KEYWORD_DESCRIPTORS: tuple[tuple[str, str], ...] = (
    ("help", "asked_for_help"),
    ("hint", "used_hint"),
    ("again", "reread_prompt"),
    ("skip", "skipped_item"),
    ("break", "requested_break"),
    ("give up", "gave_up"),
    ("gave up", "gave_up"),
    ("not sure", "answered_confidently"),
    ("sure", "answered_confidently"),
    ("another way", "changed_strategy"),
    ("different way", "changed_strategy"),
)


def descriptors_for(text: str) -> tuple[str, ...]:
    """Allowlisted descriptors implied by the text, in a fixed order."""
    lowered = text.casefold()
    found = {
        descriptor
        for stem, descriptor in KEYWORD_DESCRIPTORS
        if stem in lowered and descriptor in firewall.ALLOWED_DESCRIPTORS
    }
    return tuple(sorted(found))


def _closed(descriptors: Any, *, index: int) -> tuple[str, ...]:
    violation = firewall.check_descriptors(descriptors)
    if violation is not None:
        raise EventInvalid(index, violation.key, violation.reason)
    return tuple(str(entry) for entry in (descriptors or ()))


@dataclass(frozen=True)
class TransientSemanticAdapter:
    adapter_id: str = "transient_semantic.v1"
    modality: str | None = "keyboard"

    def adapt(self, raw: dict[str, Any], *, index: int, now: datetime) -> Adapted:
        text = require_str(raw, "response_text", index=index, hi=MAX_TRANSIENT_TEXT)
        declared = _closed(raw.get("descriptors"), index=index)
        derived = descriptors_for(text)
        descriptors = tuple(sorted(set(declared) | set(derived)))[: firewall.MAX_DESCRIPTORS]

        # The replacement dict is what `_parse` sees and all that survives this
        # function. `response_text` is not copied, not stored on `Adapted`, and
        # not included in any error message.
        body: dict[str, Any] = {
            key: value
            for key, value in raw.items()
            if key not in ("response_text", "descriptors", "response")
        }
        body.update(
            {
                "descriptors": list(descriptors),
                "extraction_source": "transient_semantic",
                "input_modality": raw.get("input_modality") or self.modality,
            }
        )
        # `parse_event` hashes a `response` field; there is none here, so the
        # digest of the text is attached after validation with `replace` — the
        # checker still sees every field it knows, and the raw text has already
        # gone out of scope.
        event = replace(
            _parse(body, index=index, now=now),
            response_digest=hashlib.sha256(text.encode("utf-8")).digest(),
            response_length=len(text),
        )
        return Adapted(
            event=event,
            adapter_id=self.adapter_id,
            dropped=("response_text",),
        )


__all__ = ["KEYWORD_DESCRIPTORS", "TransientSemanticAdapter", "descriptors_for"]
