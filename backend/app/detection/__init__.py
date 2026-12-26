"""Failure Forensics detection package."""

from app.detection.rules import (
    QualitySignal,
    SpanValidator,
    ValidatorRegistry,
    default_registry,
    evaluate_span,
)
from app.detection.taxonomy import FailureCategory, FailureFamily

__all__ = [
    "FailureCategory",
    "FailureFamily",
    "QualitySignal",
    "SpanValidator",
    "ValidatorRegistry",
    "default_registry",
    "evaluate_span",
]
