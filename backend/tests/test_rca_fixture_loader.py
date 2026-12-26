"""The RCA fixtures load as RCA traces (KAN-45).

``test_rca_fixtures.py`` checks the raw JSON. These tests check the step after
it: every fixture becomes an ``RcaTrace`` plus an ``ExpectedRca``, nothing is
lost on the way, and a broken file fails with a message naming the file and
the field.
"""

import copy
import json
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from rca_fixture_support import (
    FIXTURE_DIR,
    FixtureFormatError,
    RcaFixture,
    load_fixture,
    load_fixtures,
)

from app.detection.taxonomy import FailureCategory, FailureFamily
from app.forensics.rca import (
    DetectorType,
    LinkSource,
    RcaStatus,
    RcaVersion,
    SpanRole,
    Verdict,
)

FIXTURE_PATHS = sorted(FIXTURE_DIR.glob("*.json"))
DEMO = FIXTURE_DIR / "rag-01-reranker-demotes-relevant-doc.json"


def raw(path: Path) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return data


def test_every_fixture_loads() -> None:
    fixtures = load_fixtures()

    assert [f.path for f in fixtures] == FIXTURE_PATHS
    assert len(fixtures) == 9
    assert {f.workload for f in fixtures} == {"document", "rag"}
    assert len({f.fixture_id for f in fixtures}) == len(fixtures)


@pytest.mark.parametrize("path", FIXTURE_PATHS, ids=lambda path: path.stem)
def test_loading_keeps_every_record(path: Path) -> None:
    source = raw(path)
    fixture = load_fixture(path)
    trace = fixture.trace

    assert fixture.fixture_id == source["fixture_id"] == path.stem
    assert trace.trace_id == source["trace"]["id"]
    assert trace.root_span_id == source["trace"]["root_span_id"]
    assert [s.span_id for s in trace.spans] == [s["id"] for s in source["spans"]]
    assert [(lk.from_span_id, lk.to_span_id, lk.relation) for lk in trace.links] == [
        (lk["from_span_id"], lk["to_span_id"], lk["relation"]) for lk in source["links"]
    ]
    assert [s.signal_id for s in trace.signals] == [s["id"] for s in source["signals"]]
    assert [f.flag_id for f in trace.flags] == [f["id"] for f in source["flags"]]


@pytest.mark.parametrize("path", FIXTURE_PATHS, ids=lambda path: path.stem)
def test_spans_keep_their_fields(path: Path) -> None:
    source = {s["id"]: s for s in raw(path)["spans"]}
    fixture = load_fixture(path)

    for span in fixture.trace.spans:
        original = source[span.span_id]
        assert span.parent_span_id == original["parent_span_id"]
        assert span.component_key == original["component_key"]
        assert span.span_type == original["type"]
        assert span.status == original["status"]
        assert span.started_at == datetime.fromisoformat(original["started_at"])
        assert span.ended_at == datetime.fromisoformat(original["ended_at"])
        assert span.started_at.tzinfo is not None
        assert span.started_at <= span.ended_at


@pytest.mark.parametrize("path", FIXTURE_PATHS, ids=lambda path: path.stem)
def test_signals_are_typed(path: Path) -> None:
    source = {s["id"]: s for s in raw(path)["signals"]}
    fixture = load_fixture(path)

    for signal in fixture.trace.signals:
        original = source[signal.signal_id]
        assert signal.span_id == original["span_id"]
        assert signal.detector_type is DetectorType(original["detector_type"])
        assert signal.verdict is Verdict(original["verdict"])
        assert signal.confidence == original["confidence"]
        assert signal.score == original["score"]
        if original["failure_category"] is None:
            assert signal.failure_category is None
        else:
            assert isinstance(signal.failure_category, FailureCategory)
            assert isinstance(signal.failure_family, FailureFamily)


@pytest.mark.parametrize("path", FIXTURE_PATHS, ids=lambda path: path.stem)
def test_component_keys_map_one_to_one(path: Path) -> None:
    fixture = load_fixture(path)

    assert len(set(fixture.component_keys.values())) == len(fixture.trace.spans)
    for span in fixture.trace.spans:
        assert fixture.span_id_for(span.component_key) == span.span_id
    with pytest.raises(KeyError):
        fixture.span_id_for("rag.not_a_component")


@pytest.mark.parametrize("path", FIXTURE_PATHS, ids=lambda path: path.stem)
def test_expectations_are_typed_and_complete(path: Path) -> None:
    source = raw(path)["expected"]
    expected = load_fixture(path).expected

    assert expected.status is RcaStatus(source["status"])
    assert expected.min_rca_version is RcaVersion(source["min_rca_version"])
    assert expected.root_cause_component == source["root_cause_component"]
    assert expected.propagation_path == tuple(source["propagation_path"])
    assert {k: v.value for k, v in expected.span_roles.items()} == source["span_roles"]
    assert all(isinstance(role, SpanRole) for role in expected.span_roles.values())


def test_flags_attach_to_the_whole_trace() -> None:
    fixture = load_fixture(DEMO)

    assert len(fixture.trace.flags) == 1
    assert fixture.trace.flags[0].span_id is None
    assert "30 days" in fixture.trace.flags[0].reason


def test_healthy_fixture_expects_no_root_cause() -> None:
    expected = load_fixture(FIXTURE_DIR / "rag-05-healthy.json").expected

    assert expected.status is RcaStatus.NO_FAILURE
    assert expected.root_cause_component is None
    assert expected.failure_family is None
    assert expected.failure_category is None
    assert expected.propagation_path == ()
    assert expected.confidence_range is None
    assert set(expected.span_roles.values()) == {SpanRole.HEALTHY}


def test_demo_expectation_matches_the_design_page() -> None:
    expected = load_fixture(DEMO).expected

    assert expected.root_cause_component == "rag.reranker"
    assert expected.failure_category is FailureCategory.RERANKING_FAILURE
    assert expected.link_source is LinkSource.LINKS
    assert expected.confidence_range == (0.7, 1.0)


def test_only_the_timeout_and_healthy_fixtures_are_in_reach_of_v0() -> None:
    fixtures = load_fixtures()

    v0 = {f.fixture_id for f in fixtures if f.applies_to(RcaVersion.V0)}
    assert v0 == {"rag-04-retriever-timeout", "rag-05-healthy"}
    assert all(f.applies_to(RcaVersion.V1) for f in fixtures)


# ------------------------------------------------------------- broken files

Mutation = Callable[[dict[str, Any]], None]


def set_in(*keys: str | int, value: Any) -> Mutation:
    def mutate(data: dict[str, Any]) -> None:
        target: Any = data
        for key in keys[:-1]:
            target = target[key]
        target[keys[-1]] = value

    return mutate


def delete(*keys: str | int) -> Mutation:
    def mutate(data: dict[str, Any]) -> None:
        target: Any = data
        for key in keys[:-1]:
            target = target[key]
        del target[keys[-1]]

    return mutate


def duplicate_component_key(data: dict[str, Any]) -> None:
    data["spans"][2]["component_key"] = data["spans"][1]["component_key"]


def drop_one_role(data: dict[str, Any]) -> None:
    data["expected"]["span_roles"].pop("rag.retriever")


BROKEN = {
    "unsupported format": (set_in("fixture_format", value=2), "fixture_format 2"),
    "missing section": (delete("expected"), "missing field 'expected'"),
    "missing span field": (delete("spans", 0, "status"), "missing field 'status'"),
    "unknown verdict": (
        set_in("signals", 0, "verdict", value="maybe"),
        "verdict 'maybe'",
    ),
    "unknown detector": (
        set_in("signals", 0, "detector_type", value="oracle"),
        "detector_type 'oracle'",
    ),
    "confidence above 1": (
        set_in("signals", 0, "confidence", value=1.5),
        "confidence 1.5",
    ),
    "unknown category": (
        set_in("signals", 2, "failure_category", value="MADE_UP"),
        "'MADE_UP'",
    ),
    "unknown span status": (
        set_in("spans", 1, "status", value="exploded"),
        "status 'exploded'",
    ),
    "unknown span type": (set_in("spans", 1, "type", value="magic"), "type 'magic'"),
    "bad timestamp": (
        set_in("spans", 1, "started_at", value="yesterday"),
        "'yesterday' is not ISO 8601",
    ),
    "naive timestamp": (
        set_in("spans", 1, "started_at", value="2026-11-12T19:00:00"),
        "has no timezone",
    ),
    "duplicate component key": (duplicate_component_key, "component keys"),
    "root span missing": (
        set_in("trace", "root_span_id", value="ffffffffffffffff"),
        "root_span_id",
    ),
    "signal on unknown span": (
        set_in("signals", 0, "span_id", value="ffffffffffffffff"),
        "unknown span",
    ),
    "role for missing component": (drop_one_role, "missing ['rag.retriever']"),
    "unknown role": (
        set_in("expected", "span_roles", "rag.retriever", value="villain"),
        "'villain'",
    ),
    "path through unknown component": (
        set_in("expected", "propagation_path", value=["rag.ghost"]),
        "rag.ghost",
    ),
    "root cause not a component": (
        set_in("expected", "root_cause_component", value="rag.ghost"),
        "rag.ghost",
    ),
    "inverted confidence range": (
        set_in("expected", "confidence_range", value=[0.9, 0.1]),
        "confidence_range",
    ),
    "unknown version": (
        set_in("expected", "min_rca_version", value="v9"),
        "'v9'",
    ),
}


@pytest.mark.parametrize(("mutate", "message"), BROKEN.values(), ids=BROKEN.keys())
def test_broken_fixture_fails_with_a_clear_message(
    tmp_path: Path, mutate: Mutation, message: str
) -> None:
    data = copy.deepcopy(raw(DEMO))
    mutate(data)
    path = tmp_path / "broken.json"
    path.write_text(json.dumps(data), encoding="utf-8")

    with pytest.raises(FixtureFormatError) as error:
        load_fixture(path)

    assert str(error.value).startswith("broken.json: ")
    assert message in str(error.value)


def test_invalid_json_fails_with_a_clear_message(tmp_path: Path) -> None:
    path = tmp_path / "truncated.json"
    path.write_text(DEMO.read_text(encoding="utf-8")[:200], encoding="utf-8")

    with pytest.raises(FixtureFormatError, match="truncated.json: not valid JSON"):
        load_fixture(path)


def test_untouched_copy_still_loads(tmp_path: Path) -> None:
    """Guard for the tests above: the base file is valid before mutation."""
    path = tmp_path / "copy.json"
    path.write_text(DEMO.read_text(encoding="utf-8"), encoding="utf-8")

    fixture: RcaFixture = load_fixture(path)

    assert fixture.fixture_id == "rag-01-reranker-demotes-relevant-doc"
