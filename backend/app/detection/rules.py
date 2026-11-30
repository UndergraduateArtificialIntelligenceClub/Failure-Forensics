"""Rule validator framework and QualitySignal interface (KAN-42)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from app.detection.taxonomy import FailureCategory, FailureFamily


@dataclass(frozen=True)
class QualitySignal:
    """Output emitted by a rule validator when evaluating an execution span."""

    validator_name: str
    span_type: str
    passed: bool
    evidence_ids: list[str]
    failure_family: FailureFamily | None = None
    failure_category: FailureCategory | None = None
    message: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.evidence_ids:
            raise ValueError("QualitySignal requires at least one evidence_id.")
        if not self.passed and self.failure_family is None:
            raise ValueError("Failing QualitySignal requires a failure_family.")


SpanValidator = Callable[
    [Mapping[str, Any]], QualitySignal | list[QualitySignal] | None
]


class ValidatorRegistry:
    """Registry mapping span types to deterministic rule validators."""

    def __init__(self) -> None:
        self._validators: dict[str, list[tuple[str, SpanValidator]]] = {}

    def register(
        self,
        span_type: str,
        name: str | None = None,
    ) -> Callable[[SpanValidator], SpanValidator]:
        normalized_type = span_type.strip().lower()
        if not normalized_type:
            raise ValueError("span_type must be a non-empty string.")

        def decorator(func: SpanValidator) -> SpanValidator:
            validator_name = name or func.__name__
            entries = self._validators.setdefault(normalized_type, [])
            if any(existing_name == validator_name for existing_name, _ in entries):
                raise ValueError(
                    f"Validator '{validator_name}' is already registered for span type '{normalized_type}'."
                )
            entries.append((validator_name, func))
            return func

        return decorator

    def get_validators(self, span_type: str) -> list[tuple[str, SpanValidator]]:
        return list(self._validators.get(span_type.strip().lower(), []))

    def registered_span_types(self) -> list[str]:
        return list(self._validators.keys())


default_registry = ValidatorRegistry()


def _extract_evidence_ids(span: Mapping[str, Any]) -> list[str]:
    raw_ids = span.get("evidence_ids")
    if isinstance(raw_ids, list) and raw_ids:
        return [str(item) for item in raw_ids]
    for fallback_key in ("span_id", "id", "trace_id"):
        val = span.get(fallback_key)
        if val:
            return [str(val)]
    return ["unknown-span"]


def evaluate_span(
    span: Mapping[str, Any],
    registry: ValidatorRegistry = default_registry,
) -> list[QualitySignal]:
    """Run all validators registered for `span["span_type"]` safely."""
    raw_span_type = str(span.get("span_type", "")).strip().lower()
    validators = registry.get_validators(raw_span_type)
    if not validators:
        return []

    signals: list[QualitySignal] = []
    evidence_ids = _extract_evidence_ids(span)

    for validator_name, validator_fn in validators:
        try:
            result = validator_fn(span)
        except Exception as exc:  # noqa: BLE001
            signals.append(
                QualitySignal(
                    validator_name=validator_name,
                    span_type=raw_span_type,
                    passed=False,
                    evidence_ids=evidence_ids,
                    failure_family=FailureFamily.PLATFORM,
                    failure_category=FailureCategory.EVALUATOR_FAILURE,
                    message=f"Validator '{validator_name}' raised {type(exc).__name__}: {exc}",
                    details={"error_type": type(exc).__name__, "error": str(exc)},
                )
            )
            continue

        if result is None:
            continue
        if isinstance(result, list):
            signals.extend(result)
        else:
            signals.append(result)

    return signals
