"""Evidence built from the RCA fixtures (KAN-68).

The first test rebuilds the example refs of docs/design/evidence-model.md
(KAN-29) from fixture rag-01 and checks the hashes match the published ones,
so the code and the agreed model can't drift apart. The rest build refs for
every span payload and signal in every fixture.
"""

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from app.evidence.refs import EvidenceFactory, SignalRecord, SourceType, metadata_base
from app.evidence.store import InMemoryEvidenceStore, verify

ROOT = Path(__file__).resolve().parents[2]
FIXTURE_DIR = Path(__file__).parent / "fixtures" / "rca"
FIXTURE_PATHS = sorted(FIXTURE_DIR.glob("*.json"))
NOW = datetime(2026, 11, 12, 19, 0, 5, tzinfo=UTC)

# From the "One ref per source type" table in docs/design/evidence-model.md.
PUBLISHED_HASHES = {
    "ev_12": "sha256:c5cd40df94410d8125e5a2a9020ea46bae3301ed45696db007c46847a42994dc",
    "ev_13": "sha256:ccc4eaa8469a164257c1c29369d25164cf778190873e66035f5039030a2d3374",
    "ev_14": "sha256:b6b9b1af73db163a1c31974484d8652533238f5ba1c1764af2d4b28a062e72f1",
    "ev_15": "sha256:6efe50a2e5cfe857ccbb59a04e72e553f2b2b3e015806c6ee99e98504afcd4e2",
    "ev_16": "sha256:ef2d127de37b942baad06145e54b0c619a1f22327b2ebbcfbec78f5564afe39d",
    "ev_17": "sha256:59ef4b38899267c60877d68600e22d2b3cee4b2fd94d70df01babf7a941a64ae",
    "ev_18": "sha256:f01d63ff9702a40f213796047a5532bca74bba01b48b8f137fe71d442a1f13b6",
    "ev_19": "sha256:a1e545ac86daf1983915b49f5acf65a5c7939116aa6d26707d3b6260d5199dc3",
}


def load(path: Path) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return data


def signal_record(raw: dict[str, Any]) -> SignalRecord:
    return SignalRecord(
        signal_id=raw["id"],
        span_id=raw["span_id"],
        detector_type=raw["detector_type"],
        check_name=raw["check_name"],
        verdict=raw["verdict"],
        confidence=raw["confidence"],
        score=raw["score"],
        failure_family=raw["failure_family"],
        failure_category=raw["failure_category"],
        details=raw["details"],
    )


def test_published_examples_hash_the_same() -> None:
    fixture = load(FIXTURE_DIR / "rag-01-reranker-demotes-relevant-doc.json")
    spans = {s["component_key"]: s for s in fixture["spans"]}
    signals = {(s["span_id"], s["check_name"]): s for s in fixture["signals"]}
    rr, rt, cb, gen = (
        spans[k]
        for k in (
            "rag.reranker",
            "rag.retriever",
            "rag.context_builder",
            "rag.generator",
        )
    )
    make = EvidenceFactory(
        fixture["trace"]["id"], analysis_job_id="job_rag01_01", clock=lambda: NOW
    )

    built = {
        "ev_12": make.document(rt["id"], rt["output"], "/documents/1"),
        "ev_13": make.quality_signal(
            signal_record(signals[(rt["id"], "retrieval_relevance")])
        ),
        "ev_14": make.rule_result(
            signal_record(signals[(rr["id"], "relevant_doc_rank_drop")])
        ),
        "ev_15": make.span_output(cb["id"], cb["output"], "/context_doc_ids"),
        "ev_16": make.metadata(cb["id"], cb, "/attributes/top_k"),
        "ev_17": make.span_input(rr["id"], rr["input"], "/candidate_doc_ids/1"),
        "ev_18": make.span_output(rr["id"], rr["output"], "/documents/7"),
        "ev_19": make.span_output(gen["id"], gen["output"], "/answer"),
    }

    assert {k: ref.content_hash for k, ref in built.items()} == PUBLISHED_HASHES
    assert {ref.source_type for ref in built.values()} == set(SourceType) - {
        SourceType.TOOL_RESPONSE
    }
    page = (ROOT / "docs/design/evidence-model.md").read_text(encoding="utf-8")
    assert all(digest in page for digest in PUBLISHED_HASHES.values())


@pytest.mark.parametrize("path", FIXTURE_PATHS, ids=lambda path: path.stem)
def test_every_payload_and_signal_in_a_fixture_can_be_cited(path: Path) -> None:
    fixture = load(path)
    trace_id = fixture["trace"]["id"]
    make = EvidenceFactory(trace_id, analysis_job_id="job", clock=lambda: NOW)
    store = InMemoryEvidenceStore()

    for span in fixture["spans"]:
        if span["input"] is not None:
            ref = store.add(make.span_input(span["id"], span["input"]))
            assert verify(ref, span["input"])
        if span["output"] is not None:
            ref = store.add(make.span_output(span["id"], span["output"]))
            assert verify(ref, span["output"])
        ref = store.add(make.metadata(span["id"], span, "/status"))
        assert verify(ref, metadata_base(span))
    for raw in fixture["signals"]:
        record = signal_record(raw)
        assert verify(store.add(make.quality_signal(record)), record.verdict_view())
        assert verify(store.add(make.rule_result(record)), record.details)

    for span in fixture["spans"]:
        found = store.for_span(trace_id, span["id"])
        assert found, span["component_key"]
        assert all(ref.span_id == span["id"] for ref in found)
    assert len(store.for_trace(trace_id)) == len(store)


def test_a_retrieved_document_carries_its_rank_into_the_excerpt() -> None:
    fixture = load(FIXTURE_DIR / "rag-01-reranker-demotes-relevant-doc.json")
    retriever = next(
        s for s in fixture["spans"] if s["component_key"] == "rag.retriever"
    )

    ref = EvidenceFactory(fixture["trace"]["id"]).document(
        retriever["id"], retriever["output"], "/documents/1"
    )

    assert ref.excerpt_or_summary.startswith("kb_annual_refund (rank 2): Annual plans")
