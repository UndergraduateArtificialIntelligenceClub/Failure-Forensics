"""Data-flow graph for root-cause analysis (KAN-44).

Root-cause analysis walks backward from a bad output along data flow: which
span consumed which span's output. This module turns a trace's spans and span
links into that graph. It implements steps 1 and 3 of
``docs/design/rca-algorithm.md``.

Edges run from producer to consumer and carry a confidence:

* Every link with ``relation = "consumes_output_of"`` becomes an edge with
  confidence 1.0. Links with other relations (``retries``, ``follows``) are
  not data flow and are ignored.
* Fallback F1 (sibling order). A span with no incoming link gets an edge from
  its previous sibling: the sibling under the same parent that ended last at
  or before this span started. The first child, or a child that overlaps every
  earlier sibling, has no producer and stays a source.
* Fallback F2 (last child). A span that has children, but no incoming link
  from any of them, gets an edge from the child that ended last. This connects
  the root span, whose output is the trace's final answer, to the step that
  produced it.

Fallback edges use ``fallback_confidence`` (0.5 by default), which must be
below 1.0 so RCA can tell inferred edges from recorded ones.

The builder never fails on messy data. It skips self links and links to
unknown spans, treats spans whose parent is missing as top-level, and breaks
cycles by dropping the weakest edge. Each of these is recorded as a
``GraphWarning`` on the result. It does raise ``ValueError`` for input it
cannot order at all: duplicate span IDs and spans that end before they start.

Spans may be any objects with ``span_id``, ``parent_span_id``, ``started_at``
and ``ended_at`` attributes, and links any objects with ``from_span_id``,
``to_span_id`` and ``relation``. The SDK contract models, the ingestion models
and the small ``SpanNode`` and ``DataLink`` classes below all qualify.
Timestamps must be all timezone-aware or all naive.

Example::

    graph = build_data_flow_graph(spans, links)
    for edge in graph.incoming(generator_span_id):
        print(edge.producer, edge.confidence, edge.source)
    candidates = graph.ancestors(root_span_id)

The result is deterministic: shuffling the input spans or links gives the
same edges, order and warnings.
"""

from __future__ import annotations

import heapq
import math
from collections import defaultdict, deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Protocol

__all__ = [
    "DATA_FLOW_RELATION",
    "DEFAULT_FALLBACK_CONFIDENCE",
    "LINK_CONFIDENCE",
    "DataFlowGraph",
    "DataLink",
    "Edge",
    "EdgeSource",
    "GraphWarning",
    "GraphWarningCode",
    "LinkLike",
    "SpanLike",
    "SpanNode",
    "build_data_flow_graph",
]

LINK_CONFIDENCE = 1.0
"""Confidence of an edge recorded as a span link."""

DEFAULT_FALLBACK_CONFIDENCE = 0.5
"""Default confidence of an edge inferred by fallback F1 or F2."""

DATA_FLOW_RELATION = "consumes_output_of"
"""The only link relation that counts as data flow."""


class SpanLike(Protocol):
    """What the graph needs to know about a span."""

    @property
    def span_id(self) -> str: ...

    @property
    def parent_span_id(self) -> str | None: ...

    @property
    def started_at(self) -> datetime: ...

    @property
    def ended_at(self) -> datetime: ...


class LinkLike(Protocol):
    """What the graph needs to know about a span link."""

    @property
    def from_span_id(self) -> str: ...

    @property
    def to_span_id(self) -> str: ...

    @property
    def relation(self) -> str: ...


@dataclass(frozen=True, slots=True)
class SpanNode:
    """Minimal span input, for callers that don't already have span objects."""

    span_id: str
    parent_span_id: str | None
    started_at: datetime
    ended_at: datetime


@dataclass(frozen=True, slots=True)
class DataLink:
    """Minimal link input. ``from_span_id`` produced what ``to_span_id`` used."""

    from_span_id: str
    to_span_id: str
    relation: str = DATA_FLOW_RELATION


class EdgeSource(StrEnum):
    """Why an edge exists."""

    LINK = "link"
    """Recorded by the SDK as a ``consumes_output_of`` span link."""

    SIBLING_ORDER = "sibling_order"
    """Inferred by fallback F1 from the previous sibling."""

    LAST_CHILD = "last_child"
    """Inferred by fallback F2 from a parent's last-ending child."""

    @property
    def is_fallback(self) -> bool:
        """True for edges inferred rather than recorded."""
        return self is not EdgeSource.LINK


@dataclass(frozen=True, slots=True)
class Edge:
    """A data-flow edge: ``consumer`` used the output of ``producer``."""

    producer: str
    consumer: str
    confidence: float
    source: EdgeSource

    @property
    def is_fallback(self) -> bool:
        """True if the edge was inferred by F1 or F2."""
        return self.source.is_fallback


class GraphWarningCode(StrEnum):
    """Kinds of problems the builder recovers from."""

    MISSING_PARENT = "missing_parent"
    """A span names a parent that isn't in the trace. It is treated as top-level."""

    SELF_LINK = "self_link"
    """A link points from a span to itself. It is skipped."""

    DANGLING_LINK = "dangling_link"
    """A link names a span that isn't in the trace. It is skipped."""

    CYCLE_BROKEN = "cycle_broken"
    """The edges formed a cycle, and the weakest edge in it was dropped."""


@dataclass(frozen=True, slots=True)
class GraphWarning:
    """A problem found while building the graph, and what was done about it."""

    code: GraphWarningCode
    message: str
    span_ids: tuple[str, ...]


class DataFlowGraph:
    """An acyclic data-flow graph over the spans of one trace.

    Build it with ``build_data_flow_graph``. All query methods raise
    ``KeyError`` for a span ID that isn't in the graph. Tuples returned by
    ``producers``, ``consumers``, ``incoming`` and ``outgoing`` follow the
    span order: start time, then end time, then span ID.
    """

    __slots__ = (
        "_dropped",
        "_edges",
        "_incoming",
        "_outgoing",
        "_rank",
        "_topological",
        "_warnings",
    )

    def __init__(
        self,
        span_ids_in_order: tuple[str, ...],
        edges: Iterable[Edge],
        dropped_edges: tuple[Edge, ...],
        warnings: tuple[GraphWarning, ...],
    ) -> None:
        self._rank: dict[str, int] = {
            span_id: index for index, span_id in enumerate(span_ids_in_order)
        }
        self._edges: dict[tuple[str, str], Edge] = {}
        self._incoming: dict[str, list[Edge]] = {s: [] for s in span_ids_in_order}
        self._outgoing: dict[str, list[Edge]] = {s: [] for s in span_ids_in_order}
        for edge in sorted(edges, key=self._edge_key):
            self._edges[(edge.producer, edge.consumer)] = edge
            self._outgoing[edge.producer].append(edge)
            self._incoming[edge.consumer].append(edge)
        self._dropped = dropped_edges
        self._warnings = warnings
        self._topological = self._compute_topological_order(span_ids_in_order)

    def _edge_key(self, edge: Edge) -> tuple[int, int]:
        return (self._rank[edge.producer], self._rank[edge.consumer])

    def _compute_topological_order(self, spans: tuple[str, ...]) -> tuple[str, ...]:
        in_degree = {span_id: len(self._incoming[span_id]) for span_id in spans}
        ready = [self._rank[s] for s in spans if in_degree[s] == 0]
        heapq.heapify(ready)
        order: list[str] = []
        while ready:
            span_id = spans[heapq.heappop(ready)]
            order.append(span_id)
            for edge in self._outgoing[span_id]:
                in_degree[edge.consumer] -= 1
                if in_degree[edge.consumer] == 0:
                    heapq.heappush(ready, self._rank[edge.consumer])
        if len(order) != len(spans):  # pragma: no cover - the builder breaks cycles
            raise AssertionError("data-flow graph still contains a cycle")
        return tuple(order)

    def _check(self, span_id: str) -> None:
        if span_id not in self._rank:
            raise KeyError(span_id)

    def __contains__(self, span_id: object) -> bool:
        return span_id in self._rank

    def __len__(self) -> int:
        return len(self._rank)

    @property
    def span_ids(self) -> tuple[str, ...]:
        """Every span in the graph, in span order (start time, end time, ID)."""
        return tuple(sorted(self._rank, key=self._rank.__getitem__))

    @property
    def edges(self) -> tuple[Edge, ...]:
        """Every edge, sorted by producer then consumer in span order."""
        return tuple(self._edges.values())

    @property
    def dropped_edges(self) -> tuple[Edge, ...]:
        """Edges removed to break cycles, in the order they were removed."""
        return self._dropped

    @property
    def warnings(self) -> tuple[GraphWarning, ...]:
        """Problems found while building, in the order they were found."""
        return self._warnings

    @property
    def has_fallback_edges(self) -> bool:
        """True if any edge was inferred instead of recorded."""
        return any(edge.is_fallback for edge in self._edges.values())

    def edge(self, producer: str, consumer: str) -> Edge | None:
        """The edge from ``producer`` to ``consumer``, or None if there isn't one."""
        self._check(producer)
        self._check(consumer)
        return self._edges.get((producer, consumer))

    def incoming(self, span_id: str) -> tuple[Edge, ...]:
        """Edges into ``span_id``: what it consumed."""
        self._check(span_id)
        return tuple(self._incoming[span_id])

    def outgoing(self, span_id: str) -> tuple[Edge, ...]:
        """Edges out of ``span_id``: who consumed its output."""
        self._check(span_id)
        return tuple(self._outgoing[span_id])

    def producers(self, span_id: str) -> tuple[str, ...]:
        """Spans whose output ``span_id`` consumed."""
        return tuple(edge.producer for edge in self.incoming(span_id))

    def consumers(self, span_id: str) -> tuple[str, ...]:
        """Spans that consumed the output of ``span_id``."""
        return tuple(edge.consumer for edge in self.outgoing(span_id))

    def ancestors(self, span_id: str) -> frozenset[str]:
        """Every span ``span_id`` depends on, directly or not. Excludes itself."""
        self._check(span_id)
        return self._reach(span_id, self._incoming, lambda edge: edge.producer)

    def descendants(self, span_id: str) -> frozenset[str]:
        """Every span that depends on ``span_id``, directly or not. Excludes itself."""
        self._check(span_id)
        return self._reach(span_id, self._outgoing, lambda edge: edge.consumer)

    @staticmethod
    def _reach(
        start: str,
        adjacency: Mapping[str, list[Edge]],
        step: _EdgeEnd,
    ) -> frozenset[str]:
        seen: set[str] = set()
        queue = deque([start])
        while queue:
            for edge in adjacency[queue.popleft()]:
                nxt = step(edge)
                if nxt not in seen:
                    seen.add(nxt)
                    queue.append(nxt)
        seen.discard(start)
        return frozenset(seen)

    def topological_order(self) -> tuple[str, ...]:
        """Every span, producers before consumers.

        Among spans that are ready at the same time, the one that started first
        comes first, so the order also reads as the execution order.
        """
        return self._topological


class _EdgeEnd(Protocol):
    def __call__(self, edge: Edge, /) -> str: ...


def build_data_flow_graph(
    spans: Iterable[SpanLike],
    links: Iterable[LinkLike],
    *,
    fallback_confidence: float = DEFAULT_FALLBACK_CONFIDENCE,
) -> DataFlowGraph:
    """Build the data-flow graph for one trace.

    Args:
        spans: Every span in the trace. Span IDs must be unique.
        links: The trace's span links, in any order. Duplicates are merged.
        fallback_confidence: Confidence for edges inferred by F1 and F2.
            Must be greater than 0 and less than 1.

    Returns:
        An acyclic ``DataFlowGraph``. Anything the builder had to repair is
        listed in ``DataFlowGraph.warnings``.

    Raises:
        ValueError: If span IDs repeat, a span ends before it starts, or
            ``fallback_confidence`` is out of range.
    """
    if not (
        math.isfinite(fallback_confidence)
        and 0.0 < fallback_confidence < LINK_CONFIDENCE
    ):
        raise ValueError(
            f"fallback_confidence must be between 0 and {LINK_CONFIDENCE}, "
            f"exclusive; got {fallback_confidence!r}"
        )

    by_id: dict[str, SpanLike] = {}
    for span in spans:
        if span.span_id in by_id:
            raise ValueError(f"duplicate span_id {span.span_id!r}")
        if span.ended_at < span.started_at:
            raise ValueError(f"span {span.span_id!r} ends before it starts")
        by_id[span.span_id] = span

    ordered = sorted(
        by_id.values(), key=lambda s: (s.started_at, s.ended_at, s.span_id)
    )
    order = tuple(span.span_id for span in ordered)
    rank = {span_id: index for index, span_id in enumerate(order)}
    warnings: list[GraphWarning] = []

    # Step 1: resolve parents. Spans with a missing parent become top-level.
    children: dict[str | None, list[SpanLike]] = defaultdict(list)
    for span in ordered:
        parent = span.parent_span_id
        if parent is not None and parent not in by_id:
            warnings.append(
                GraphWarning(
                    GraphWarningCode.MISSING_PARENT,
                    f"span {span.span_id!r} names parent {parent!r}, which is not "
                    "in the trace; treating it as top-level",
                    (span.span_id,),
                )
            )
            parent = None
        children[parent].append(span)

    # Step 3.1: recorded links. Duplicates are merged first, so a repeated bad
    # link is reported once, just as a repeated good link becomes one edge.
    edges: dict[tuple[str, str], Edge] = {}
    distinct_links = sorted(
        {(link.from_span_id, link.to_span_id, str(link.relation)) for link in links}
    )
    for producer, consumer, relation in distinct_links:
        if relation != DATA_FLOW_RELATION:
            continue
        if producer == consumer:
            warnings.append(
                GraphWarning(
                    GraphWarningCode.SELF_LINK,
                    f"link from span {producer!r} to itself skipped",
                    (producer,),
                )
            )
            continue
        unknown = tuple(s for s in (producer, consumer) if s not in by_id)
        if unknown:
            warnings.append(
                GraphWarning(
                    GraphWarningCode.DANGLING_LINK,
                    f"link {producer!r} -> {consumer!r} skipped: "
                    f"{', '.join(repr(s) for s in unknown)} not in the trace",
                    (producer, consumer),
                )
            )
            continue
        edges[(producer, consumer)] = Edge(
            producer, consumer, LINK_CONFIDENCE, EdgeSource.LINK
        )

    linked_consumers = {consumer for _, consumer in edges}

    # Step 3.2: fallback F1, previous sibling.
    for siblings in children.values():
        for span in siblings:
            if span.span_id in linked_consumers:
                continue
            earlier = [
                s
                for s in siblings
                if s.span_id != span.span_id and s.ended_at <= span.started_at
            ]
            if not earlier:
                continue
            previous = max(earlier, key=lambda s: (s.ended_at, s.started_at, s.span_id))
            edges[(previous.span_id, span.span_id)] = Edge(
                previous.span_id,
                span.span_id,
                fallback_confidence,
                EdgeSource.SIBLING_ORDER,
            )

    # Step 3.3: fallback F2, last-ending child to its parent.
    for parent_id, kids in children.items():
        if parent_id is None:
            continue
        if any((kid.span_id, parent_id) in edges for kid in kids):
            continue
        last = max(kids, key=lambda s: (s.ended_at, s.started_at, s.span_id))
        edges[(last.span_id, parent_id)] = Edge(
            last.span_id, parent_id, fallback_confidence, EdgeSource.LAST_CHILD
        )

    # Step 1 (cycles): drop the weakest edge of each cycle until none remain.
    dropped: list[Edge] = []
    while (cycle := _find_cycle(order, edges)) is not None:
        cycle_edges = [
            edges[(cycle[i], cycle[(i + 1) % len(cycle)])] for i in range(len(cycle))
        ]
        weakest = min(
            cycle_edges,
            key=lambda e: (e.confidence, rank[e.consumer], rank[e.producer]),
        )
        del edges[(weakest.producer, weakest.consumer)]
        dropped.append(weakest)
        warnings.append(
            GraphWarning(
                GraphWarningCode.CYCLE_BROKEN,
                f"cycle {' -> '.join(cycle + (cycle[0],))} broken by dropping "
                f"{weakest.source.value} edge {weakest.producer!r} -> "
                f"{weakest.consumer!r}",
                cycle,
            )
        )

    return DataFlowGraph(order, edges.values(), tuple(dropped), tuple(warnings))


def _find_cycle(
    order: tuple[str, ...], edges: Mapping[tuple[str, str], Edge]
) -> tuple[str, ...] | None:
    """Return one cycle as a tuple of span IDs, or None if the graph is acyclic.

    Iterative depth-first search in span order, so the same input always finds
    the same cycle first.
    """
    rank = {span_id: index for index, span_id in enumerate(order)}
    successors: dict[str, list[str]] = defaultdict(list)
    for producer, consumer in edges:
        successors[producer].append(consumer)
    for targets in successors.values():
        targets.sort(key=rank.__getitem__)

    white, grey, black = 0, 1, 2
    colour = dict.fromkeys(order, white)
    for root in order:
        if colour[root] != white:
            continue
        path: list[str] = [root]
        cursors: list[int] = [0]
        colour[root] = grey
        while path:
            node = path[-1]
            targets = successors.get(node, [])
            if cursors[-1] == len(targets):
                colour[node] = black
                path.pop()
                cursors.pop()
                continue
            nxt = targets[cursors[-1]]
            cursors[-1] += 1
            if colour[nxt] == grey:
                return tuple(path[path.index(nxt) :])
            if colour[nxt] == white:
                colour[nxt] = grey
                path.append(nxt)
                cursors.append(0)
    return None
