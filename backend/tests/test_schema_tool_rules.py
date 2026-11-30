"""Unit and fixture tests for JSON schema and tool error rule validators (KAN-43)."""

from __future__ import annotations

import json
from pathlib import Path

from app.detection import (
    QualitySignal,
    ValidatorRegistry,
    default_registry,
    evaluate_span,
    register_schema_and_tool_rules,
    validate_json_schema,
    validate_tool_error,
)
from app.detection.taxonomy import FailureCategory, FailureFamily

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "rca"


def _build_isolated_registry() -> ValidatorRegistry:
    registry = ValidatorRegistry()
    return register_schema_and_tool_rules(registry)


def test_default_registry_has_schema_and_tool_rules_registered() -> None:
    llm_names = [name for name, _ in default_registry.get_validators("llm")]
    transform_names = [name for name, _ in default_registry.get_validators("transform")]
    tool_names = [name for name, _ in default_registry.get_validators("tool")]

    assert "json_schema_validity" in llm_names
    assert "json_schema_validity" in transform_names
    assert "tool_error" in tool_names


def test_json_schema_rule_passes_valid_llm_and_transform_spans() -> None:
    schema = {
        "type": "object",
        "required": ["amount_usd", "currency"],
        "properties": {
            "amount_usd": {"type": "number"},
            "currency": {"type": "string"},
        },
    }

    llm_span = {
        "id": "span-llm-ok",
        "span_type": "llm",
        "output": {"amount_usd": 1250.0, "currency": "USD"},
        "output_schema": schema,
    }
    transform_span = {
        "id": "span-transform-ok",
        "span_type": "transform",
        "output": json.dumps({"amount_usd": 42, "currency": "USD"}),
        "attributes": {"expect_json": True, "output_schema": schema},
    }

    assert validate_json_schema(llm_span) is None
    assert validate_json_schema(transform_span) is None


def test_json_schema_rule_detects_type_mismatch_and_malformed_json() -> None:
    registry = _build_isolated_registry()

    bad_type_span = {
        "id": "span-llm-bad-type",
        "span_type": "llm",
        "output": {"amount_usd": "1,250.00 USD"},
        "output_schema": {
            "type": "object",
            "required": ["amount_usd"],
            "properties": {"amount_usd": {"type": "number"}},
        },
    }
    signals = evaluate_span(bad_type_span, registry=registry)
    assert len(signals) == 1
    signal = signals[0]
    assert isinstance(signal, QualitySignal)
    assert signal.passed is False
    assert signal.failure_family == FailureFamily.PIPELINE
    assert signal.failure_category == FailureCategory.SCHEMA_FAILURE
    assert signal.evidence_ids == ["span-llm-bad-type"]
    assert signal.details["field"] == "output.amount_usd"

    malformed_json_span = {
        "id": "span-transform-bad-json",
        "span_type": "transform",
        "output": '{"amount_usd": 100, ',
        "attributes": {"expect_json": True},
    }
    json_err = validate_json_schema(malformed_json_span)
    assert json_err is not None
    assert json_err.passed is False
    assert json_err.failure_family == FailureFamily.PIPELINE
    assert json_err.failure_category == FailureCategory.SCHEMA_FAILURE
    assert json_err.evidence_ids == ["span-transform-bad-json"]


def test_doc_03_schema_violation_fixture_extraction_vs_classification() -> None:
    fixture_path = FIXTURES_DIR / "doc-03-schema-violation.json"
    fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
    spans_by_id = {span["id"]: span for span in fixture["spans"]}

    expected_extraction_schema = {
        "type": "object",
        "required": ["fields"],
        "properties": {
            "fields": {
                "type": "object",
                "required": ["amount_usd"],
                "properties": {
                    "amount_usd": {"type": "number"},
                },
            }
        },
    }

    extraction_span = dict(spans_by_id["e385d1266c26626b"])
    extraction_span["span_type"] = extraction_span["type"]
    extraction_span["output_schema"] = expected_extraction_schema

    registry = _build_isolated_registry()
    extraction_signals = evaluate_span(extraction_span, registry=registry)

    assert len(extraction_signals) == 1
    violation = extraction_signals[0]
    assert violation.passed is False
    assert violation.failure_family == FailureFamily.PIPELINE
    assert violation.failure_category == FailureCategory.SCHEMA_FAILURE
    assert violation.evidence_ids == ["e385d1266c26626b"]
    assert violation.details["field"] == "output.fields.amount_usd"

    # Healthy downstream classification span with no schema violations should not fail
    classify_span = dict(spans_by_id["8993ac085e57cef4"])
    classify_span["span_type"] = classify_span["type"]
    classify_signals = evaluate_span(classify_span, registry=registry)
    assert classify_signals == []


def test_tool_error_rule_passes_healthy_and_classifies_failures() -> None:
    registry = _build_isolated_registry()

    healthy_tool = {
        "id": "span-tool-ok",
        "span_type": "tool",
        "status": "ok",
        "output": {"rows_returned": 3},
    }
    assert validate_tool_error(healthy_tool) is None
    assert evaluate_span(healthy_tool, registry=registry) == []

    exec_failure_tool = {
        "id": "span-tool-exec-fail",
        "span_type": "tool",
        "status": "error",
        "error_type": "TimeoutError",
        "error_message": "Database connection timed out after 30s",
    }
    exec_signals = evaluate_span(exec_failure_tool, registry=registry)
    assert len(exec_signals) == 1
    assert exec_signals[0].passed is False
    assert exec_signals[0].failure_family == FailureFamily.AGENT_TOOL
    assert exec_signals[0].failure_category == FailureCategory.TOOL_EXECUTION_FAILURE
    assert exec_signals[0].evidence_ids == ["span-tool-exec-fail"]

    arg_failure_tool = {
        "id": "span-tool-arg-fail",
        "span_type": "tool",
        "status": "error",
        "error_type": "ValueError",
        "error_message": "Invalid argument: missing required parameter 'invoice_id'",
    }
    arg_signals = evaluate_span(arg_failure_tool, registry=registry)
    assert len(arg_signals) == 1
    assert arg_signals[0].passed is False
    assert arg_signals[0].failure_family == FailureFamily.AGENT_TOOL
    assert arg_signals[0].failure_category == FailureCategory.TOOL_ARGUMENT_FAILURE
    assert arg_signals[0].evidence_ids == ["span-tool-arg-fail"]
