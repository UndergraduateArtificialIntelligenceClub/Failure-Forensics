"""Evidence store: pointers to stored trace data that diagnoses cite (KAN-68).

The model is described in docs/design/evidence-model.md (KAN-29).

* ``encoding``: canonical JSON, content hashes and JSON Pointers.
* ``refs``: ``EvidenceRef`` and ``EvidenceFactory``, which builds one ref per
  source type.
* ``store``: ``EvidenceStore`` with lookup by trace and span, and ``verify``.
"""

from app.evidence.encoding import (
    EvidenceError,
    canonical_json,
    content_hash,
    escape_pointer_token,
    join_pointer,
    resolve_pointer,
)
from app.evidence.refs import (
    EXCERPT_LIMIT,
    EvidenceFactory,
    EvidenceRef,
    SignalRecord,
    SourceType,
    make_excerpt,
)
from app.evidence.store import EvidenceStore, InMemoryEvidenceStore, verify

__all__ = [
    "EXCERPT_LIMIT",
    "EvidenceError",
    "EvidenceFactory",
    "EvidenceRef",
    "EvidenceStore",
    "InMemoryEvidenceStore",
    "SignalRecord",
    "SourceType",
    "canonical_json",
    "content_hash",
    "escape_pointer_token",
    "join_pointer",
    "make_excerpt",
    "resolve_pointer",
    "verify",
]
