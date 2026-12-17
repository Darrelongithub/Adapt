"""The documented request body for `POST /v1/decide`.

The route reads the raw bytes (a replay must hash exactly what arrived), so
FastAPI cannot infer a body from the signature. This model is the contract the
documentation and the SDK describe; `api/decide.py` is the contract the server
enforces. They are tested against each other rather than assumed to agree.
"""

from __future__ import annotations

from typing import Annotated

from pydantic import BaseModel, Field


class DecideRequestIn(BaseModel):
    """The two fields `decide` needs: who, and which skill."""

    learner_id: Annotated[
        str,
        Field(
            min_length=8,
            max_length=64,
            description="The host's pseudo-identifier for the learner (never an email or phone)",
        ),
    ]
    skill: Annotated[
        str,
        Field(
            min_length=1,
            max_length=64,
            pattern=r"^[A-Za-z][A-Za-z0-9_.-]*$",
            description="Skill identifier, e.g. `skill.fractions`",
        ),
    ]
