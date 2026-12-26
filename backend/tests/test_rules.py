"""Unit tests for KAN-42 rule validator framework and QualitySignal."""

from collections.abc import Mapping
from typing import Any

import pytest

from app.detection import (
    FailureCategory,
    FailureFamily,
    QualitySignal,
    ValidatorRegistry,
    evaluate_span,
)


def test_validators_registered_and_isolated_by_span_type() -> None:
    registry = ValidatorRegistry()

    @registry.register("llm")
    def llm_check(span: Mapping[str, Any]) -> QualitySignal:
        return QualitySignal(
            validator_name="llm_check",
            span_type="llm",
            passed=True,
            evidence_ids=[str(span["span_id"])],
            message="LLM span ok",
        )

    @registry.register("tool")
    def tool_check(span: Mapping[str, Any]) -> QualitySignal:
        return QualitySignal(
            validator_name="tool_check",
            span_type="tool",
            passed=True,
            evidence_ids=[str(span["span_id"])],
            message="Tool span ok",
        )

    llm_signals = evaluate_span(
        {"span_id": "sp-1", "span_type": "llm"}, registry=registry
    )
    assert len(llm_signals) == 1
    assert llm_signals[0].validator_name == "llm_check"
    assert llm_signals[0].evidence_ids == ["sp-1"]

    unregistered_signals = evaluate_span(
        {"span_id": "sp-2", "span_type": "retrieval"},
        registry=registry,
    )
    assert unregistered_signals == []


def test_crashing_validator_emits_evaluator_failure_signal() -> None:
    registry = ValidatorRegistry()

    @registry.register("transform")
    def buggy_validator(span: Mapping[str, Any]) -> QualitySignal:
        raise RuntimeError("boom during rule execution")

    signals = evaluate_span(
        {"span_id": "sp-crash-1", "span_type": "transform"},
        registry=registry,
    )

    assert len(signals) == 1
    signal = signals[0]
    assert signal.passed is False
    assert signal.failure_family == FailureFamily.PLATFORM
    assert signal.failure_category == FailureCategory.EVALUATOR_FAILURE
    assert signal.evidence_ids == ["sp-crash-1"]
    assert "boom during rule execution" in signal.message


def test_quality_signal_requires_evidence_ids() -> None:
    with pytest.raises(ValueError, match="evidence_id"):
        QualitySignal(
            validator_name="bad_rule",
            span_type="llm",
            passed=True,
            evidence_ids=[],
        )
