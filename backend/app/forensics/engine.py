"""The RCA engine: steps 4 to 9 of the design, with RCA v0 scoring (KAN-59).

Call ``app.forensics.rca.analyze_trace``; this module is its implementation.
It follows ``docs/design/rca-algorithm.md``:

* Steps 1 and 3 (the data-flow graph) are in ``app.forensics.graph``.
* Step 2 scores each span. ``v0_badness`` gives 1.0 to a span with status
  ``error`` or ``timeout`` or a user flag, and no information (None) to every
  other span. RCA v1 (KAN-81) will add a scorer that reads every quality
  signal, where a ``pass`` can prove a span healthy (0.0).
* ``locate_root_cause`` runs steps 4 to 9, which every version shares:

  - step 4: start at the flagged span, or the root span, and collect its
    ancestors, the only spans that can be causes;
  - step 5: walk in topological order and compute each span's input badness
    (the worst of its producers) and quality drop (own badness minus input
    badness);
  - step 6: the root cause is the earliest ancestor whose drop reaches
    ``root_cause_min_drop`` and whose bad state reaches the failed output
    through bad spans only. A problem absorbed by a span proven healthy on the
    way is not the cause of this failure;
  - step 7: the propagation path is that chain of bad spans from the root
    cause to the failed output, and every span gets a role;
  - step 8: failure family and category;
  - step 9: confidence is the root cause's drop times the weakest edge on the
    strongest path to the failed output.

v0 reads no quality signals except user flags, so it finds the earliest
operational error on the way to the failed output. On a semantic failure,
where nothing errored, it returns ``inconclusive``. When an exception is
raised one step after its cause, it blames the step that raised. Both are
expected, and v1 fixes them.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping

from app.detection.taxonomy import FailureCategory, FailureFamily
from app.forensics.graph import LINK_CONFIDENCE, DataFlowGraph, build_data_flow_graph
from app.forensics.rca import (
    DetectorType,
    LinkSource,
    RcaCandidate,
    RcaParameters,
    RcaResult,
    RcaSpan,
    RcaStatus,
    RcaTrace,
    RcaVersion,
    SpanRole,
    Verdict,
)

__all__ = [
    "OPERATIONAL_FAILURES",
    "Badness",
    "Categorizer",
    "analyze",
    "locate_root_cause",
    "start_node",
    "v0_badness",
    "v0_category",
]

OPERATIONAL_FAILURES = frozenset({"error", "timeout"})
"""Span statuses that count as an operational failure. ``cancelled`` does not."""

_STATUS_CATEGORY: Mapping[str, tuple[FailureFamily, FailureCategory]] = {
    "timeout": (FailureFamily.PIPELINE, FailureCategory.TIMEOUT),
}

Badness = Mapping[str, float | None]
"""Own badness per span ID, from 0 to 1. None means the span has no information."""

Category = tuple[FailureFamily | None, FailureCategory | None]
Categorizer = Callable[[RcaTrace, RcaSpan], Category]
"""A version's step 8 rule: family and category for the chosen root cause."""


def analyze(
    trace: RcaTrace, version: RcaVersion, parameters: RcaParameters
) -> RcaResult:
    """Run RCA ``version`` on ``trace``. See ``rca.analyze_trace``."""
    if version is RcaVersion.V1:
        raise NotImplementedError(
            f"RCA v1 is not implemented yet (KAN-81); trace {trace.trace_id} "
            "was not analysed"
        )
    return locate_root_cause(trace, v0_badness(trace), parameters, v0_category)


def v0_badness(trace: RcaTrace) -> dict[str, float | None]:
    """Step 2 for RCA v0: 1.0 for an operational failure or a user flag.

    Every other span gets None (no information), not 0: a status of ``ok``
    only says the step didn't crash, not that its output was good. A span with
    no information passes on whatever it received (step 5), so an ``ok`` step
    between an error and the failed output never hides the error. A flag with
    no span, or a user-flag signal with no span, marks the root span.
    """
    flagged = {flag.span_id or trace.root_span_id for flag in trace.flags}
    flagged |= {
        signal.span_id or trace.root_span_id
        for signal in trace.signals
        if signal.detector_type is DetectorType.USER_FLAG
        and signal.verdict is Verdict.FAIL
    }
    return {
        span.span_id: 1.0
        if span.status in OPERATIONAL_FAILURES or span.span_id in flagged
        else None
        for span in trace.spans
    }


def v0_category(trace: RcaTrace, root: RcaSpan) -> Category:
    """Step 8 for RCA v0.

    A timeout is ``PIPELINE / TIMEOUT``. Anything else is left as None for
    the DecisionGate (KAN-91) to classify.
    """
    return _STATUS_CATEGORY.get(root.status, (None, None))


def start_node(trace: RcaTrace) -> str:
    """Step 4: the failed output. The first flag that names a span, else the root."""
    for flag in trace.flags:
        if flag.span_id is not None:
            return flag.span_id
    return trace.root_span_id


def locate_root_cause(
    trace: RcaTrace,
    own: Badness,
    parameters: RcaParameters,
    categorize: Categorizer,
) -> RcaResult:
    """Steps 4 to 9, shared by every RCA version.

    Args:
        trace: The trace to analyse.
        own: Badness per span ID from the version's step 2 scorer. Must have
            an entry for every span.
        parameters: Thresholds.
        categorize: The version's step 8 rule.
    """
    graph = build_data_flow_graph(
        trace.spans, trace.links, fallback_confidence=parameters.fallback_confidence
    )
    warnings = tuple(warning.message for warning in graph.warnings)
    order = graph.topological_order()
    position = {span_id: index for index, span_id in enumerate(order)}
    tau = parameters.bad_threshold

    # Step 4: the failed output and everything it depends on.
    start = start_node(trace)
    ancestors = graph.ancestors(start)

    # Step 5: effective badness and quality drop, producers first.
    effective: dict[str, float] = {}
    drop: dict[str, float] = {}
    for span_id in order:
        incoming = max((effective[p] for p in graph.producers(span_id)), default=0.0)
        mine = own[span_id]
        effective[span_id] = incoming if mine is None else mine
        if mine is not None:
            drop[span_id] = mine - incoming

    candidates = _candidates(trace, ancestors, drop, position, parameters)

    def is_bad(span_id: str) -> bool:
        return effective[span_id] >= tau

    # Spans whose bad state can reach the failed output: walking back from it
    # through bad producers only. A problem absorbed by a healthy step on the
    # way is not the cause of this failure.
    connected = _reach(start, graph.producers, is_bad)

    # Step 6: the earliest connected ancestor with a big enough drop.
    qualifying = {
        s
        for s in ancestors & connected
        if drop.get(s, -1.0) >= parameters.root_cause_min_drop
    }
    earliest = [s for s in qualifying if not graph.ancestors(s) & qualifying]
    if not earliest:
        failed = effective[start] >= tau or any(
            (own[s] or 0.0) >= tau for s in ancestors
        )
        roles = {s: _off_path_role(effective[s], tau) for s in order}
        if failed:
            roles[start] = SpanRole.FAILED_OUTPUT
        return RcaResult(
            status=RcaStatus.INCONCLUSIVE if failed else RcaStatus.NO_FAILURE,
            root_cause_span_id=None,
            root_cause_component_key=None,
            failure_family=None,
            failure_category=None,
            confidence=None,
            link_source=None,
            propagation_path=(),
            span_roles=roles,
            candidate_causes=candidates,
            warnings=warnings,
        )
    root = max(earliest, key=lambda s: (drop[s], -position[s]))

    # Step 7: the propagation path is every span on a chain of bad spans from
    # the root cause to the failed output.
    downstream = _reach(root, graph.consumers, lambda s: s == start or is_bad(s))
    path = tuple(s for s in order if s in downstream and s in connected)
    roles = {}
    for span_id in order:
        if span_id == root:
            roles[span_id] = SpanRole.ROOT_CAUSE
        elif span_id == start:
            roles[span_id] = SpanRole.FAILED_OUTPUT
        elif span_id not in path:
            roles[span_id] = _off_path_role(effective[span_id], tau)
        elif span_id not in drop:
            roles[span_id] = SpanRole.UNKNOWN
        elif drop[span_id] > parameters.degraded_min_drop:
            roles[span_id] = SpanRole.DEGRADED
        else:
            roles[span_id] = SpanRole.PROPAGATED

    # Step 8: family and category.
    root_span = trace.span(root)
    family, category = categorize(trace, root_span)

    # Step 9: confidence and status.
    strength = _strongest_path(graph, order, root, start)
    confidence = drop[root] * strength
    if confidence < parameters.inconclusive_below:
        status = RcaStatus.INCONCLUSIVE
    else:
        status = RcaStatus.DIAGNOSED
    return RcaResult(
        status=status,
        root_cause_span_id=root,
        root_cause_component_key=root_span.component_key,
        failure_family=family,
        failure_category=category,
        confidence=confidence,
        link_source=(
            LinkSource.LINKS if strength == LINK_CONFIDENCE else LinkSource.FALLBACK
        ),
        propagation_path=path,
        span_roles=roles,
        candidate_causes=candidates,
        warnings=warnings,
    )


def _reach(
    start: str,
    neighbours: Callable[[str], tuple[str, ...]],
    allowed: Callable[[str], bool],
) -> set[str]:
    """``start`` plus every span reachable from it through allowed spans only."""
    seen = {start}
    queue = [start]
    while queue:
        for nxt in neighbours(queue.pop()):
            if nxt not in seen and allowed(nxt):
                seen.add(nxt)
                queue.append(nxt)
    return seen


def _off_path_role(effective: float, tau: float) -> SpanRole:
    """A span off the propagation path is healthy unless it is bad anyway."""
    return SpanRole.HEALTHY if effective < tau else SpanRole.UNKNOWN


def _candidates(
    trace: RcaTrace,
    ancestors: frozenset[str],
    drop: Mapping[str, float],
    position: Mapping[str, int],
    parameters: RcaParameters,
) -> tuple[RcaCandidate, ...]:
    """Placeholder ranking until KAN-74: biggest drop first, then earliest."""
    ranked = sorted(
        (s for s in ancestors if drop.get(s, -1.0) >= parameters.candidate_min_drop),
        key=lambda s: (-drop[s], position[s]),
    )[: parameters.max_candidates]
    candidates = []
    for span_id in ranked:
        span = trace.span(span_id)
        reason = (
            f"status {span.status}"
            if span.status in OPERATIONAL_FAILURES
            else "flagged or failing signals"
        )
        candidates.append(
            RcaCandidate(
                span_id=span_id,
                score=drop[span_id],
                rationale=f"{span.component_key}: quality drop "
                f"{drop[span_id]:.2f} ({reason})",
            )
        )
    return tuple(candidates)


def _strongest_path(
    graph: DataFlowGraph, order: tuple[str, ...], source: str, target: str
) -> float:
    """The best bottleneck confidence over all paths from ``source`` to ``target``.

    1.0 means some path uses only recorded links. ``target`` must be a
    descendant of ``source``.
    """
    best = {source: 1.0}
    for span_id in order[order.index(source) + 1 :]:
        reachable = [
            min(best[edge.producer], edge.confidence)
            for edge in graph.incoming(span_id)
            if edge.producer in best
        ]
        if reachable:
            best[span_id] = max(reachable)
    return best[target]
