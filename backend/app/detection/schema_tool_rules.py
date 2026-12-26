"""Schema validity and tool error rule validators (KAN-43)."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from app.detection.rules import QualitySignal, ValidatorRegistry, default_registry
from app.detection.taxonomy import FailureCategory, FailureFamily

_NUMBER_TYPES = (int, float)


def _span_type(span: Mapping[str, Any]) -> str:
    raw = span.get("span_type") or span.get("type") or ""
    return str(raw).strip().lower()


def _evidence_ids(span: Mapping[str, Any]) -> list[str]:
    raw_ids = span.get("evidence_ids")
    if isinstance(raw_ids, list) and raw_ids:
        return [str(item) for item in raw_ids]
    for key in ("span_id", "id", "trace_id"):
        val = span.get(key)
        if val:
            return [str(val)]
    return ["unknown-span"]


def _matches_expected_type(value: Any, expected_type: str) -> bool:
    normalized = expected_type.strip().lower()
    if normalized in {"number", "float"}:
        return isinstance(value, _NUMBER_TYPES) and not isinstance(value, bool)
    if normalized in {"integer", "int"}:
        return isinstance(value, int) and not isinstance(value, bool)
    if normalized in {"string", "str"}:
        return isinstance(value, str)
    if normalized in {"boolean", "bool"}:
        return isinstance(value, bool)
    if normalized in {"object", "dict", "map"}:
        return isinstance(value, Mapping)
    if normalized in {"array", "list"}:
        return isinstance(value, list)
    return True


def _extract_schema_spec(span: Mapping[str, Any]) -> dict[str, Any] | None:
    attrs = span.get("attributes")
    attr_map = attrs if isinstance(attrs, Mapping) else {}
    for container in (span, attr_map):
        for key in ("output_schema", "expected_schema", "json_schema", "schema"):
            candidate = container.get(key)
            if isinstance(candidate, Mapping):
                return dict(candidate)
    return None


def _validate_value_against_schema(
    value: Any,
    schema: Mapping[str, Any],
    path: str = "output",
) -> list[dict[str, Any]]:
    violations: list[dict[str, Any]] = []

    expected_type = schema.get("type")
    if isinstance(expected_type, str) and not _matches_expected_type(
        value, expected_type
    ):
        violations.append(
            {
                "field": path,
                "expected_type": expected_type,
                "observed": value,
                "reason": f"Expected {expected_type} at '{path}', got {type(value).__name__}.",
            }
        )
        return violations

    if isinstance(value, Mapping):
        required_fields = schema.get("required")
        if isinstance(required_fields, list):
            for req in required_fields:
                req_str = str(req)
                if req_str not in value:
                    violations.append(
                        {
                            "field": f"{path}.{req_str}",
                            "expected_type": "present",
                            "observed": None,
                            "reason": f"Missing required field '{path}.{req_str}'.",
                        }
                    )

        properties = schema.get("properties")
        if isinstance(properties, Mapping):
            for prop_name, prop_schema in properties.items():
                prop_key = str(prop_name)
                if prop_key in value and isinstance(prop_schema, Mapping):
                    violations.extend(
                        _validate_value_against_schema(
                            value[prop_key],
                            prop_schema,
                            path=f"{path}.{prop_key}",
                        )
                    )

    return violations


def validate_json_schema(span: Mapping[str, Any]) -> QualitySignal | None:
    """Validate JSON / structured output schema on LLM and transform spans."""
    stype = _span_type(span)
    evidence = _evidence_ids(span)
    output = span.get("output")
    schema = _extract_schema_spec(span)

    # Support explicit JSON-string parsing checks when requested or output is a JSON string
    expect_json_str = bool(
        span.get("expect_json")
        or (
            isinstance(span.get("attributes"), Mapping)
            and span["attributes"].get("expect_json")
        )
    )

    parsed_output = output
    if isinstance(output, str):
        stripped = output.strip()
        looks_like_json = expect_json_str or stripped.startswith(("{", "["))
        if looks_like_json:
            try:
                parsed_output = json.loads(stripped)
            except json.JSONDecodeError as exc:
                return QualitySignal(
                    validator_name="json_schema_validity",
                    span_type=stype or "unknown",
                    passed=False,
                    evidence_ids=evidence,
                    failure_family=FailureFamily.PIPELINE,
                    failure_category=FailureCategory.SCHEMA_FAILURE,
                    message=f"Invalid JSON output: {exc.msg}",
                    details={
                        "field": "output",
                        "expected_type": "valid_json",
                        "observed": output[:200],
                        "error": exc.msg,
                    },
                )

    if schema is not None:
        violations = _validate_value_against_schema(parsed_output, schema)
        if violations:
            first = violations[0]
            return QualitySignal(
                validator_name="json_schema_validity",
                span_type=stype or "unknown",
                passed=False,
                evidence_ids=evidence,
                failure_family=FailureFamily.PIPELINE,
                failure_category=FailureCategory.SCHEMA_FAILURE,
                message=first["reason"],
                details={
                    "field": first["field"],
                    "expected_type": first["expected_type"],
                    "observed": first["observed"],
                    "violations": violations,
                },
            )

    return None


def validate_tool_error(span: Mapping[str, Any]) -> QualitySignal | None:
    """Detect tool argument and execution failures on tool spans."""
    stype = _span_type(span)
    evidence = _evidence_ids(span)

    status = str(span.get("status", "")).strip().lower()
    error_type = str(span.get("error_type") or "").strip()
    error_message = str(span.get("error_message") or "").strip()
    output = span.get("output")

    output_error = ""
    if isinstance(output, Mapping):
        raw_err = output.get("error")
        if isinstance(raw_err, str) and raw_err.strip():
            output_error = raw_err.strip()
        elif isinstance(raw_err, Mapping) and raw_err.get("message"):
            output_error = str(raw_err["message"]).strip()

    has_error = status in {"error", "failed", "failure"} or bool(
        error_type or error_message or output_error
    )
    if not has_error:
        return None

    combined_text = f"{error_type} {error_message} {output_error}".lower()
    is_arg_error = any(
        token in combined_text
        for token in (
            "argument",
            "arg",
            "parameter",
            "param",
            "missing required",
            "malformed input",
            "invalid input",
        )
    )

    category = (
        FailureCategory.TOOL_ARGUMENT_FAILURE
        if is_arg_error
        else FailureCategory.TOOL_EXECUTION_FAILURE
    )
    reason = (
        error_message or output_error or error_type or "Tool span reported an error."
    )

    return QualitySignal(
        validator_name="tool_error",
        span_type=stype or "tool",
        passed=False,
        evidence_ids=evidence,
        failure_family=FailureFamily.AGENT_TOOL,
        failure_category=category,
        message=reason,
        details={
            "status": status or "unknown",
            "error_type": error_type or None,
            "error_message": error_message or output_error or None,
        },
    )


def register_schema_and_tool_rules(
    registry: ValidatorRegistry = default_registry,
) -> ValidatorRegistry:
    """Register schema and tool validators on the target registry."""
    existing_schema = {name for name, _ in registry.get_validators("llm")}
    if "json_schema_validity" not in existing_schema:
        registry.register("llm", name="json_schema_validity")(validate_json_schema)

    existing_transform = {name for name, _ in registry.get_validators("transform")}
    if "json_schema_validity" not in existing_transform:
        registry.register("transform", name="json_schema_validity")(
            validate_json_schema
        )

    existing_tool = {name for name, _ in registry.get_validators("tool")}
    if "tool_error" not in existing_tool:
        registry.register("tool", name="tool_error")(validate_tool_error)

    return registry


register_schema_and_tool_rules(default_registry)
