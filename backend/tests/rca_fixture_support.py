"""Load RCA fixture traces and check RCA results against them (KAN-45).

The fixtures in ``tests/fixtures/rca`` describe each trace with the field names
of the data model (``id``, ``type``, ...) and state their expectations with
component keys. This module turns a fixture file into:

* an ``RcaTrace``, the input ``app.forensics.rca.analyze_trace`` takes, and
* an ``ExpectedRca``, the answer that fixture was designed around.

``compare`` then checks an ``RcaResult`` against the expectation, following
the rules in ``tests/fixtures/rca/README.md``: RCA v0 is held to the status and
root cause only; RCA v1 to every field.

Usage::

    from rca_fixture_support import compare, load_fixtures

    for fixture in load_fixtures():
        result = analyze_trace(fixture.trace, version=RcaVersion.V1)
        assert compare(fixture, result, RcaVersion.V1) == []

A file that can't be read raises ``FixtureFormatError`` naming the file and
the field at fault.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any

from app.detection.taxonomy import FailureCategory, FailureFamily
from app.forensics.rca import (
    DetectorType,
    LinkSource,
    RcaFlag,
    RcaLink,
    RcaResult,
    RcaSignal,
    RcaSpan,
    RcaStatus,
    RcaTrace,
    RcaVersion,
    SpanRole,
    Verdict,
)

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "rca"
SUPPORTED_FORMAT = 1

# Mirrors SpanStatus and SpanType in the frozen SDK contract
# (sdk/python/failure_forensics/models.py), which the backend can't import.
SPAN_STATUSES = frozenset({"ok", "error", "timeout", "cancelled"})
SPAN_TYPES = frozenset(
    {
        "llm",
        "retrieval",
        "reranker",
        "tool",
        "agent",
        "transform",
        "guardrail",
        "custom",
    }
)
_VERSION_ORDER = (RcaVersion.V0, RcaVersion.V1)


class FixtureFormatError(ValueError):
    """A fixture file can't be turned into an RCA input and expectation."""


@dataclass(frozen=True)
class ExpectedRca:
    """What RCA should return for a fixture, keyed by component key."""

    status: RcaStatus
    min_rca_version: RcaVersion
    """The first RCA version that should get this fixture right."""
    root_cause_component: str | None
    root_cause_span_type: str | None
    failure_family: FailureFamily | None
    failure_category: FailureCategory | None
    propagation_path: tuple[str, ...]
    """Component keys from the root cause to the failed output."""
    span_roles: Mapping[str, SpanRole]
    """One role per component key."""
    link_source: LinkSource | None
    confidence_range: tuple[float, float] | None
    """Inclusive bounds, because the confidence formula will be tuned."""


@dataclass(frozen=True)
class RcaFixture:
    """One fixture file, loaded."""

    fixture_id: str
    workload: str
    description: str
    path: Path
    trace: RcaTrace
    expected: ExpectedRca
    component_keys: Mapping[str, str]
    """Component key of each span ID. Keys are unique within a fixture."""

    def span_id_for(self, component_key: str) -> str:
        """The span ID behind a component key. Raises ``KeyError`` if unknown."""
        for span_id, key in self.component_keys.items():
            if key == component_key:
                return span_id
        raise KeyError(component_key)

    def applies_to(self, version: RcaVersion) -> bool:
        """True if ``version`` is expected to get this fixture right."""
        return _VERSION_ORDER.index(version) >= _VERSION_ORDER.index(
            self.expected.min_rca_version
        )


def load_fixtures(directory: Path = FIXTURE_DIR) -> list[RcaFixture]:
    """Load every ``*.json`` fixture in ``directory``, sorted by file name."""
    return [load_fixture(path) for path in sorted(directory.glob("*.json"))]


def load_fixture(path: Path) -> RcaFixture:
    """Load one fixture file.

    Raises:
        FixtureFormatError: If the file isn't valid JSON, uses an unsupported
            ``fixture_format``, misses a field, or holds a value the RCA input
            types don't accept.
    """
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return _parse(path, raw)
    except json.JSONDecodeError as exc:
        raise FixtureFormatError(f"{path.name}: not valid JSON ({exc})") from exc
    except KeyError as exc:
        raise FixtureFormatError(f"{path.name}: missing field {exc}") from exc
    except (TypeError, ValueError) as exc:
        raise FixtureFormatError(f"{path.name}: {exc}") from exc


def _parse(path: Path, raw: dict[str, Any]) -> RcaFixture:
    if raw["fixture_format"] != SUPPORTED_FORMAT:
        raise FixtureFormatError(
            f"fixture_format {raw['fixture_format']!r} is not supported "
            f"(expected {SUPPORTED_FORMAT})"
        )

    spans = tuple(_span(s) for s in raw["spans"])
    component_keys = {s.span_id: s.component_key for s in spans}
    if len(set(component_keys.values())) != len(spans):
        raise FixtureFormatError("component keys must be unique")

    trace = RcaTrace(
        trace_id=raw["trace"]["id"],
        root_span_id=raw["trace"]["root_span_id"],
        spans=spans,
        links=tuple(
            RcaLink(link["from_span_id"], link["to_span_id"], link["relation"])
            for link in raw["links"]
        ),
        signals=tuple(_signal(s) for s in raw["signals"]),
        flags=tuple(
            RcaFlag(flag["id"], flag["span_id"], flag["reason"])
            for flag in raw["flags"]
        ),
    )
    expected = _expected(raw["expected"], set(component_keys.values()))
    return RcaFixture(
        fixture_id=raw["fixture_id"],
        workload=raw["workload"],
        description=raw["description"],
        path=path,
        trace=trace,
        expected=expected,
        component_keys=component_keys,
    )


def _enum[E: Enum](cls: type[E], value: Any, field_name: str) -> E:
    try:
        return cls(value)
    except ValueError:
        allowed = ", ".join(str(member.value) for member in cls)
        raise FixtureFormatError(
            f"{field_name} {value!r} is not one of: {allowed}"
        ) from None


def _optional[E: Enum](
    parse: Callable[[Any, str], E], value: Any, field_name: str
) -> E | None:
    return None if value is None else parse(value, field_name)


def _family(value: Any, field_name: str) -> FailureFamily:
    return _enum(FailureFamily, value, field_name)


def _category(value: Any, field_name: str) -> FailureCategory:
    return _enum(FailureCategory, value, field_name)


def _span(raw: dict[str, Any]) -> RcaSpan:
    if raw["status"] not in SPAN_STATUSES:
        raise FixtureFormatError(f"span {raw['id']}: status {raw['status']!r}")
    if raw["type"] not in SPAN_TYPES:
        raise FixtureFormatError(f"span {raw['id']}: type {raw['type']!r}")
    return RcaSpan(
        span_id=raw["id"],
        parent_span_id=raw["parent_span_id"],
        component_key=raw["component_key"],
        span_type=raw["type"],
        status=raw["status"],
        started_at=_timestamp(raw["started_at"], f"span {raw['id']} started_at"),
        ended_at=_timestamp(raw["ended_at"], f"span {raw['id']} ended_at"),
    )


def _timestamp(value: Any, field_name: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        raise FixtureFormatError(f"{field_name} {value!r} is not ISO 8601") from None
    if parsed.tzinfo is None:
        raise FixtureFormatError(f"{field_name} {value!r} has no timezone")
    return parsed


def _signal(raw: dict[str, Any]) -> RcaSignal:
    where = f"signal {raw['id']}"
    confidence = float(raw["confidence"])
    if not 0.0 <= confidence <= 1.0:
        raise FixtureFormatError(f"{where}: confidence {confidence} not in [0, 1]")
    return RcaSignal(
        signal_id=raw["id"],
        span_id=raw["span_id"],
        detector_type=_enum(
            DetectorType, raw["detector_type"], f"{where} detector_type"
        ),
        check_name=raw["check_name"],
        verdict=_enum(Verdict, raw["verdict"], f"{where} verdict"),
        confidence=confidence,
        score=None if raw["score"] is None else float(raw["score"]),
        failure_family=_optional(_family, raw["failure_family"], f"{where} family"),
        failure_category=_optional(
            _category, raw["failure_category"], f"{where} category"
        ),
    )


def _expected(raw: dict[str, Any], keys: set[str]) -> ExpectedRca:
    roles = {
        key: _enum(SpanRole, role, f"expected.span_roles[{key}]")
        for key, role in raw["span_roles"].items()
    }
    if set(roles) != keys:
        missing = sorted(keys - set(roles))
        extra = sorted(set(roles) - keys)
        raise FixtureFormatError(
            "expected.span_roles must name every component "
            f"(missing {missing}, unknown {extra})"
        )
    path_keys = tuple(raw["propagation_path"])
    unknown = [key for key in path_keys if key not in keys]
    if unknown:
        raise FixtureFormatError(
            f"expected.propagation_path names unknown components {unknown}"
        )
    root = raw["root_cause_component"]
    if root is not None and root not in keys:
        raise FixtureFormatError(
            f"expected.root_cause_component {root!r} is not a component"
        )

    bounds: tuple[float, float] | None = None
    if raw["confidence_range"] is not None:
        low, high = (float(v) for v in raw["confidence_range"])
        if not 0.0 <= low <= high <= 1.0:
            raise FixtureFormatError(
                f"expected.confidence_range {[low, high]} must satisfy "
                "0 <= low <= high <= 1"
            )
        bounds = (low, high)

    return ExpectedRca(
        status=_enum(RcaStatus, raw["status"], "expected.status"),
        min_rca_version=_enum(RcaVersion, raw["min_rca_version"], "min_rca_version"),
        root_cause_component=root,
        root_cause_span_type=raw["root_cause_span_type"],
        failure_family=_optional(_family, raw["failure_family"], "expected family"),
        failure_category=_optional(
            _category, raw["failure_category"], "expected category"
        ),
        propagation_path=path_keys,
        span_roles=roles,
        link_source=_optional(
            lambda v, f: _enum(LinkSource, v, f), raw["link_source"], "link_source"
        ),
        confidence_range=bounds,
    )


def compare(fixture: RcaFixture, result: RcaResult, version: RcaVersion) -> list[str]:
    """List every way ``result`` differs from what ``fixture`` expects.

    An empty list means the result matches. RCA v0 is checked on status and
    root cause only. RCA v1 is also checked on span type, family, category,
    propagation path and span roles, and, unless the expected status is
    ``no_failure``, on link source and confidence.
    """
    expected = fixture.expected
    problems: list[str] = []

    def check(name: str, want: object, got: object) -> None:
        if want != got:
            problems.append(f"{name}: expected {want!r}, got {got!r}")

    def key_of(span_id: str) -> str:
        return fixture.component_keys.get(span_id, f"<unknown span {span_id}>")

    check("status", expected.status, result.status)
    root_key = (
        None if result.root_cause_span_id is None else key_of(result.root_cause_span_id)
    )
    check("root_cause_component", expected.root_cause_component, root_key)
    if result.root_cause_component_key != root_key:
        problems.append(
            f"root_cause_component_key {result.root_cause_component_key!r} does not "
            f"match root_cause_span_id {result.root_cause_span_id!r} ({root_key!r})"
        )
    if version is RcaVersion.V0:
        return problems

    span_type = (
        None
        if result.root_cause_span_id is None
        or result.root_cause_span_id not in fixture.component_keys
        else fixture.trace.span(result.root_cause_span_id).span_type
    )
    check("root_cause_span_type", expected.root_cause_span_type, span_type)
    check("failure_family", expected.failure_family, result.failure_family)
    check("failure_category", expected.failure_category, result.failure_category)
    check(
        "propagation_path",
        expected.propagation_path,
        tuple(key_of(span_id) for span_id in result.propagation_path),
    )
    check(
        "span_roles",
        dict(expected.span_roles),
        {key_of(span_id): role for span_id, role in result.span_roles.items()},
    )

    if expected.status is not RcaStatus.NO_FAILURE:
        check("link_source", expected.link_source, result.link_source)
        if expected.confidence_range is not None:
            low, high = expected.confidence_range
            if result.confidence is None or not low <= result.confidence <= high:
                problems.append(
                    f"confidence: expected within [{low}, {high}], "
                    f"got {result.confidence!r}"
                )
    return problems


def expected_result(fixture: RcaFixture) -> RcaResult:
    """The ``RcaResult`` a correct engine would return for ``fixture``.

    Used to test ``compare`` itself, and handy as a reference when debugging
    the engine. Confidence is the middle of the expected range.
    """
    expected = fixture.expected
    healthy = expected.status is RcaStatus.NO_FAILURE
    root = (
        None
        if expected.root_cause_component is None
        else fixture.span_id_for(expected.root_cause_component)
    )
    confidence = (
        None
        if expected.confidence_range is None
        else sum(expected.confidence_range) / 2
    )
    return RcaResult(
        status=expected.status,
        root_cause_span_id=root,
        root_cause_component_key=expected.root_cause_component,
        failure_family=expected.failure_family,
        failure_category=expected.failure_category,
        confidence=confidence,
        link_source=None if healthy else expected.link_source,
        propagation_path=tuple(
            fixture.span_id_for(k) for k in expected.propagation_path
        ),
        span_roles={
            fixture.span_id_for(key): role for key, role in expected.span_roles.items()
        },
    )
