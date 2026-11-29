"""Inputs, outputs and entry point of the RCA engine.

This module is the public interface of root-cause analysis. Call
``analyze_trace``; the algorithm itself lives in ``app.forensics.engine`` and is
described in ``docs/design/rca-algorithm.md``. RCA v0 (KAN-59) is implemented.
RCA v1 (KAN-81) still raises ``NotImplementedError``.

The input is an ``RcaTrace``: the spans, data-flow links, quality signals and
flags of one trace. It holds only what RCA reads. Payloads stay out of it,
because RCA never inspects them.

The output is an ``RcaResult``, which maps onto the RCA fields of
``Diagnosis`` (KAN-89). Span roles and the propagation path use span IDs; the
fixtures express their expectations with component keys instead, and the test
helpers translate between the two.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum

from app.detection.taxonomy import FailureCategory, FailureFamily

__all__ = [
    "DetectorType",
    "LinkSource",
    "RcaCandidate",
    "RcaFlag",
    "RcaLink",
    "RcaParameters",
    "RcaResult",
    "RcaSignal",
    "RcaSpan",
    "RcaStatus",
    "RcaTrace",
    "RcaVersion",
    "SpanRole",
    "Verdict",
    "analyze_trace",
]


class RcaVersion(StrEnum):
    """Which algorithm to run."""

    V0 = "v0"
    """Operational errors and user flags only (KAN-59)."""

    V1 = "v1"
    """Quality deltas from all signals (KAN-81)."""


class RcaStatus(StrEnum):
    """Overall outcome of an analysis."""

    DIAGNOSED = "diagnosed"
    """A root cause was found with enough confidence."""

    INCONCLUSIVE = "inconclusive"
    """Something failed, but the evidence doesn't single out a root cause."""

    NO_FAILURE = "no_failure"
    """Nothing in the trace is bad. Never returned for a flagged trace."""


class SpanRole(StrEnum):
    """A span's part in a diagnosis. The console colours spans by role."""

    HEALTHY = "healthy"
    ROOT_CAUSE = "root_cause"
    PROPAGATED = "propagated"
    DEGRADED = "degraded"
    FAILED_OUTPUT = "failed_output"
    UNKNOWN = "unknown"


class LinkSource(StrEnum):
    """Whether the propagation path rests only on recorded links."""

    LINKS = "links"
    """Every edge on the path was recorded by the SDK."""

    FALLBACK = "fallback"
    """At least one edge was inferred from parent or sibling order."""


class Verdict(StrEnum):
    """A quality signal's verdict. ``unknown`` means the check could not run."""

    PASS = "pass"
    FAIL = "fail"
    REVIEW = "review"
    UNKNOWN = "unknown"


class DetectorType(StrEnum):
    """What produced a quality signal. Each type has its own weight in step 2."""

    RULE = "rule"
    STATISTIC = "statistic"
    DECISION_GATE = "decision_gate"
    LLM_JUDGE = "llm_judge"
    USER_FLAG = "user_flag"


@dataclass(frozen=True, slots=True)
class RcaSpan:
    """One span, reduced to what RCA reads.

    ``span_id``, ``parent_span_id``, ``started_at`` and ``ended_at`` match the
    data-flow graph's span inputs, so an ``RcaSpan`` can be passed to the graph
    builder as it is.
    """

    span_id: str
    parent_span_id: str | None
    component_key: str
    span_type: str
    status: str
    started_at: datetime
    ended_at: datetime


@dataclass(frozen=True, slots=True)
class RcaLink:
    """A span link. ``from_span_id`` produced what ``to_span_id`` used."""

    from_span_id: str
    to_span_id: str
    relation: str = "consumes_output_of"


@dataclass(frozen=True, slots=True)
class RcaSignal:
    """One quality signal. ``span_id`` is None for a trace-level signal."""

    signal_id: str
    span_id: str | None
    detector_type: DetectorType
    check_name: str
    verdict: Verdict
    confidence: float
    score: float | None = None
    failure_family: FailureFamily | None = None
    failure_category: FailureCategory | None = None


@dataclass(frozen=True, slots=True)
class RcaFlag:
    """A user or API flag. ``span_id`` is None when the whole trace is flagged."""

    flag_id: str
    span_id: str | None
    reason: str


@dataclass(frozen=True, slots=True)
class RcaTrace:
    """Everything RCA needs about one trace.

    Raises:
        ValueError: If span IDs repeat, or ``root_span_id``, a signal or a
            flag names a span that isn't in ``spans``.
    """

    trace_id: str
    root_span_id: str
    spans: tuple[RcaSpan, ...]
    links: tuple[RcaLink, ...] = ()
    signals: tuple[RcaSignal, ...] = ()
    flags: tuple[RcaFlag, ...] = ()

    def __post_init__(self) -> None:
        ids = [span.span_id for span in self.spans]
        if len(ids) != len(set(ids)):
            raise ValueError(f"trace {self.trace_id}: span IDs must be unique")
        known = set(ids)
        if self.root_span_id not in known:
            raise ValueError(
                f"trace {self.trace_id}: root_span_id {self.root_span_id!r} "
                "is not one of its spans"
            )
        references = [("RcaSignal", s.span_id) for s in self.signals] + [
            ("RcaFlag", f.span_id) for f in self.flags
        ]
        for kind, span_id in references:
            if span_id is not None and span_id not in known:
                raise ValueError(
                    f"trace {self.trace_id}: {kind} names unknown span {span_id!r}"
                )

    def span(self, span_id: str) -> RcaSpan:
        """The span with this ID. Raises ``KeyError`` if there is none."""
        for span in self.spans:
            if span.span_id == span_id:
                return span
        raise KeyError(span_id)


@dataclass(frozen=True, slots=True)
class RcaCandidate:
    """One possible root cause, for ``Diagnosis.candidate_causes``."""

    span_id: str
    score: float
    rationale: str = ""


@dataclass(frozen=True, slots=True)
class RcaResult:
    """The outcome of RCA on one trace.

    For ``no_failure`` the root-cause fields, confidence and link source are
    None and the path is empty. For ``inconclusive`` the closest root cause is
    still filled in when one exists.
    """

    status: RcaStatus
    root_cause_span_id: str | None
    root_cause_component_key: str | None
    failure_family: FailureFamily | None
    failure_category: FailureCategory | None
    confidence: float | None
    link_source: LinkSource | None
    propagation_path: tuple[str, ...]
    """Span IDs from the root cause to the failed output, in data-flow order."""
    span_roles: Mapping[str, SpanRole]
    """One role per span ID in the trace."""
    candidate_causes: tuple[RcaCandidate, ...] = field(default=())
    warnings: tuple[str, ...] = field(default=())
    """Problems repaired while building the data-flow graph (design step 1)."""


@dataclass(frozen=True, slots=True)
class RcaParameters:
    """Tunable numbers from the design's parameter table.

    The defaults are first guesses. Tune them on the dev split only
    (KAN-117, ADR-007).

    Raises:
        ValueError: If a value is out of range, or the thresholds are in an
            order that makes no sense (see ``__post_init__``).
    """

    root_cause_min_drop: float = 0.5
    """θ: minimum quality drop for a root cause."""
    degraded_min_drop: float = 0.1
    """ε: quality drop above which an on-path span is degraded, not propagated."""
    bad_threshold: float = 0.2
    """τ: badness at or above which a span counts as bad."""
    candidate_min_drop: float = 0.3
    """Minimum quality drop to appear in ``candidate_causes``."""
    inconclusive_below: float = 0.3
    """Confidence below which the result is ``inconclusive``."""
    fallback_confidence: float = 0.5
    """Confidence of a data-flow edge inferred from parent or sibling order."""
    max_candidates: int = 3
    """How many candidate causes to return."""

    def __post_init__(self) -> None:
        unit = {
            "root_cause_min_drop": self.root_cause_min_drop,
            "degraded_min_drop": self.degraded_min_drop,
            "bad_threshold": self.bad_threshold,
            "candidate_min_drop": self.candidate_min_drop,
            "inconclusive_below": self.inconclusive_below,
        }
        for name, value in unit.items():
            if not 0.0 <= value <= 1.0:
                raise ValueError(f"{name} must be between 0 and 1, got {value!r}")
        if not 0.0 < self.fallback_confidence < 1.0:
            raise ValueError(
                "fallback_confidence must be between 0 and 1, exclusive, "
                f"got {self.fallback_confidence!r}"
            )
        if self.degraded_min_drop >= self.root_cause_min_drop:
            raise ValueError("degraded_min_drop must be below root_cause_min_drop")
        if self.candidate_min_drop > self.root_cause_min_drop:
            raise ValueError("candidate_min_drop must not exceed root_cause_min_drop")
        if self.bad_threshold == 0.0:
            raise ValueError("bad_threshold must be above 0")
        if self.bad_threshold > self.root_cause_min_drop:
            # Otherwise a root cause might not count as bad, and could not
            # start a propagation path.
            raise ValueError("bad_threshold must not exceed root_cause_min_drop")
        if self.max_candidates < 1:
            raise ValueError("max_candidates must be at least 1")


def analyze_trace(
    trace: RcaTrace,
    *,
    version: RcaVersion = RcaVersion.V1,
    parameters: RcaParameters | None = None,
) -> RcaResult:
    """Run root-cause analysis on one trace.

    Args:
        trace: The trace to analyse.
        version: ``V0`` scores spans by operational errors and user flags
            only (KAN-59). ``V1`` uses every quality signal (KAN-81, not yet
            implemented).
        parameters: Thresholds to use. Defaults to ``RcaParameters()``.

    Raises:
        NotImplementedError: For ``RcaVersion.V1``, until KAN-81 lands.
    """
    # Imported here because the engine imports this module's types.
    from app.forensics.engine import analyze

    return analyze(trace, version, parameters or RcaParameters())
