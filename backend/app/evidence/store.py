"""Storing evidence refs and looking them up by trace and span.

``EvidenceStore`` is the interface the rest of the forensics code uses.
``InMemoryEvidenceStore`` implements it for tests and for single analysis runs;
a database-backed store (KAN-89) can implement the same four methods.

``verify`` is the check the grounding gate (KAN-105) runs: resolve the ref's
pointer in the current stored value and compare hashes.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import replace
from typing import Any, Protocol

from app.evidence.encoding import EvidenceError, content_hash, resolve_pointer
from app.evidence.refs import EvidenceRef

__all__ = ["EvidenceStore", "InMemoryEvidenceStore", "verify"]


class EvidenceStore(Protocol):
    """Where evidence refs live once created."""

    def add(self, ref: EvidenceRef) -> EvidenceRef:
        """Store ``ref`` and return the stored ref."""
        ...

    def get(self, evidence_id: str) -> EvidenceRef:
        """The ref with this ID. Raises ``KeyError`` if there is none."""
        ...

    def for_trace(self, trace_id: str) -> tuple[EvidenceRef, ...]:
        """Every ref for a trace, in the order they were added."""
        ...

    def for_span(self, trace_id: str, span_id: str) -> tuple[EvidenceRef, ...]:
        """Every ref that names this span, in the order they were added."""
        ...


class InMemoryEvidenceStore:
    """An ``EvidenceStore`` held in memory.

    Adding is idempotent: storing a ref whose ID is already present returns
    the stored ref. Two different refs with one ID would mean a bug in how
    refs are built, so that raises ``EvidenceError``.
    """

    def __init__(self, refs: Iterable[EvidenceRef] = ()) -> None:
        self._by_id: dict[str, EvidenceRef] = {}
        self._by_trace: dict[str, list[str]] = defaultdict(list)
        self._by_span: dict[tuple[str, str], list[str]] = defaultdict(list)
        self.add_all(refs)

    def add(self, ref: EvidenceRef) -> EvidenceRef:
        """Store ``ref``. See the class docstring for repeated IDs."""
        existing = self._by_id.get(ref.id)
        if existing is not None:
            # created_at may differ when the same evidence is built twice.
            if replace(existing, created_at=ref.created_at) != ref:
                raise EvidenceError(
                    f"evidence {ref.id!r} is already stored with different content"
                )
            return existing
        self._by_id[ref.id] = ref
        self._by_trace[ref.trace_id].append(ref.id)
        if ref.span_id is not None:
            self._by_span[(ref.trace_id, ref.span_id)].append(ref.id)
        return ref

    def add_all(self, refs: Iterable[EvidenceRef]) -> tuple[EvidenceRef, ...]:
        """Store several refs; returns them as stored."""
        return tuple(self.add(ref) for ref in refs)

    def get(self, evidence_id: str) -> EvidenceRef:
        """The ref with this ID. Raises ``KeyError`` if there is none."""
        return self._by_id[evidence_id]

    def for_trace(self, trace_id: str) -> tuple[EvidenceRef, ...]:
        """Every ref for a trace, in the order they were added."""
        return tuple(self._by_id[i] for i in self._by_trace.get(trace_id, ()))

    def for_span(self, trace_id: str, span_id: str) -> tuple[EvidenceRef, ...]:
        """Every ref that names this span, including its signals' refs."""
        return tuple(self._by_id[i] for i in self._by_span.get((trace_id, span_id), ()))

    def __len__(self) -> int:
        return len(self._by_id)

    def __contains__(self, evidence_id: object) -> bool:
        return evidence_id in self._by_id


def verify(ref: EvidenceRef, base_value: Any) -> bool:
    """True if ``ref`` still matches the stored data.

    ``base_value`` must be the same kind of value the ref was built from: the
    span's input or output payload, the retrieval or tool output, the signal's
    ``verdict_view()`` or ``details``, or ``metadata_base(row)``. Returns False
    if the pointer no longer resolves or the value has changed.
    """
    try:
        return content_hash(resolve_pointer(base_value, ref.field_path)) == (
            ref.content_hash
        )
    except EvidenceError:
        return False
