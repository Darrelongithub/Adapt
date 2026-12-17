"""Hypotheses: explanations that can be wrong, in language that cannot wound.

A hypothesis is the middle term between a pattern and a proposed change:

    observation → explanation (fallible, citable) → proposed change → learner's choice

Two things make it a hypothesis rather than a diagnosis: it names what would
**falsify** it, and its posterior moves with replications — a refutation is
evidence, not a failure to be quietly dropped.

`BANNED_PHRASES` is enforced twice: at construction (`check_language`, which
refuses to build a draft at all) and in the database
(`learner_hypotheses_no_trait_language`). The second is not redundancy for its own
sake — a console, a migration or a well-meaning script can bypass a service, and
trait language about a learner is the one thing this product must not be able to
say even by accident.

The Beta prior is sceptical on purpose (`1.5 / (1.5 + 3.5)` = 0.3): a detector's
first finding should not arrive as a confident claim.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Connection

#: Vocabulary that describes a person instead of a behaviour.
BANNED_PHRASES: tuple[str, ...] = (
    "lazy",
    "unmotivated",
    "low ability",
    "not smart",
    "adhd",
    "dyslexic",
    "learning disabled",
    "attention deficit",
    "gifted",
    "fixed mindset",
    "can't learn",
    "bad at",
    "visual learner",
    "auditory learner",
    "kinesthetic learner",
    "left-brained",
    "right-brained",
    "iq",
)

STATUSES: tuple[str, ...] = (
    "candidate",
    "active",
    "testing",
    "supported",
    "inconclusive",
    "refuted",
    "retired",
)

PRIOR_ALPHA = 1.5
PRIOR_BETA = 3.5
MIN_REPLICATIONS = 3


class BannedLanguage(ValueError):
    """A statement that describes the learner rather than the behaviour."""

    def __init__(self, phrases: list[str]) -> None:
        super().__init__("banned trait language: " + ", ".join(phrases))
        self.phrases = phrases


def check_language(*texts: str) -> list[str]:
    """Every banned phrase present, case-insensitive, in a stable order."""
    found: list[str] = []
    for phrase in BANNED_PHRASES:
        if any(phrase in text_value.lower() for text_value in texts):
            found.append(phrase)
    return found


def ensure_language(*texts: str) -> None:
    banned = check_language(*texts)
    if banned:
        raise BannedLanguage(banned)


@dataclass(frozen=True)
class Template:
    detector: str
    strategy: str
    statement: str
    mechanism: str
    falsification: str
    citations: tuple[str, ...]


TEMPLATES: dict[str, Template] = {
    "worked_example_need": Template(
        detector="worked_example_need",
        strategy="worked_example",
        statement=(
            "On {n} attempts with a worked method in view you scored about "
            "{value:.0%}, against {baseline:.0%} without it."
        ),
        mechanism=(
            "A worked example reduces the load of holding a procedure in mind while "
            "learning it, which is why it helps most before practice."
        ),
        falsification="Attempts without a worked method perform at least as well over the next 8.",
        citations=("worked_examples",),
    ),
    "hint_dependency": Template(
        detector="hint_dependency",
        strategy="fading_hints",
        statement=("Answers with a hint scored {value:.0%} against {baseline:.0%} without one."),
        mechanism="Hints can carry the step being practised, so accuracy with them can flatter.",
        falsification="Unaided accuracy rises to within 5 points of hinted accuracy.",
        citations=("retrieval_practice",),
    ),
    "prerequisite_gap": Template(
        detector="prerequisite_gap",
        strategy="prerequisite_review",
        statement=("Accuracy on {skill} is {value:.0%} while {prerequisites} is weak."),
        mechanism="A weak prerequisite makes a later skill look harder than it is.",
        falsification="Accuracy on the prerequisite improves and the later skill does not.",
        citations=("desirable_difficulty",),
    ),
    "retrieval_over_reread": Template(
        detector="retrieval_over_reread",
        strategy="retrieval_practice",
        statement=(
            "Revision attempts scored {value:.0%} against {baseline:.0%} on first attempts."
        ),
        mechanism="Recalling something changes the memory more than reading it again.",
        falsification="First attempts match revision accuracy over the next 8 trials.",
        citations=("retrieval_practice",),
    ),
    "slow_start": Template(
        detector="slow_start",
        strategy="warm_up",
        statement=(
            "The first answers of a session scored {value:.0%} against {baseline:.0%} later on."
        ),
        mechanism="A short warm-up can separate getting started from not knowing.",
        falsification="Starting accuracy matches later accuracy without a warm-up.",
        citations=("retrieval_practice",),
    ),
    "difficulty_misalignment": Template(
        detector="difficulty_misalignment",
        strategy="difficulty_tune",
        statement="Success is {value:.0%}, outside the 65-92% band that keeps practice useful.",
        mechanism="Too easy is fluency without learning; too hard is guessing.",
        falsification="Success stays inside the band for the next 16 attempts.",
        citations=("desirable_difficulty",),
    ),
}


def posterior(supports: int, refutes: int) -> float:
    """Beta-binomial posterior mean, sceptical prior."""
    return (PRIOR_ALPHA + supports) / (PRIOR_ALPHA + PRIOR_BETA + supports + refutes)


def next_status(*, supports: int, refutes: int, current: str = "active") -> str:
    """The lifecycle: candidate → active → testing → supported | refuted → retired."""
    if current == "retired":
        return "retired"
    total = supports + refutes
    if total < MIN_REPLICATIONS:
        return "testing" if current in ("active", "testing") else current
    mean = posterior(supports, refutes)
    if mean >= 0.7:
        return "supported"
    if mean <= 0.2:
        return "refuted"
    return "inconclusive"


@dataclass(frozen=True)
class Draft:
    detector: str
    strategy: str
    statement: str
    mechanism: str
    falsification: str
    citations: tuple[str, ...]
    confidence: float
    evidence: dict[str, Any]

    def as_dict(self) -> dict[str, Any]:
        return {
            "detector": self.detector,
            "strategy": self.strategy,
            "statement": self.statement,
            "mechanism": self.mechanism,
            "falsification": self.falsification,
            "citations": list(self.citations),
            "confidence": self.confidence,
            "evidence": self.evidence,
        }


def draft_from_observation(observation: Mapping[str, Any]) -> Draft | None:
    """Turn a detector's observation into a draft, or nothing.

    A detector with no template, or a rendered sentence containing banned
    language, produces **no** hypothesis. Silence is better than a sentence we
    would have to apologise for.
    """
    detector = str(observation.get("detector", ""))
    template = TEMPLATES.get(detector)
    if template is None:
        return None
    facts = observation.get("facts") or {}
    values: dict[str, Any] = {
        "value": float(observation.get("value", 0.0)),
        "baseline": float(observation.get("baseline", 0.0)),
        "n": int(observation.get("n", 0)),
        "skill": str(facts.get("skill", "this skill")),
        "prerequisites": ", ".join(
            str(item) for item in (facts.get("weak_prerequisites") or ["the prerequisite"])[:2]
        ),
    }
    statement = template.statement.format(**values)
    falsification = template.falsification
    if check_language(statement, falsification):
        return None
    strength = float(observation.get("strength", 0.0))
    confidence = round(min(0.85, 0.3 + 0.55 * strength), 3)
    return Draft(
        detector=template.detector,
        strategy=template.strategy,
        statement=statement,
        mechanism=template.mechanism,
        falsification=falsification,
        citations=template.citations,
        confidence=confidence,
        evidence={
            "dimension": observation.get("dimension"),
            "metric": observation.get("metric"),
            "n": values["n"],
            "evidence": observation.get("evidence", "early_signal"),
        },
    )


def record(
    conn: Connection,
    *,
    tenant_id: Any,
    learner_id: str,
    draft: Draft,
    now: datetime | None = None,
    status: str = "candidate",
) -> dict[str, Any]:
    """Store a draft; the service refuses trait language before the CHECK does."""
    ensure_language(draft.statement, draft.falsification)
    if status not in STATUSES:
        raise ValueError(f"unknown hypothesis status {status!r}")
    timestamp = now or datetime.now(UTC)
    row = conn.execute(
        text(
            """
            INSERT INTO learner_hypotheses
                (tenant_id, learner_id, detector, statement, mechanism,
                 falsification, strategy, status, confidence, evidence,
                 created_at, updated_at)
            VALUES
                (:tenant_id, :learner_id, :detector, :statement, :mechanism,
                 :falsification, :strategy, :status, :confidence,
                 CAST(:evidence AS jsonb), :now, :now)
            RETURNING id
            """
        ),
        {
            "tenant_id": tenant_id,
            "learner_id": learner_id,
            "detector": draft.detector,
            "statement": draft.statement,
            "mechanism": draft.mechanism,
            "falsification": draft.falsification,
            "strategy": draft.strategy,
            "status": status,
            "confidence": draft.confidence,
            "evidence": _json(draft.evidence),
            "now": timestamp,
        },
    ).scalar_one()
    return {"id": str(row), "status": status, "statement": draft.statement}


def _json(value: Any) -> str:
    import json

    return json.dumps(value, sort_keys=True, default=str)


def open_for(conn: Connection, *, tenant_id: Any, learner_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        text(
            """
            SELECT id, detector, statement, mechanism, falsification, strategy,
                   status, supports, refutes, confidence, evidence, updated_at
              FROM learner_hypotheses
             WHERE tenant_id = :tenant_id AND learner_id = :learner_id
             ORDER BY updated_at DESC, id DESC
            """
        ),
        {"tenant_id": tenant_id, "learner_id": learner_id},
    ).all()
    return [
        {
            "id": str(row.id),
            "detector": row.detector,
            "statement": row.statement,
            "mechanism": row.mechanism,
            "falsification": row.falsification,
            "strategy": row.strategy,
            "status": row.status,
            "supports": row.supports,
            "refutes": row.refutes,
            "confidence": round(float(row.confidence), 4),
            "posterior": round(posterior(row.supports, row.refutes), 4),
            "evidence": row.evidence,
            "updated_at": row.updated_at.isoformat(),
        }
        for row in rows
    ]


def confirm(
    conn: Connection, *, tenant_id: Any, hypothesis_id: str, supported: bool
) -> dict[str, Any]:
    """Record one replication and move the lifecycle."""
    row = conn.execute(
        text(
            "SELECT supports, refutes, status FROM learner_hypotheses"
            " WHERE tenant_id = :tenant_id AND id::text = :id"
        ),
        {"tenant_id": tenant_id, "id": hypothesis_id},
    ).one_or_none()
    if row is None:
        raise LookupError(hypothesis_id)
    supports = int(row.supports) + (1 if supported else 0)
    refutes = int(row.refutes) + (0 if supported else 1)
    status = next_status(supports=supports, refutes=refutes, current=str(row.status))
    conn.execute(
        text(
            "UPDATE learner_hypotheses SET supports = :s, refutes = :r, status = :status,"
            " confidence = :confidence, updated_at = now()"
            " WHERE tenant_id = :tenant_id AND id::text = :id"
        ),
        {
            "s": supports,
            "r": refutes,
            "status": status,
            "confidence": round(posterior(supports, refutes), 6),
            "tenant_id": tenant_id,
            "id": hypothesis_id,
        },
    )
    return {
        "id": hypothesis_id,
        "supports": supports,
        "refutes": refutes,
        "status": status,
        "posterior": round(posterior(supports, refutes), 4),
    }


__all__ = [
    "BANNED_PHRASES",
    "MIN_REPLICATIONS",
    "PRIOR_ALPHA",
    "PRIOR_BETA",
    "STATUSES",
    "TEMPLATES",
    "BannedLanguage",
    "Draft",
    "Template",
    "check_language",
    "confirm",
    "draft_from_observation",
    "ensure_language",
    "next_status",
    "open_for",
    "posterior",
    "record",
]
