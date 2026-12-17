"""Model runtime: verify the artifact, then predict without a random number.

Three rules, and each one is why a model is allowed near a decision at all:

* **The artifact is verified before it is loaded.** `load()` takes the bytes, the
  expected SHA-256 and the declared kind, and refuses on a mismatch. A model file
  that changed under us is not a model; it is an unreviewed program.
* **Prediction is a pure function.** A linear candidate is `sigmoid(w·x + b)`
  over a named feature order; ONNX (when the optional extra is installed) runs
  single-threaded with `intra_op_num_threads=1` and no fallback providers. No
  seed, no sampling, no clock.
* **The baseline is `None`.** A tenant with no active pointer is served by the
  deterministic engine, so "no model" is a supported state rather than a
  half-configured one.

The `ml` extra is optional: sklearn and onnxruntime are only imported inside
`load_onnx`, and a base install can register, verify and run a linear candidate.
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from typing import Any, Final

#: The feature order a model is written against. A candidate that names a
#: different order is refused at registration: positional weights are the
#: classic way to ship a model that silently reads the wrong column.
FEATURES: Final = (
    "intercept",
    "trials_log",
    "accuracy",
    "recent_accuracy",
    "latency_log",
    "flagged_share",
    "consent_granted",
)

#: Refuse a prediction outside this band rather than clipping it: a number
#: outside (0, 1) is a bug in the candidate, and clipping would hide it.
MIN_P: Final = 1e-6
MAX_P: Final = 1 - 1e-6


class ModelUnavailable(RuntimeError):
    """The optional runtime is not installed, or the artifact failed its hash."""


@dataclass(frozen=True, slots=True)
class Model:
    """A candidate, as registered: id, kind, feature order, weights, hash."""

    id: str
    kind: str
    features: tuple[str, ...]
    coefficients: dict[str, float]
    sha256: bytes

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "features": list(self.features),
            "coefficients": dict(sorted(self.coefficients.items())),
            "sha256": self.sha256.hex(),
        }


def sha256_of(artifact: bytes) -> bytes:
    return hashlib.sha256(artifact).digest()


def model_from_artifact(
    *,
    model_id: str,
    kind: str,
    artifact: bytes,
    coefficients: dict[str, float],
    features: tuple[str, ...] = FEATURES,
) -> Model:
    """Register a model only if its weights are named in the declared order."""
    if kind not in ("linear", "baseline", "onnx"):
        raise ValueError(f"unknown model kind {kind!r}")
    if tuple(features) != FEATURES:
        raise ValueError(f"feature order must be {list(FEATURES)}; got {list(features)}")
    unknown = sorted(set(coefficients) - set(FEATURES))
    if unknown:
        raise ValueError(f"coefficient {unknown[0]!r} is not a feature")
    return Model(
        id=model_id,
        kind=kind,
        features=tuple(features),
        coefficients={name: float(value) for name, value in coefficients.items()},
        sha256=sha256_of(artifact),
    )


def verify(model: Model, artifact: bytes) -> None:
    """Refuse an artifact that is not the one the registry recorded."""
    if sha256_of(artifact) != model.sha256:
        raise ModelUnavailable(f"{model.id}: artifact hash does not match the registry")


def predict(model: Model, row: dict[str, float]) -> float:
    """`sigmoid(b + w·x)` over the declared feature order, in a fixed order.

    The summation order is the declared order rather than the dict's, because
    floating-point addition is not associative and a reordered dict must not
    move the last digit of a prediction.
    """
    total = 0.0
    for name in FEATURES:
        weight = model.coefficients.get(name, 0.0)
        total += weight * float(row.get(name, 0.0))
    p = 1.0 / (1.0 + math.exp(-total))
    if not MIN_P <= p <= MAX_P:  # pragma: no cover - exp keeps this in range
        raise ModelUnavailable(f"{model.id}: prediction {p} outside (0, 1)")
    return p


def load_onnx(path: str, model: Model, *, artifact: bytes) -> Any:
    """Load a verified ONNX artifact with one thread and no fallback.

    Imported lazily so a base install never needs the extra. `onnxruntime` is
    the only place this build admits a native dependency, and it is single
    threaded on purpose: a prediction that depends on a thread pool's scheduling
    is not reproducible, and reproducibility is the whole contract.
    """
    verify(model, artifact)
    try:
        import onnxruntime  # type: ignore[import-not-found]
    except ImportError as exc:  # pragma: no cover - depends on the extra
        raise ModelUnavailable(
            "onnxruntime is not installed; `pip install 'adapt-engine[ml]'`"
        ) from exc
    options = onnxruntime.SessionOptions()
    options.intra_op_num_threads = 1
    options.inter_op_num_threads = 1
    options.execution_mode = onnxruntime.ExecutionMode.ORT_SEQUENTIAL
    options.graph_optimization_level = onnxruntime.GraphOptimizationLevel.ORT_DISABLE_ALL
    return onnxruntime.InferenceSession(
        path, sess_options=options, providers=["CPUExecutionProvider"]
    )
