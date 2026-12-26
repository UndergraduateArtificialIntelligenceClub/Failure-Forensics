"""Unit tests for RCA v0: backward walk to the earliest operational error (KAN-59).

Each test builds a small trace by hand and checks one rule of steps 2 and 4
to 9 in docs/design/rca-algorithm.md, using v0 scoring: a span is bad only if
its status is ``error`` or ``timeout`` or it is flagged.
"""

from datetime import UTC, datetime, timedelta
from itertools import pairwise
from typing import Any

import pytest

from app.detection.taxonomy import FailureCategory, FailureFamily
from app.forensics.engine import locate_root_cause, v0_badness, v0_category
from app.forensics.rca import (
    DetectorType,
    LinkSource,
    RcaFlag,
    RcaLink,
    RcaParameters,
    RcaResult,
    RcaSignal,
    RcaSpan,
    RcaStatus,
    RcaTrace,
    RcaVersion,
    SpanRole,
    Verdict,
    analyze_trace,
)

T0 = datetime(2026, 11, 28, tzinfo=UTC)
V0 = RcaVersion.V0


def span(
    span_id: str,
    start: int,
    end: int,
    status: str = "ok",
    parent: str | None = "root",
) -> RcaSpan:
    return RcaSpan(
        span_id=span_id,
        parent_span_id=parent,
        component_key=f"test.{span_id}",
        span_type="custom",
        status=status,
        started_at=T0 + timedelta(milliseconds=start),
        ended_at=T0 + timedelta(milliseconds=end),
    )


def chain(*statuses: str, root_status: str = "ok") -> list[RcaSpan]:
    """root plus steps s1..sN running one after another."""
    steps = [
        span(f"s{i}", i * 100, i * 100 + 90, status)
        for i, status in enumerate(statuses, start=1)
    ]
    return [span("root", 0, (len(statuses) + 1) * 100, root_status, None), *steps]


def linked(spans: list[RcaSpan]) -> tuple[RcaLink, ...]:
    """Link each step to the next, and the last step to the root."""
    steps = [s.span_id for s in spans if s.span_id != "root"]
    pairs = [*pairwise(steps), (steps[-1], "root")]
    return tuple(RcaLink(a, b) for a, b in pairs)


def trace(
    spans: list[RcaSpan],
    links: tuple[RcaLink, ...] | None = None,
    flags: tuple[RcaFlag, ...] = (),
    signals: tuple[RcaSignal, ...] = (),
) -> RcaTrace:
    return RcaTrace(
        trace_id="t",
        root_span_id="root",
        spans=tuple(spans),
        links=linked(spans) if links is None else links,
        signals=signals,
        flags=flags,
    )


def run(t: RcaTrace, parameters: RcaParameters | None = None) -> RcaResult:
    return analyze_trace(t, version=V0, parameters=parameters)


FLAG = RcaFlag("f1", None, "bad answer")


# ------------------------------------------------------------- step 2 scoring


def test_v0_scores_errors_timeouts_and_flags_only() -> None:
    spans = [
        span("root", 0, 900, parent=None),
        span("e", 10, 100, "error"),
        span("t", 110, 200, "timeout"),
        span("c", 210, 300, "cancelled"),
        span("ok", 310, 400),
        span("f", 410, 500),
    ]
    judge = RcaSignal("j", "ok", DetectorType.LLM_JUDGE, "faithful", Verdict.FAIL, 1.0)
    flag_signal = RcaSignal(
        "u", "f", DetectorType.USER_FLAG, "user_flag", Verdict.FAIL, 1.0
    )

    badness = v0_badness(trace(spans, links=(), signals=(judge, flag_signal)))

    # ok and cancelled give no information either way; the judge is ignored.
    assert badness == {
        "root": None,
        "e": 1.0,
        "t": 1.0,
        "c": None,
        "ok": None,
        "f": 1.0,
    }


def test_v0_puts_trace_level_flags_on_the_root() -> None:
    spans = chain("ok")
    trace_signal = RcaSignal(
        "u", None, DetectorType.USER_FLAG, "user_flag", Verdict.FAIL, 1.0
    )

    assert v0_badness(trace(spans, flags=(FLAG,)))["root"] == 1.0
    assert v0_badness(trace(spans, signals=(trace_signal,)))["root"] == 1.0


def test_v0_ignores_a_passing_user_flag_signal() -> None:
    passing = RcaSignal(
        "u", None, DetectorType.USER_FLAG, "user_flag", Verdict.PASS, 1.0
    )

    assert v0_badness(trace(chain("ok"), signals=(passing,)))["root"] is None


# ------------------------------------------------- root cause (steps 4 to 6)


def test_single_error_is_the_root_cause() -> None:
    result = run(trace(chain("ok", "error", "ok"), flags=(FLAG,)))

    assert result.status is RcaStatus.DIAGNOSED
    assert result.root_cause_span_id == "s2"
    assert result.root_cause_component_key == "test.s2"
    assert result.confidence == 1.0
    assert result.link_source is LinkSource.LINKS


def test_earliest_of_two_chained_errors_wins() -> None:
    # s3 errors too, but its input was already bad, so its drop is 0.
    result = run(trace(chain("ok", "error", "error", "ok")))

    assert result.root_cause_span_id == "s2"
    assert result.span_roles["s3"] is SpanRole.PROPAGATED


def test_error_propagated_into_the_root_blames_the_first_error() -> None:
    # The exception surfaces at the root span, but it started at s1.
    result = run(trace(chain("error", "ok", root_status="error")))

    assert result.root_cause_span_id == "s1"
    assert result.span_roles["root"] is SpanRole.FAILED_OUTPUT


def test_parallel_errors_pick_the_earlier_one_and_keep_the_other_as_candidate() -> None:
    spans = [
        span("root", 0, 900, parent=None),
        span("a", 10, 100, "error"),
        span("b", 20, 110, "error"),
        span("join", 200, 300),
    ]
    links = (RcaLink("a", "join"), RcaLink("b", "join"), RcaLink("join", "root"))

    result = run(trace(spans, links))

    assert result.root_cause_span_id == "a"
    assert [c.span_id for c in result.candidate_causes] == ["a", "b"]
    assert result.span_roles["b"] is SpanRole.UNKNOWN  # bad, but not on the path


def test_an_ok_step_between_two_errors_does_not_hide_the_first() -> None:
    # Status ok says nothing about output quality, so s2 passes s1's error on
    # and the earliest error stays the root cause.
    result = run(trace(chain("error", "ok", "error"), flags=(FLAG,)))

    assert result.root_cause_span_id == "s1"
    assert result.propagation_path == ("s1", "s2", "s3", "root")
    assert result.span_roles["s2"] is SpanRole.UNKNOWN
    assert result.span_roles["s3"] is SpanRole.PROPAGATED


def test_an_error_absorbed_by_a_span_proven_healthy_is_not_the_cause() -> None:
    # Shared step 6 rule, with a scorer that can prove a span healthy (as v1's
    # pass signals will): s2 scores 0, so s1's problem stopped there and the
    # later failure in s3 is what reached the output.
    t = trace(chain("error", "ok", "error"), flags=(FLAG,))
    badness = {"root": 1.0, "s1": 1.0, "s2": 0.0, "s3": 1.0}

    result = locate_root_cause(t, badness, RcaParameters(), v0_category)

    assert result.root_cause_span_id == "s3"
    assert result.propagation_path == ("s3", "root")
    assert result.span_roles["s1"] is SpanRole.UNKNOWN  # bad, but off the path
    assert result.span_roles["s2"] is SpanRole.HEALTHY
    assert [c.span_id for c in result.candidate_causes] == ["s1", "s3"]


def test_error_outside_the_failed_outputs_ancestry_is_not_a_cause() -> None:
    # s2 errors, but nothing it produced reaches the root.
    spans = [
        span("root", 0, 900, parent=None),
        span("s1", 10, 100),
        span("s2", 110, 200, "error"),
    ]
    links = (RcaLink("s1", "root"),)

    result = run(trace(spans, links, flags=(FLAG,)))

    assert result.status is RcaStatus.INCONCLUSIVE
    assert result.root_cause_span_id is None
    assert result.span_roles["s2"] is SpanRole.UNKNOWN
    assert result.span_roles["root"] is SpanRole.FAILED_OUTPUT


def test_a_flag_on_a_span_makes_that_span_the_failed_output() -> None:
    # The flag points at s2; the error in s3 comes later and can't be its cause.
    spans = chain("error", "ok", "error")
    flag = RcaFlag("f2", "s2", "this step looked wrong")

    result = run(trace(spans, flags=(flag,)))

    assert result.root_cause_span_id == "s1"
    assert result.propagation_path == ("s1", "s2")
    assert result.span_roles["s2"] is SpanRole.FAILED_OUTPUT
    assert result.span_roles["s3"] is SpanRole.UNKNOWN


def test_the_first_flag_with_a_span_wins() -> None:
    spans = chain("error", "ok", "ok")
    flags = (RcaFlag("f0", None, "whole trace"), RcaFlag("f1", "s2", "this step"))

    result = run(trace(spans, flags=flags))

    assert result.span_roles["s2"] is SpanRole.FAILED_OUTPUT


def test_the_failed_output_is_never_its_own_root_cause() -> None:
    result = run(trace([span("root", 0, 100, "error", None)], links=()))

    assert result.status is RcaStatus.INCONCLUSIVE
    assert result.root_cause_span_id is None
    assert result.span_roles == {"root": SpanRole.FAILED_OUTPUT}


# ------------------------------------------------- no root cause (step 6)


def test_healthy_unflagged_trace_has_no_failure() -> None:
    result = run(trace(chain("ok", "ok")))

    assert result.status is RcaStatus.NO_FAILURE
    assert result.root_cause_span_id is None
    assert result.confidence is None
    assert result.link_source is None
    assert result.propagation_path == ()
    assert set(result.span_roles.values()) == {SpanRole.HEALTHY}
    assert result.candidate_causes == ()


def test_flagged_trace_without_errors_is_inconclusive_never_no_failure() -> None:
    result = run(trace(chain("ok", "ok"), flags=(FLAG,)))

    assert result.status is RcaStatus.INCONCLUSIVE
    assert result.root_cause_span_id is None
    assert result.span_roles["root"] is SpanRole.FAILED_OUTPUT
    assert result.span_roles["s1"] is SpanRole.HEALTHY


def test_cancelled_span_is_not_an_operational_failure() -> None:
    result = run(trace(chain("cancelled")))

    assert result.status is RcaStatus.NO_FAILURE


# --------------------------------------------------- path and roles (step 7)


def branching_trace() -> RcaTrace:
    #   s1 -> s2(error) -> s3(error) -> root
    #          \-> side(ok) ---------/
    spans = [
        span("root", 0, 900, parent=None),
        span("s1", 10, 100),
        span("s2", 110, 200, "error"),
        span("s3", 210, 300, "error"),
        span("side", 220, 320),
    ]
    links = (
        RcaLink("s1", "s2"),
        RcaLink("s2", "s3"),
        RcaLink("s2", "side"),
        RcaLink("s3", "root"),
        RcaLink("side", "root"),
    )
    return trace(spans, links)


def test_v0_path_includes_every_branch_the_error_could_have_flowed_through() -> None:
    result = run(branching_trace())

    assert result.propagation_path == ("s2", "s3", "side", "root")
    assert result.span_roles == {
        "root": SpanRole.FAILED_OUTPUT,
        "s1": SpanRole.HEALTHY,  # upstream of the error, nothing bad reached it
        "s2": SpanRole.ROOT_CAUSE,
        "s3": SpanRole.PROPAGATED,  # errored too, but on bad input
        "side": SpanRole.UNKNOWN,  # no information of its own
    }


def test_path_leaves_out_a_branch_proven_healthy() -> None:
    badness = {"root": None, "s1": 0.0, "s2": 1.0, "s3": 1.0, "side": 0.0}

    result = locate_root_cause(branching_trace(), badness, RcaParameters(), v0_category)

    assert result.propagation_path == ("s2", "s3", "root")
    assert result.span_roles["side"] is SpanRole.HEALTHY


def test_every_span_gets_exactly_one_role() -> None:
    spans = chain("ok", "error", "ok", "ok")

    result = run(trace(spans))

    assert set(result.span_roles) == {s.span_id for s in spans}


def test_v0_never_marks_a_span_degraded() -> None:
    # v0 badness is 0 or 1, so a drop on the path is 0 or -1, never above ε.
    result = run(trace(chain("error", "error", "error", root_status="error")))

    assert SpanRole.DEGRADED not in result.span_roles.values()


# ------------------------------------------------------- category (step 8)


def test_timeout_root_cause_is_pipeline_timeout() -> None:
    result = run(trace(chain("ok", "timeout")))

    assert result.failure_family is FailureFamily.PIPELINE
    assert result.failure_category is FailureCategory.TIMEOUT


def test_error_root_cause_is_left_for_the_decision_gate() -> None:
    result = run(trace(chain("ok", "error")))

    assert result.failure_family is None
    assert result.failure_category is None


# --------------------------------------------- confidence and status (step 9)


def test_fallback_edges_halve_confidence() -> None:
    result = run(trace(chain("ok", "error", "ok"), links=()))

    assert result.root_cause_span_id == "s2"
    assert result.confidence == 0.5
    assert result.link_source is LinkSource.FALLBACK
    assert result.status is RcaStatus.DIAGNOSED


def test_one_recorded_path_is_enough_for_full_confidence() -> None:
    # s2 also feeds s3, but its link straight to root is recorded, so the
    # strongest path from the root cause to the failed output uses only links.
    spans = chain("ok", "error", "ok")
    links = (RcaLink("s1", "s2"), RcaLink("s2", "s3"), RcaLink("s2", "root"))

    result = run(trace(spans, links))

    assert result.confidence == 1.0
    assert result.link_source is LinkSource.LINKS


def test_low_confidence_makes_the_result_inconclusive_but_keeps_the_cause() -> None:
    parameters = RcaParameters(inconclusive_below=0.6)

    result = run(trace(chain("ok", "error"), links=()), parameters)

    assert result.status is RcaStatus.INCONCLUSIVE
    assert result.root_cause_span_id == "s2"
    assert result.confidence == 0.5


def test_fallback_confidence_parameter_is_used() -> None:
    parameters = RcaParameters(fallback_confidence=0.8)

    result = run(trace(chain("error"), links=()), parameters)

    assert result.confidence == pytest.approx(0.8)


def test_candidates_are_capped_and_explained() -> None:
    spans = [span("root", 0, 900, parent=None)] + [
        span(f"p{i}", 10 + i, 100 + i, "error") for i in range(5)
    ]
    links = tuple(RcaLink(f"p{i}", "root") for i in range(5))

    result = run(trace(spans, links), RcaParameters(max_candidates=2))

    assert [c.span_id for c in result.candidate_causes] == ["p0", "p1"]
    assert result.candidate_causes[0].score == 1.0
    assert "test.p0: quality drop 1.00 (status error)" == (
        result.candidate_causes[0].rationale
    )


# --------------------------------------------------------- warnings (step 1)


def test_graph_repairs_are_reported_on_the_result() -> None:
    spans = chain("error")
    links = (RcaLink("s1", "root"), RcaLink("s1", "ghost"))

    result = run(trace(spans, links))

    assert len(result.warnings) == 1
    assert "'ghost'" in result.warnings[0]


def test_clean_trace_has_no_warnings() -> None:
    assert run(trace(chain("error"))).warnings == ()


# --------------------------------------------------------------- interface


def test_v1_is_not_implemented_yet() -> None:
    with pytest.raises(NotImplementedError, match="KAN-81"):
        analyze_trace(trace(chain("error")), version=RcaVersion.V1)


def test_default_parameters_match_the_design_table() -> None:
    p = RcaParameters()

    assert (p.root_cause_min_drop, p.degraded_min_drop, p.bad_threshold) == (
        0.5,
        0.1,
        0.2,
    )
    assert (p.candidate_min_drop, p.inconclusive_below) == (0.3, 0.3)
    assert (p.fallback_confidence, p.max_candidates) == (0.5, 3)


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"root_cause_min_drop": 1.5}, "root_cause_min_drop"),
        ({"bad_threshold": -0.1}, "bad_threshold"),
        ({"bad_threshold": 0.0}, "bad_threshold must be above 0"),
        ({"bad_threshold": 0.6}, "bad_threshold must not exceed"),
        ({"fallback_confidence": 1.0}, "fallback_confidence"),
        ({"fallback_confidence": 0.0}, "fallback_confidence"),
        ({"degraded_min_drop": 0.5}, "degraded_min_drop must be below"),
        ({"candidate_min_drop": 0.6}, "candidate_min_drop must not exceed"),
        ({"max_candidates": 0}, "max_candidates"),
    ],
)
def test_parameters_reject_nonsense(changes: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        RcaParameters(**changes)
