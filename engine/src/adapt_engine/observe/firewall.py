"""The surveillance firewall: a denylist that names the key and never the value.

`observe/schema.py` is a positive allowlist — an unknown field is rejected by
name. That answers "what may I send?" but not "why was *this* refused?", and the
second question is the one a host asks when it has shipped `keystrokes` and
wants to know whether the value was stored. So a small, explicit set of
surveillance-shaped keys is refused with a message that names the **field** and
never echoes the payload. A refusal that quotes the clipboard is a leak with an
error code.

The key set is the 48 entries from v1's `learning/telemetry.py`, kept identical
because a host migrating from v1 should hit the same wall. Matching is on a
normalised key — lowercased, non-alphanumerics removed — so `keyDownCount`,
`key_down_count` and `Keystrokes` all normalise into the set, and a key that only
*starts* with a forbidden stem (`keyDownTimestamps`) is refused too when it is
long enough to be unambiguous.

This module is pure: no database, no clock, no logging of values.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

#: Every spelling of "watch the learner rather than the learning" we have seen.
FORBIDDEN_KEYS: frozenset[str] = frozenset(
    {
        "keystroke",
        "keystrokes",
        "keydown",
        "keyup",
        "keypress",
        "typing",
        "keys",
        "paste",
        "clipboard",
        "copy",
        "selection",
        "selectedtext",
        "mouse",
        "mousemove",
        "cursor",
        "pointer",
        "screenshot",
        "screen",
        "camera",
        "mic",
        "microphone",
        "webcam",
        "face",
        "gaze",
        "eyetracking",
        "focus",
        "focustext",
        "activewindow",
        "activesite",
        "browserhistory",
        "devtools",
        "battery",
        "deviceid",
        "hardware",
        "geolocation",
        "location",
        "ip",
        "timezoneoffset",
        "fingerprint",
        "ua",
        "useragent",
        "emulator",
        "rooted",
        "emotion",
        "sentiment",
        "attention",
        "engagement",
        "motivation",
    }
)

#: A key this long that begins with a forbidden stem is treated as that stem.
#: `keys` alone is forbidden; `keyboard_layout` is not, and must not become one.
STEM_MIN_LENGTH = 6

#: `access_context` is bounded in shape as well as size: five named keys, each a
#: short scalar. Anything else is rejected by name, so a host that invents a
#: field learns immediately instead of silently losing it.
ACCESS_CONTEXT_FIELDS: dict[str, tuple[str, ...]] = {
    "surface": ("web", "ios", "android", "desktop", "paper", "voice", "other"),
    "assistive_tech": ("none", "screen_reader", "switch", "magnifier", "captioning", "other"),
    "partner_present": ("yes", "no", "unknown"),
    "language": ("en", "sw", "fr", "pt", "ar", "hi", "other"),
    "time_pressure": ("none", "timed", "exam", "unknown"),
}

#: Max keys in a context object, and max characters in any value.
MAX_ACCESS_CONTEXT_KEYS = 5
MAX_ACCESS_CONTEXT_VALUE = 32

#: Descriptors are a closed set: eight at most, from this list, never free text.
ALLOWED_DESCRIPTORS: frozenset[str] = frozenset(
    {
        "asked_for_help",
        "reread_prompt",
        "changed_strategy",
        "skipped_item",
        "used_hint",
        "self_corrected",
        "gave_up",
        "answered_confidently",
        "requested_break",
        "partner_assisted",
        "used_manipulative",
        "verbalised_reasoning",
    }
)

MAX_DESCRIPTORS = 8


def normalise_key(key: object) -> str:
    """`keyDownCount` → `keydowncount`, `key_down` → `keydown`."""
    return "".join(char for char in str(key).lower() if char.isalnum())


def is_forbidden(key: object) -> bool:
    normalised = normalise_key(key)
    if normalised in FORBIDDEN_KEYS:
        return True
    return len(normalised) >= STEM_MIN_LENGTH and any(
        normalised.startswith(stem) for stem in FORBIDDEN_KEYS
    )


@dataclass(frozen=True)
class Violation:
    """One refused key. The `key` is safe to echo; the value never is."""

    key: str
    reason: str


def check_keys(keys: object, *, where: str) -> list[Violation]:
    """Every forbidden key in `keys`, in a stable order, never the values."""
    if not isinstance(keys, list | tuple | set | frozenset):
        return []
    found = [
        Violation(key=str(key), reason=f"forbidden field in {where}")
        for key in sorted({str(key) for key in keys if is_forbidden(key)})
    ]
    return found


def check_access_context(context: Any) -> Violation | None:
    """Validate the bounded context object; return the first violation.

    Unknown keys are refused rather than dropped: an ignored key is a host that
    believes it is reporting `partner_present` for a term and is not.
    """
    if context is None:
        return None
    if not isinstance(context, dict):
        return Violation(key="access_context", reason="must be an object")
    if len(context) > MAX_ACCESS_CONTEXT_KEYS:
        return Violation(
            key="access_context",
            reason=f"at most {MAX_ACCESS_CONTEXT_KEYS} keys",
        )
    for key in sorted(context):
        if is_forbidden(key):
            return Violation(key=str(key), reason="forbidden field in access_context")
        allowed = ACCESS_CONTEXT_FIELDS.get(str(key))
        if allowed is None:
            return Violation(key=str(key), reason="unknown field in access_context")
        value = context[key]
        if not isinstance(value, str) or len(value) > MAX_ACCESS_CONTEXT_VALUE:
            return Violation(key=str(key), reason="must be a short string")
        if value not in allowed:
            return Violation(key=str(key), reason="must be one of: " + ", ".join(allowed))
    return None


def check_descriptors(descriptors: Any) -> Violation | None:
    """Closed vocabulary, at most eight, no duplicates."""
    if descriptors is None:
        return None
    if not isinstance(descriptors, list | tuple):
        return Violation(key="descriptors", reason="must be a list")
    if len(descriptors) > MAX_DESCRIPTORS:
        return Violation(key="descriptors", reason=f"at most {MAX_DESCRIPTORS} entries")
    seen: set[str] = set()
    for entry in descriptors:
        if not isinstance(entry, str):
            return Violation(key="descriptors", reason="entries must be strings")
        if entry not in ALLOWED_DESCRIPTORS:
            return Violation(
                key="descriptors",
                reason=f"unknown descriptor {entry!r}; closed vocabulary",
            )
        if entry in seen:
            return Violation(key="descriptors", reason=f"duplicate descriptor {entry!r}")
        seen.add(entry)
    return None
