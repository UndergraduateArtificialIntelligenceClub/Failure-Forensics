"""Building evidence refs (KAN-68).

One group of tests per source type, then the rules every ref follows: IDs,
excerpts, validation and immutability.
"""

from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest

from app.evidence.encoding import EvidenceError, content_hash
from app.evidence.refs import (
    EXCERPT_LIMIT,
    EvidenceFactory,
    EvidenceRef,
    SignalRecord,
    SourceType,
    make_excerpt,
    metadata_base,
)

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
TRACE = "trace-1"


def factory(job: str | None = "job-1") -> EvidenceFactory:
    return EvidenceFactory(TRACE, analysis_job_id=job, clock=lambda: NOW)


RETRIEVAL = {
    "documents": [
        {"doc_id": "kb_monthly", "rank": 1, "score": 0.91, "text": "Monthly: 14 days."},
        {"doc_id": "kb_annual", "rank": 2, "score": 0.89, "text": "Annual: 30 days."},
    ]
}
SIGNAL = SignalRecord(
    signal_id="sig-1",
    span_id="reranker",
    detector_type="rule",
    check_name="relevant_doc_rank_drop",
    verdict="fail",
    confidence=0.85,
    score=0.0,
    failure_family="RETRIEVAL",
    failure_category="RERANKING_FAILURE",
    details={"doc_id": "kb_annual", "rank_before": 2, "rank_after": 8},
)


# ----------------------------------------------------------- span payloads


def test_span_output_points_into_the_output_payload() -> None:
    ref = factory().span_output("gen", {"answer": "14 days"}, "/answer")

    assert ref.source_type is SourceType.SPAN_OUTPUT
    assert ref.span_id == "gen"
    assert ref.signal_id is None
    assert ref.field_path == "/answer"
    assert ref.content_hash == content_hash("14 days")
    assert ref.excerpt_or_summary == "14 days"
    assert ref.trace_id == TRACE
    assert ref.analysis_job_id == "job-1"
    assert ref.created_at == NOW


def test_span_input_can_cite_the_whole_payload() -> None:
    payload = {"query": "refund window", "top_k": 10}

    ref = factory().span_input("retriever", payload)

    assert ref.source_type is SourceType.SPAN_INPUT
    assert ref.field_path == ""
    assert ref.content_hash == content_hash(payload)


def test_object_ref_is_kept_for_payloads_in_object_storage() -> None:
    ref = factory().span_output(
        "gen", {"answer": "x"}, "/answer", object_ref="s3://ff/payloads/gen.json"
    )

    assert ref.object_ref == "s3://ff/payloads/gen.json"


# --------------------------------------------------------------- documents


def test_document_points_at_one_retrieved_document() -> None:
    ref = factory().document("retriever", RETRIEVAL, "/documents/1")

    assert ref.source_type is SourceType.DOCUMENT
    assert ref.content_hash == content_hash(RETRIEVAL["documents"][1])
    assert ref.excerpt_or_summary == "kb_annual (rank 2): Annual: 30 days."


def test_document_without_text_falls_back_to_json_excerpt() -> None:
    ref = factory().document("r", {"docs": [{"doc_id": "d1"}]}, "/docs/0")

    assert ref.excerpt_or_summary == '{"doc_id": "d1"}'


def test_document_ref_must_select_a_document() -> None:
    with pytest.raises(EvidenceError, match="one document"):
        factory().document("retriever", RETRIEVAL, "")


# ----------------------------------------------------------- tool responses


def test_tool_response_points_into_a_tool_output() -> None:
    output = {"tool": "calculator", "result": 15000}

    ref = factory().tool_response("tool", output, "/result")

    assert ref.source_type is SourceType.TOOL_RESPONSE
    assert ref.content_hash == content_hash(15000)
    assert ref.excerpt_or_summary == "15000"


# ----------------------------------------------------------------- signals


def test_quality_signal_cites_the_verdict_fields() -> None:
    ref = factory().quality_signal(SIGNAL)

    assert ref.source_type is SourceType.QUALITY_SIGNAL
    assert ref.signal_id == "sig-1"
    assert ref.span_id == "reranker"
    assert ref.field_path == ""
    assert ref.content_hash == content_hash(SIGNAL.verdict_view())
    assert ref.excerpt_or_summary == (
        "relevant_doc_rank_drop: fail (score 0, confidence 0.85)"
    )


def test_verdict_view_holds_exactly_the_model_fields() -> None:
    assert SIGNAL.verdict_view() == {
        "detector_type": "rule",
        "check_name": "relevant_doc_rank_drop",
        "verdict": "fail",
        "score": 0.0,
        "confidence": 0.85,
        "failure_family": "RETRIEVAL",
        "failure_category": "RERANKING_FAILURE",
    }


def test_quality_signal_excerpt_leaves_out_a_missing_score() -> None:
    ref = factory().quality_signal(replace(SIGNAL, score=None))

    assert ref.excerpt_or_summary == "relevant_doc_rank_drop: fail (confidence 0.85)"


def test_trace_level_signal_has_no_span() -> None:
    ref = factory().quality_signal(replace(SIGNAL, span_id=None))

    assert ref.span_id is None


def test_enum_verdicts_hash_like_their_string_values() -> None:
    from enum import StrEnum

    class Verdict(StrEnum):
        FAIL = "fail"

    with_enum = factory().quality_signal(replace(SIGNAL, verdict=Verdict.FAIL))

    assert with_enum.content_hash == factory().quality_signal(SIGNAL).content_hash


def test_rule_result_points_into_the_signal_details() -> None:
    ref = factory().rule_result(SIGNAL, "/rank_after")

    assert ref.source_type is SourceType.RULE_RESULT
    assert ref.signal_id == "sig-1"
    assert ref.content_hash == content_hash(8)
    assert ref.excerpt_or_summary == "relevant_doc_rank_drop: 8"


def test_rule_result_can_cite_all_details() -> None:
    ref = factory().rule_result(SIGNAL)

    assert ref.content_hash == content_hash(dict(SIGNAL.details))


# ---------------------------------------------------------------- metadata


SPAN_ROW: dict[str, Any] = {
    "id": "ctx",
    "model_name": None,
    "component_version": "ctx-v1",
    "attributes": {"top_k": 5},
    "input": {"huge": "payload"},
    "output": {"huge": "payload"},
}


def test_metadata_points_at_a_span_field() -> None:
    ref = factory().metadata("ctx", SPAN_ROW, "/attributes/top_k")

    assert ref.source_type is SourceType.METADATA
    assert ref.content_hash == content_hash(5)
    assert ref.excerpt_or_summary == "5"


def test_metadata_base_leaves_out_the_payloads() -> None:
    assert metadata_base(SPAN_ROW) == {
        "id": "ctx",
        "model_name": None,
        "component_version": "ctx-v1",
        "attributes": {"top_k": 5},
    }
    with pytest.raises(EvidenceError, match="no key 'input'"):
        factory().metadata("ctx", SPAN_ROW, "/input")


def test_trace_level_metadata_has_no_span() -> None:
    ref = factory().metadata(None, {"pipeline_version": "rag-v3"}, "/pipeline_version")

    assert ref.span_id is None
    assert ref.excerpt_or_summary == "rag-v3"


# ------------------------------------------------- refusing to point at nothing


@pytest.mark.parametrize(
    "build",
    [
        lambda f: f.span_output("gen", {"answer": "x"}, "/missing"),
        lambda f: f.span_input("gen", [1, 2], "/5"),
        lambda f: f.document("r", RETRIEVAL, "/documents/9"),
        lambda f: f.tool_response("t", {"result": 1}, "/result/deeper"),
        lambda f: f.rule_result(SIGNAL, "/rank_now"),
        lambda f: f.metadata("ctx", SPAN_ROW, "/attributes/top_p"),
        lambda f: f.span_output("gen", {"answer": "x"}, "answer"),
    ],
    ids=["key", "index", "document", "scalar", "detail", "metadata", "no slash"],
)
def test_a_pointer_that_names_nothing_is_refused(build: Any) -> None:
    with pytest.raises(EvidenceError):
        build(factory())


def test_values_that_are_not_json_are_refused() -> None:
    with pytest.raises(EvidenceError, match="datetime"):
        factory().span_output("gen", {"at": NOW}, "/at")


# --------------------------------------------------------------------- IDs


def test_ids_are_stable_for_the_same_evidence_in_the_same_job() -> None:
    first = factory().span_output("gen", {"answer": "x"}, "/answer")
    again = factory().span_output("gen", {"answer": "x"}, "/answer")

    assert first.id == again.id
    assert first.id.startswith("ev_")
    assert len(first.id) == len("ev_") + 20


@pytest.mark.parametrize(
    "other",
    [
        lambda: factory(job="job-2").span_output("gen", {"answer": "x"}, "/answer"),
        lambda: factory().span_output("gen", {"answer": "y"}, "/answer"),
        lambda: factory().span_output("gen2", {"answer": "x"}, "/answer"),
        lambda: factory().span_input("gen", {"answer": "x"}, "/answer"),
        lambda: factory().span_output("gen", {"answer": "x", "b": 1}, ""),
        lambda: EvidenceFactory("trace-2", analysis_job_id="job-1").span_output(
            "gen", {"answer": "x"}, "/answer"
        ),
        lambda: factory().span_output(
            "gen", {"answer": "x"}, "/answer", object_ref="s3://x"
        ),
    ],
    ids=["job", "value", "span", "source", "pointer", "trace", "object ref"],
)
def test_ids_change_when_anything_identifying_changes(other: Any) -> None:
    base = factory().span_output("gen", {"answer": "x"}, "/answer")

    assert other().id != base.id


def test_excerpt_wording_does_not_change_the_id() -> None:
    plain = factory().span_output("gen", {"answer": "x"}, "/answer")
    worded = factory().span_output("gen", {"answer": "x"}, "/answer", excerpt="hi")

    assert plain.id == worded.id
    assert worded.excerpt_or_summary == "hi"


# ---------------------------------------------------------------- excerpts


def test_excerpt_collapses_whitespace() -> None:
    assert make_excerpt("line one\n\n  line two\t end") == "line one line two end"


def test_long_excerpts_are_cut_with_an_ellipsis() -> None:
    text = make_excerpt("word " * 300)

    assert len(text) <= EXCERPT_LIMIT
    assert text.endswith("…")


def test_excerpt_at_the_limit_is_not_cut() -> None:
    assert make_excerpt("a" * EXCERPT_LIMIT) == "a" * EXCERPT_LIMIT


def test_empty_string_gets_a_visible_excerpt() -> None:
    ref = factory().span_output("gen", {"answer": ""}, "/answer")

    assert ref.excerpt_or_summary == '""'


def test_custom_excerpts_are_cut_too() -> None:
    ref = factory().span_output("gen", {"a": 1}, "/a", excerpt="x" * 900)

    assert len(ref.excerpt_or_summary) == EXCERPT_LIMIT


# -------------------------------------------------------------- validation


def valid() -> EvidenceRef:
    return factory().span_output("gen", {"answer": "x"}, "/answer")


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"id": ""}, "id must not be empty"),
        ({"trace_id": ""}, "trace_id must not be empty"),
        ({"span_id": None}, "span_output refs need a span_id"),
        ({"signal_id": "sig"}, "span_output refs can't have a signal_id"),
        (
            {"source_type": SourceType.QUALITY_SIGNAL},
            "quality_signal refs need a signal_id",
        ),
        ({"field_path": "answer"}, "not a JSON Pointer"),
        ({"excerpt_or_summary": ""}, "excerpt_or_summary must not be empty"),
        ({"excerpt_or_summary": "x" * 501}, "longer than 500"),
        ({"content_hash": "md5:abc"}, "not sha256"),
        ({"created_at": datetime(2026, 1, 1)}, "timezone-aware"),
    ],
)
def test_invalid_refs_are_rejected(changes: dict[str, Any], message: str) -> None:
    with pytest.raises(EvidenceError, match=message):
        replace(valid(), **changes)


def test_all_problems_are_reported_at_once() -> None:
    with pytest.raises(EvidenceError) as error:
        replace(valid(), trace_id="", content_hash="bad")

    assert "trace_id" in str(error.value)
    assert "content_hash" in str(error.value)


def test_refs_are_immutable() -> None:
    ref = valid()
    with pytest.raises(AttributeError):
        ref.content_hash = "sha256:" + "0" * 64  # type: ignore[misc]


def test_factory_needs_a_trace() -> None:
    with pytest.raises(EvidenceError, match="trace_id"):
        EvidenceFactory("")


def test_default_clock_is_timezone_aware() -> None:
    ref = EvidenceFactory(TRACE).span_output("gen", {"a": 1}, "/a")

    assert ref.created_at.tzinfo is not None
    assert ref.analysis_job_id is None


def test_to_dict_uses_the_model_field_names() -> None:
    data = valid().to_dict()

    assert list(data) == [
        "id",
        "trace_id",
        "span_id",
        "signal_id",
        "source_type",
        "object_ref",
        "field_path",
        "excerpt_or_summary",
        "content_hash",
        "analysis_job_id",
        "created_at",
    ]
    assert data["source_type"] == "span_output"
    assert data["created_at"] == "2026-11-28T12:00:00+00:00"
