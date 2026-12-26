"""``EvidenceRef`` and the factory that builds one per source type.

An evidence ref locates one value in stored trace data (``span_id``,
``signal_id``, ``object_ref`` and a JSON Pointer ``field_path``) and records
its ``content_hash``, so the grounding gate can re-read the value later and
check it hasn't changed. The pointer is resolved against a different base value
for each source type, as set out in docs/design/evidence-model.md:

=================  ==========================================================
``span_input``     the span's input payload
``span_output``    the span's output payload
``document``       a retrieval span's output; the pointer selects one document
``tool_response``  a tool span's output
``quality_signal`` the signal's verdict fields (``SignalRecord.verdict_view``)
``rule_result``    the signal's ``details`` object
``metadata``       the span (or trace) row without ``input`` and ``output``
=================  ==========================================================

``EvidenceFactory`` builds refs for one trace and analysis job. It refuses to
make a ref for a value that doesn't exist, so evidence can't point at nothing.

Ref IDs are derived from what the ref points at (job, trace, source, span,
signal, object ref, pointer and content hash). Building the same evidence twice
in one job gives the same ID; a new analysis job gives new IDs.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from app.evidence.encoding import (
    EvidenceError,
    content_hash,
    is_content_hash,
    resolve_pointer,
)

__all__ = [
    "EXCERPT_LIMIT",
    "EvidenceFactory",
    "EvidenceRef",
    "SignalRecord",
    "SourceType",
    "make_excerpt",
    "metadata_base",
]

EXCERPT_LIMIT = 500
"""Longest ``excerpt_or_summary``, in characters."""

_ELLIPSIS = "…"
_PAYLOAD_KEYS = ("input", "output")


class SourceType(StrEnum):
    """What kind of stored data an evidence ref points at."""

    SPAN_INPUT = "span_input"
    SPAN_OUTPUT = "span_output"
    DOCUMENT = "document"
    TOOL_RESPONSE = "tool_response"
    QUALITY_SIGNAL = "quality_signal"
    RULE_RESULT = "rule_result"
    METADATA = "metadata"

    @property
    def needs_signal(self) -> bool:
        """True if refs of this type must name a quality signal."""
        return self in (SourceType.QUALITY_SIGNAL, SourceType.RULE_RESULT)

    @property
    def needs_span(self) -> bool:
        """True if refs of this type must name a span.

        Signals and metadata can belong to the whole trace.
        """
        return self in (
            SourceType.SPAN_INPUT,
            SourceType.SPAN_OUTPUT,
            SourceType.DOCUMENT,
            SourceType.TOOL_RESPONSE,
        )


@dataclass(frozen=True, slots=True)
class SignalRecord:
    """The parts of a quality signal that evidence can point at."""

    signal_id: str
    span_id: str | None
    detector_type: str
    check_name: str
    verdict: str
    confidence: float
    score: float | None = None
    failure_family: str | None = None
    failure_category: str | None = None
    details: Mapping[str, Any] = field(default_factory=dict)

    def verdict_view(self) -> dict[str, Any]:
        """The base value for ``quality_signal`` refs."""
        return {
            "detector_type": str(self.detector_type),
            "check_name": self.check_name,
            "verdict": str(self.verdict),
            "score": self.score,
            "confidence": self.confidence,
            "failure_family": _plain(self.failure_family),
            "failure_category": _plain(self.failure_category),
        }


def _plain(value: str | None) -> str | None:
    return None if value is None else str(value)


def metadata_base(row: Mapping[str, Any]) -> dict[str, Any]:
    """The base value for ``metadata`` refs: the row without its payloads."""
    return {key: value for key, value in row.items() if key not in _PAYLOAD_KEYS}


@dataclass(frozen=True, slots=True)
class EvidenceRef:
    """A pointer to one value in stored trace data, with its hash.

    Raises:
        EvidenceError: If a field breaks the rules of the evidence model.
    """

    id: str
    trace_id: str
    span_id: str | None
    signal_id: str | None
    source_type: SourceType
    object_ref: str | None
    field_path: str
    excerpt_or_summary: str
    content_hash: str
    analysis_job_id: str | None
    created_at: datetime

    def __post_init__(self) -> None:
        problems = []
        if not self.id:
            problems.append("id must not be empty")
        if not self.trace_id:
            problems.append("trace_id must not be empty")
        if self.source_type.needs_span and self.span_id is None:
            problems.append(f"{self.source_type.value} refs need a span_id")
        if self.source_type.needs_signal and self.signal_id is None:
            problems.append(f"{self.source_type.value} refs need a signal_id")
        if not self.source_type.needs_signal and self.signal_id is not None:
            problems.append(f"{self.source_type.value} refs can't have a signal_id")
        if self.field_path and not self.field_path.startswith("/"):
            problems.append(f"field_path {self.field_path!r} is not a JSON Pointer")
        if not self.excerpt_or_summary:
            problems.append("excerpt_or_summary must not be empty")
        if len(self.excerpt_or_summary) > EXCERPT_LIMIT:
            problems.append(f"excerpt_or_summary is longer than {EXCERPT_LIMIT}")
        if not is_content_hash(self.content_hash):
            problems.append(f"content_hash {self.content_hash!r} is not sha256:<hex>")
        if self.created_at.tzinfo is None:
            problems.append("created_at must be timezone-aware")
        if problems:
            raise EvidenceError(f"evidence {self.id!r}: " + "; ".join(problems))

    def to_dict(self) -> dict[str, Any]:
        """JSON-ready form, with the field names of the evidence model."""
        return {
            "id": self.id,
            "trace_id": self.trace_id,
            "span_id": self.span_id,
            "signal_id": self.signal_id,
            "source_type": self.source_type.value,
            "object_ref": self.object_ref,
            "field_path": self.field_path,
            "excerpt_or_summary": self.excerpt_or_summary,
            "content_hash": self.content_hash,
            "analysis_job_id": self.analysis_job_id,
            "created_at": self.created_at.isoformat(),
        }


def make_excerpt(value: Any, limit: int = EXCERPT_LIMIT) -> str:
    """A one-line excerpt of ``value``, at most ``limit`` characters.

    Strings are used as they are; other values as compact JSON. Runs of
    whitespace become single spaces. Text that is too long is cut and ends
    with an ellipsis.
    """
    if isinstance(value, str):
        text = value
    else:
        text = json.dumps(value, ensure_ascii=False, separators=(", ", ": "))
    text = " ".join(text.split()) or '""'
    if len(text) <= limit:
        return text
    return text[: limit - len(_ELLIPSIS)].rstrip() + _ELLIPSIS


def _utc_now() -> datetime:
    return datetime.now(UTC)


class EvidenceFactory:
    """Builds evidence refs for one trace, optionally within one analysis job.

    Every builder takes the stored value the ref points into, resolves the
    JSON Pointer against it, hashes what it finds and writes an excerpt. Pass
    ``excerpt`` to word the excerpt yourself; it is still cut to
    ``EXCERPT_LIMIT``.

    Raises:
        EvidenceError: From any builder, if the pointer names nothing or the
            value isn't plain JSON.
    """

    def __init__(
        self,
        trace_id: str,
        *,
        analysis_job_id: str | None = None,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        if not trace_id:
            raise EvidenceError("trace_id must not be empty")
        self.trace_id = trace_id
        self.analysis_job_id = analysis_job_id
        self._clock = clock

    def span_input(
        self,
        span_id: str,
        payload: Any,
        field_path: str = "",
        *,
        object_ref: str | None = None,
        excerpt: str | None = None,
    ) -> EvidenceRef:
        """Point into a span's input payload."""
        return self._build(
            SourceType.SPAN_INPUT,
            span_id,
            None,
            payload,
            field_path,
            object_ref,
            excerpt,
        )

    def span_output(
        self,
        span_id: str,
        payload: Any,
        field_path: str = "",
        *,
        object_ref: str | None = None,
        excerpt: str | None = None,
    ) -> EvidenceRef:
        """Point into a span's output payload."""
        return self._build(
            SourceType.SPAN_OUTPUT,
            span_id,
            None,
            payload,
            field_path,
            object_ref,
            excerpt,
        )

    def document(
        self,
        span_id: str,
        retrieval_output: Any,
        field_path: str,
        *,
        object_ref: str | None = None,
        excerpt: str | None = None,
    ) -> EvidenceRef:
        """Point at one retrieved document inside a retrieval span's output.

        The default excerpt is ``"<doc_id> (rank <rank>): <text>"`` when the
        document has those keys.
        """
        if not field_path:
            raise EvidenceError("a document ref must point at one document")
        if excerpt is None:
            excerpt = _document_excerpt(resolve_pointer(retrieval_output, field_path))
        return self._build(
            SourceType.DOCUMENT,
            span_id,
            None,
            retrieval_output,
            field_path,
            object_ref,
            excerpt,
        )

    def tool_response(
        self,
        span_id: str,
        tool_output: Any,
        field_path: str = "",
        *,
        object_ref: str | None = None,
        excerpt: str | None = None,
    ) -> EvidenceRef:
        """Point into a tool span's output."""
        return self._build(
            SourceType.TOOL_RESPONSE,
            span_id,
            None,
            tool_output,
            field_path,
            object_ref,
            excerpt,
        )

    def quality_signal(
        self, signal: SignalRecord, *, excerpt: str | None = None
    ) -> EvidenceRef:
        """Cite a signal's verdict as a whole.

        The default excerpt is ``"<check>: <verdict> (score s, confidence c)"``.
        """
        if excerpt is None:
            numbers = [f"confidence {signal.confidence:g}"]
            if signal.score is not None:
                numbers.insert(0, f"score {signal.score:g}")
            excerpt = f"{signal.check_name}: {signal.verdict} ({', '.join(numbers)})"
        return self._build(
            SourceType.QUALITY_SIGNAL,
            signal.span_id,
            signal.signal_id,
            signal.verdict_view(),
            "",
            None,
            excerpt,
        )

    def rule_result(
        self,
        signal: SignalRecord,
        field_path: str = "",
        *,
        excerpt: str | None = None,
    ) -> EvidenceRef:
        """Cite a specific finding inside a signal's ``details``."""
        if excerpt is None:
            finding = make_excerpt(resolve_pointer(signal.details, field_path))
            excerpt = f"{signal.check_name}: {finding}"
        return self._build(
            SourceType.RULE_RESULT,
            signal.span_id,
            signal.signal_id,
            signal.details,
            field_path,
            None,
            excerpt,
        )

    def metadata(
        self,
        span_id: str | None,
        row: Mapping[str, Any],
        field_path: str,
        *,
        excerpt: str | None = None,
    ) -> EvidenceRef:
        """Point at a span or trace field, such as a model name or a setting.

        ``row`` is the span row (or the trace row, with ``span_id`` None).
        Its ``input`` and ``output`` payloads are left out of the base value.
        """
        return self._build(
            SourceType.METADATA,
            span_id,
            None,
            metadata_base(row),
            field_path,
            None,
            excerpt,
        )

    def _build(
        self,
        source_type: SourceType,
        span_id: str | None,
        signal_id: str | None,
        base: Any,
        field_path: str,
        object_ref: str | None,
        excerpt: str | None,
    ) -> EvidenceRef:
        value = resolve_pointer(base, field_path)
        digest = content_hash(value)
        identity = "\x1f".join(
            [
                self.analysis_job_id or "",
                self.trace_id,
                source_type.value,
                span_id or "",
                signal_id or "",
                object_ref or "",
                field_path,
                digest,
            ]
        )
        return EvidenceRef(
            id="ev_" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:20],
            trace_id=self.trace_id,
            span_id=span_id,
            signal_id=signal_id,
            source_type=source_type,
            object_ref=object_ref,
            field_path=field_path,
            excerpt_or_summary=make_excerpt(value if excerpt is None else excerpt),
            content_hash=digest,
            analysis_job_id=self.analysis_job_id,
            created_at=self._clock(),
        )


def _document_excerpt(document: Any) -> str:
    if isinstance(document, Mapping) and isinstance(document.get("text"), str):
        label = str(document.get("doc_id", "document"))
        if "rank" in document:
            label += f" (rank {document['rank']})"
        return f"{label}: {document['text']}"
    return make_excerpt(document)
