"""The API document describes its request bodies, and they match the code.

`POST /v1/observe` and `POST /v1/decide` read the raw bytes — a replay has to
hash exactly what arrived — so FastAPI cannot infer a body. Before 0018 the
document therefore showed neither route taking one, and an SDK generator had
nothing to generate from (KNOWN_GAPS §31).

Two properties are asserted, and the second is the one that keeps this honest:

1. the `$ref` in each operation resolves to a schema in `components`;
2. the documented event fields are **exactly** the allowlist that
   `parse_event` enforces. A field added to one and not the other fails here.
"""

from __future__ import annotations

from typing import Any

import pytest

from adapt_engine.main import create_app
from adapt_engine.observe.schema import ALLOWED_FIELDS, ObserveBatchIn, ObserveEventIn
from tests.conftest import make_settings


@pytest.fixture(scope="module")
def document() -> dict[str, Any]:
    app = create_app(
        make_settings(),
        db_check=lambda: True,
        redis_check=lambda: True,
        start_background=False,
    )
    return app.openapi()


def _schema(document: dict[str, Any], ref: str) -> dict[str, Any]:
    prefix = "#/components/schemas/"
    assert ref.startswith(prefix), ref
    name = ref[len(prefix) :]
    schemas = document["components"]["schemas"]
    assert name in schemas, f"{name} is referenced but not published"
    return schemas[name]


@pytest.mark.parametrize(
    ("path", "schema_name"),
    [
        ("/v1/observe", "ObserveBatchIn"),
        ("/v1/decide", "DecideRequestIn"),
    ],
)
def test_the_operation_declares_a_resolvable_request_body(
    document: dict[str, Any], path: str, schema_name: str
) -> None:
    operation = document["paths"][path]["post"]
    body = operation["requestBody"]
    assert body["required"] is True
    media = body["content"]["application/json"]["schema"]
    assert media == {"$ref": f"#/components/schemas/{schema_name}"}
    assert _schema(document, media["$ref"])["type"] == "object"


def test_the_documented_event_fields_are_the_enforced_allowlist() -> None:
    """The one drift that matters: the doc promising a field the API refuses."""
    assert set(ObserveEventIn.model_fields) == set(ALLOWED_FIELDS)


def test_the_documented_required_fields_are_the_required_ones() -> None:
    required = {name for name, field in ObserveEventIn.model_fields.items() if field.is_required()}
    assert required == {"learner_id", "skill", "item_id", "correct", "ts"}


def test_the_batch_maximum_is_the_served_maximum() -> None:
    events = ObserveBatchIn.model_fields["events"]
    maximum = next(
        (item.max_length for item in events.metadata if hasattr(item, "max_length")), None
    )
    assert maximum == 500


def test_tab_hidden_is_documented_as_optional_and_not_as_visible() -> None:
    field = ObserveEventIn.model_fields["tab_hidden"]
    assert not field.is_required()
    assert "never 'visible'" in (field.description or "")
