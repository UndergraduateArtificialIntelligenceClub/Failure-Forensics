"""Storing evidence and looking it up by trace and span (KAN-68)."""

from datetime import UTC, datetime, timedelta

import pytest

from app.evidence.encoding import EvidenceError
from app.evidence.refs import EvidenceFactory, EvidenceRef, SignalRecord
from app.evidence.store import EvidenceStore, InMemoryEvidenceStore, verify

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
SIGNAL = SignalRecord(
    "sig-1", "a", "rule", "check", "fail", 0.9, details={"rank_after": 8}
)


def make(trace: str = "t1") -> EvidenceFactory:
    return EvidenceFactory(trace, analysis_job_id="job", clock=lambda: NOW)


@pytest.fixture
def refs() -> dict[str, EvidenceRef]:
    t1, t2 = make("t1"), make("t2")
    return {
        "a_out": t1.span_output("a", {"x": 1}, "/x"),
        "a_signal": t1.quality_signal(SIGNAL),
        "b_in": t1.span_input("b", {"y": 2}, "/y"),
        "trace_meta": t1.metadata(
            None, {"pipeline_version": "v3"}, "/pipeline_version"
        ),
        "other_trace": t2.span_output("a", {"x": 1}, "/x"),
    }


@pytest.fixture
def store(refs: dict[str, EvidenceRef]) -> InMemoryEvidenceStore:
    return InMemoryEvidenceStore(refs.values())


def test_store_satisfies_the_interface() -> None:
    store: EvidenceStore = InMemoryEvidenceStore()

    assert store.for_trace("none") == ()


def test_lookup_by_id(
    store: InMemoryEvidenceStore, refs: dict[str, EvidenceRef]
) -> None:
    for ref in refs.values():
        assert store.get(ref.id) is ref
    with pytest.raises(KeyError):
        store.get("ev_missing")


def test_lookup_by_trace_keeps_insertion_order(
    store: InMemoryEvidenceStore, refs: dict[str, EvidenceRef]
) -> None:
    assert store.for_trace("t1") == (
        refs["a_out"],
        refs["a_signal"],
        refs["b_in"],
        refs["trace_meta"],
    )
    assert store.for_trace("t2") == (refs["other_trace"],)
    assert store.for_trace("unknown") == ()


def test_lookup_by_span_includes_the_spans_signal_refs(
    store: InMemoryEvidenceStore, refs: dict[str, EvidenceRef]
) -> None:
    assert store.for_span("t1", "a") == (refs["a_out"], refs["a_signal"])
    assert store.for_span("t1", "b") == (refs["b_in"],)


def test_lookup_by_span_is_scoped_to_the_trace(
    store: InMemoryEvidenceStore, refs: dict[str, EvidenceRef]
) -> None:
    # Span "a" exists in both traces; each lookup sees only its own trace.
    assert store.for_span("t2", "a") == (refs["other_trace"],)
    assert store.for_span("t3", "a") == ()


def test_trace_level_refs_appear_by_trace_only(
    store: InMemoryEvidenceStore, refs: dict[str, EvidenceRef]
) -> None:
    assert refs["trace_meta"] in store.for_trace("t1")
    assert all(
        refs["trace_meta"] not in store.for_span("t1", span) for span in ("a", "b")
    )


def test_adding_the_same_evidence_again_is_a_no_op(
    store: InMemoryEvidenceStore, refs: dict[str, EvidenceRef]
) -> None:
    later = EvidenceFactory(
        "t1", analysis_job_id="job", clock=lambda: NOW + timedelta(hours=1)
    ).span_output("a", {"x": 1}, "/x")

    stored = store.add(later)

    assert later.id == refs["a_out"].id
    assert stored is refs["a_out"]  # the first copy, with its timestamp
    assert len(store) == 5
    assert store.for_span("t1", "a") == (refs["a_out"], refs["a_signal"])


def test_same_id_with_different_content_is_rejected(
    store: InMemoryEvidenceStore, refs: dict[str, EvidenceRef]
) -> None:
    from dataclasses import replace

    forged = replace(refs["a_out"], excerpt_or_summary="something else")

    with pytest.raises(EvidenceError, match="different content"):
        store.add(forged)


def test_add_all_returns_the_stored_refs(refs: dict[str, EvidenceRef]) -> None:
    store = InMemoryEvidenceStore()

    stored = store.add_all([refs["a_out"], refs["a_out"], refs["b_in"]])

    assert stored == (refs["a_out"], refs["a_out"], refs["b_in"])
    assert len(store) == 2
    assert refs["b_in"].id in store
    assert "ev_missing" not in store


# ------------------------------------------------------------------ verify


def test_verify_accepts_unchanged_data() -> None:
    output = {"documents": [{"doc_id": "d1", "rank": 8}]}
    ref = make().span_output("rr", output, "/documents/0/rank")

    assert verify(ref, output)
    assert verify(ref, {"documents": [{"rank": 8, "doc_id": "d1"}]})  # key order


@pytest.mark.parametrize(
    "changed",
    [
        {"documents": [{"doc_id": "d1", "rank": 7}]},
        {"documents": []},
        {"documents": [{"doc_id": "d1"}]},
        {},
        "not even an object",
    ],
    ids=["value", "list emptied", "key removed", "branch removed", "type changed"],
)
def test_verify_rejects_changed_or_missing_data(changed: object) -> None:
    ref = make().span_output(
        "rr", {"documents": [{"doc_id": "d1", "rank": 8}]}, "/documents/0/rank"
    )

    assert not verify(ref, changed)


def test_verify_signal_refs_against_the_same_base_they_were_built_from() -> None:
    quality = make().quality_signal(SIGNAL)
    rule = make().rule_result(SIGNAL, "/rank_after")

    assert verify(quality, SIGNAL.verdict_view())
    assert verify(rule, SIGNAL.details)
    assert not verify(rule, {"rank_after": 2})
