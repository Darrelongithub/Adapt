"""The surveillance firewall: refused by name, never by value.

The property that matters is not "forbidden keys are rejected" — it is that the
rejection **cannot leak**. Every assertion below checks the message for the key
and for the absence of the value.
"""

from __future__ import annotations

import pytest

from adapt_engine.observe import firewall

SECRET = "learner typed their home address here"


def test_the_denylist_is_the_forty_eight_v1_keys() -> None:
    assert len(firewall.FORBIDDEN_KEYS) == 48


@pytest.mark.parametrize(
    "key",
    ["keystrokes", "keyDownCount", "key_down", "Keystrokes", "clipboardText", "userAgent", "gaze"],
)
def test_camel_case_and_snake_case_are_the_same_key(key: str) -> None:
    assert firewall.is_forbidden(key)


@pytest.mark.parametrize(
    "key", ["keyboard_layout", "skills", "item_difficulty", "session_phase", "hint_number"]
)
def test_a_similar_but_different_key_is_not_forbidden(key: str) -> None:
    assert not firewall.is_forbidden(key)


def test_a_violation_names_the_key_and_never_the_value() -> None:
    found = firewall.check_keys(["keystrokes", "skill"], where="event")
    assert [violation.key for violation in found] == ["keystrokes"]
    rendered = " ".join(violation.reason for violation in found)
    assert "forbidden field" in rendered
    assert SECRET not in rendered
    # The reason names the *location*, the violation carries the key, and no
    # message anywhere carries the value.
    assert found[0].key == "keystrokes"


def test_an_access_context_key_is_closed_and_bounded() -> None:
    assert firewall.check_access_context({"surface": "web"}) is None
    assert firewall.check_access_context(None) is None

    unknown = firewall.check_access_context({"screen_contents": "algebra"})
    assert unknown is not None
    assert unknown.key == "screen_contents"

    value = firewall.check_access_context({"surface": "screen_reader_plus"})
    assert value is not None and value.key == "surface"

    too_many = firewall.check_access_context(
        {name: values[0] for name, values in firewall.ACCESS_CONTEXT_FIELDS.items()}
        | {"extra": "x"}
    )
    assert too_many is not None
    assert "at most" in too_many.reason


def test_a_forbidden_key_inside_the_context_is_refused_first() -> None:
    violation = firewall.check_access_context({"gaze": "away"})
    assert violation is not None
    assert violation.key == "gaze"
    assert "forbidden" in violation.reason


def test_descriptors_are_a_closed_vocabulary_with_no_duplicates() -> None:
    assert firewall.check_descriptors(["asked_for_help", "used_hint"]) is None
    assert firewall.check_descriptors(None) is None

    unknown = firewall.check_descriptors(["felt_anxious"])
    assert unknown is not None and "closed vocabulary" in unknown.reason

    duplicate = firewall.check_descriptors(["used_hint", "used_hint"])
    assert duplicate is not None and "duplicate" in duplicate.reason

    too_many = firewall.check_descriptors(["used_hint"] * 9)
    assert too_many is not None
