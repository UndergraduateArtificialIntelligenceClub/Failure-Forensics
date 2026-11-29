"""The data-flow graph on the hand-built RCA fixtures (KAN-44).

These check that the graph RCA will walk has the shape each fixture was
designed around. Only span IDs, parents, timings and links are read here.
"""

import json
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from app.forensics.graph import (
    DEFAULT_FALLBACK_CONFIDENCE,
    DataFlowGraph,
    DataLink,
    EdgeSource,
    SpanNode,
    build_data_flow_graph,
)

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "rca"
FIXTURE_PATHS = sorted(FIXTURE_DIR.glob("*.json"))
NO_LINKS = "rag-06-reranker-demotes-no-links"


def load(name: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(
        (FIXTURE_DIR / f"{name}.json").read_text(encoding="utf-8")
    )
    return data


def graph_of(fixture: dict[str, Any]) -> DataFlowGraph:
    spans = [
        SpanNode(
            span["id"],
            span["parent_span_id"],
            datetime.fromisoformat(span["started_at"]),
            datetime.fromisoformat(span["ended_at"]),
        )
        for span in fixture["spans"]
    ]
    links = [
        DataLink(link["from_span_id"], link["to_span_id"], link["relation"])
        for link in fixture["links"]
    ]
    return build_data_flow_graph(spans, links)


def keyed(fixture: dict[str, Any], graph: DataFlowGraph) -> set[tuple[str, str]]:
    key = {span["id"]: span["component_key"] for span in fixture["spans"]}
    return {(key[e.producer], key[e.consumer]) for e in graph.edges}


@pytest.mark.parametrize("path", FIXTURE_PATHS, ids=lambda path: path.stem)
def test_every_fixture_builds_a_clean_graph_reaching_the_root(path: Path) -> None:
    fixture = load(path.stem)
    graph = graph_of(fixture)
    root = fixture["trace"]["root_span_id"]

    assert graph.warnings == ()
    assert graph.dropped_edges == ()
    # Every span feeds the final output, so RCA can reach all of them.
    assert graph.ancestors(root) | {root} == set(graph.span_ids)
    assert graph.topological_order()[-1] == root


@pytest.mark.parametrize(
    "path",
    [p for p in FIXTURE_PATHS if p.stem != NO_LINKS],
    ids=lambda path: path.stem,
)
def test_fixtures_with_links_use_no_fallback_edges(path: Path) -> None:
    fixture = load(path.stem)
    graph = graph_of(fixture)

    assert not graph.has_fallback_edges
    assert len(graph.edges) == len(fixture["links"])


def test_rag_links_follow_the_pipeline() -> None:
    fixture = load("rag-01-reranker-demotes-relevant-doc")

    assert keyed(fixture, graph_of(fixture)) == {
        ("rag.query_rewrite", "rag.retriever"),
        ("rag.query_rewrite", "rag.reranker"),
        ("rag.retriever", "rag.reranker"),
        ("rag.reranker", "rag.context_builder"),
        ("rag.context_builder", "rag.generator"),
        ("rag.generator", "rag.pipeline"),
    }


def test_no_link_fixture_is_rebuilt_from_fallbacks() -> None:
    fixture = load(NO_LINKS)
    graph = graph_of(fixture)
    key = {span["id"]: span["component_key"] for span in fixture["spans"]}

    by_pair = {(key[e.producer], key[e.consumer]): e for e in graph.edges}
    assert {pair: edge.source for pair, edge in by_pair.items()} == {
        ("rag.query_rewrite", "rag.retriever"): EdgeSource.SIBLING_ORDER,
        ("rag.retriever", "rag.reranker"): EdgeSource.SIBLING_ORDER,
        ("rag.reranker", "rag.context_builder"): EdgeSource.SIBLING_ORDER,
        ("rag.context_builder", "rag.generator"): EdgeSource.SIBLING_ORDER,
        ("rag.generator", "rag.pipeline"): EdgeSource.LAST_CHILD,
    }
    assert {e.confidence for e in graph.edges} == {DEFAULT_FALLBACK_CONFIDENCE}


def test_fallbacks_recover_the_same_execution_order_as_links() -> None:
    linked = load("rag-01-reranker-demotes-relevant-doc")
    unlinked = load(NO_LINKS)

    def keys_in_order(fixture: dict[str, Any]) -> list[str]:
        key = {span["id"]: span["component_key"] for span in fixture["spans"]}
        return [key[s] for s in graph_of(fixture).topological_order()]

    assert keys_in_order(linked) == keys_in_order(unlinked)


def test_document_pipeline_fans_out_from_extraction() -> None:
    fixture = load("doc-01-hallucinated-entity")
    graph = graph_of(fixture)
    by_key = {span["component_key"]: span["id"] for span in fixture["spans"]}

    assert set(graph.consumers(by_key["doc.extraction"])) == {
        by_key["doc.classification"],
        by_key["doc.summarization"],
    }
    assert set(graph.producers(by_key["doc.pipeline"])) == {
        by_key["doc.classification"],
        by_key["doc.summarization"],
    }
    # Classification consumes the bad extraction but is not on the path from
    # summarization: the graph keeps the two branches apart.
    assert by_key["doc.classification"] not in graph.ancestors(
        by_key["doc.summarization"]
    )
