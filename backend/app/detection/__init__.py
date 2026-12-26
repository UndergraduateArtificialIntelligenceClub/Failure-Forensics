"""Failure Forensics detection package."""

from app.detection.rules import (
    QualitySignal,
    SpanValidator,
    ValidatorRegistry,
    default_registry,
    evaluate_span,
)
from app.detection.schema_tool_rules import (
    register_schema_and_tool_rules,
    validate_json_schema,
    validate_tool_error,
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
    "register_schema_and_tool_rules",
    "validate_json_schema",
    "validate_tool_error",
]
