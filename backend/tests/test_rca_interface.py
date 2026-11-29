"""Validation in the RCA input types (KAN-45)."""

from datetime import UTC, datetime, timedelta

import pytest

from app.forensics.rca import (
    DetectorType,
    RcaFlag,
    RcaSignal,
    RcaSpan,
    RcaTrace,
    Verdict,
)

T0 = datetime(2026, 11, 28, tzinfo=UTC)


def span(span_id: str, parent: str | None = "root") -> RcaSpan:
    return RcaSpan(span_id, parent, f"rag.{span_id}", "custom", "ok", T0, T0)


def signal(span_id: str | None) -> RcaSignal:
    return RcaSignal("sig", span_id, DetectorType.RULE, "check", Verdict.PASS, 0.9)


def test_valid_trace_is_accepted_and_spans_are_found_by_id() -> None:
    trace = RcaTrace(
        "t1",
        "root",
        (span("root", None), span("a")),
        signals=(signal("a"), signal(None)),
        flags=(RcaFlag("f1", None, "bad"),),
    )

    assert trace.span("a").component_key == "rag.a"
    with pytest.raises(KeyError):
        trace.span("missing")


def test_duplicate_span_ids_are_rejected() -> None:
    with pytest.raises(ValueError, match="span IDs must be unique"):
        RcaTrace("t1", "root", (span("root", None), span("root")))


def test_root_must_be_one_of_the_spans() -> None:
    with pytest.raises(ValueError, match="root_span_id 'gone'"):
        RcaTrace("t1", "gone", (span("root", None),))


def test_signals_must_name_known_spans() -> None:
    with pytest.raises(ValueError, match="RcaSignal names unknown span 'ghost'"):
        RcaTrace("t1", "root", (span("root", None),), signals=(signal("ghost"),))


def test_flags_must_name_known_spans() -> None:
    with pytest.raises(ValueError, match="RcaFlag names unknown span 'ghost'"):
        RcaTrace(
            "t1", "root", (span("root", None),), flags=(RcaFlag("f", "ghost", "x"),)
        )


def test_input_types_are_immutable() -> None:
    item = span("a")
    with pytest.raises(AttributeError):
        item.status = "error"  # type: ignore[misc]


def test_span_carries_the_fields_the_graph_builder_reads() -> None:
    item = RcaSpan("a", "root", "rag.a", "llm", "ok", T0, T0 + timedelta(seconds=1))

    assert (item.span_id, item.parent_span_id) == ("a", "root")
    assert item.started_at < item.ended_at
