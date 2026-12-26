"""Canonical JSON, content hashes and JSON Pointers for evidence refs.

An evidence ref points at one value inside stored trace data, using a JSON
Pointer (RFC 6901), and records a hash of that value:

    content_hash = "sha256:" + sha256(canonical_json(resolve_pointer(base, path)))

``canonical_json`` is UTF-8 JSON with sorted keys and no whitespace, and with
non-ASCII characters kept as they are. In Python that is
``json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)``,
which is what the examples in docs/design/evidence-model.md were computed with.
Two values with the same content always hash the same, whatever their key
order.

Only JSON values can be hashed: dicts with string keys, lists, tuples,
strings, finite numbers, booleans and None. Anything else (datetimes,
Decimals, NaN, sets) raises ``EvidenceError`` instead of hashing a lossy
string form of it.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

__all__ = [
    "HASH_PREFIX",
    "EvidenceError",
    "canonical_json",
    "content_hash",
    "escape_pointer_token",
    "is_content_hash",
    "join_pointer",
    "resolve_pointer",
]

HASH_PREFIX = "sha256:"
_HASH_PATTERN = re.compile(r"^sha256:[0-9a-f]{64}$")
_ARRAY_INDEX = re.compile(r"^(0|[1-9][0-9]*)$")


class EvidenceError(ValueError):
    """Evidence can't be created, stored or resolved."""


def canonical_json(value: Any) -> bytes:
    """Encode a JSON value in canonical form, as UTF-8 bytes.

    Raises:
        EvidenceError: If ``value`` contains anything that isn't plain JSON.
    """
    _check_json(value, "")
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def content_hash(value: Any) -> str:
    """``sha256:`` plus the hex SHA-256 of ``canonical_json(value)``."""
    return HASH_PREFIX + hashlib.sha256(canonical_json(value)).hexdigest()


def is_content_hash(text: str) -> bool:
    """True if ``text`` looks like a value returned by ``content_hash``."""
    return bool(_HASH_PATTERN.fullmatch(text))


def _check_json(value: Any, where: str) -> None:
    # bool is an int subclass, so it passes the number check; that is fine.
    if value is None or isinstance(value, str | bool | int):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise EvidenceError(f"{where or 'value'}: {value!r} is not valid JSON")
        return
    if isinstance(value, Mapping):
        for key, item in value.items():
            if not isinstance(key, str):
                raise EvidenceError(
                    f"{where or 'value'}: object key {key!r} is not a string"
                )
            _check_json(item, f"{where}/{escape_pointer_token(key)}")
        return
    if isinstance(value, list | tuple):
        for index, item in enumerate(value):
            _check_json(item, f"{where}/{index}")
        return
    raise EvidenceError(
        f"{where or 'value'}: {type(value).__name__} is not a JSON value"
    )


def escape_pointer_token(token: str) -> str:
    """Escape one key for use in a JSON Pointer: ``~`` becomes ``~0``, ``/`` ``~1``."""
    return token.replace("~", "~0").replace("/", "~1")


def join_pointer(tokens: Iterable[str | int]) -> str:
    """Build a JSON Pointer from keys and list indexes.

    >>> join_pointer(["documents", 1, "doc_id"])
    '/documents/1/doc_id'
    """
    return "".join(f"/{escape_pointer_token(str(token))}" for token in tokens)


def resolve_pointer(document: Any, pointer: str) -> Any:
    """Return the value ``pointer`` names inside ``document`` (RFC 6901).

    ``""`` is the whole document. Each ``/``-separated token is an object key,
    or a list index written without leading zeros. The ``-`` token, which
    RFC 6901 reserves for "past the end", never names an existing value.

    Raises:
        EvidenceError: If the pointer is malformed or names nothing.
    """
    if pointer == "":
        return document
    if not pointer.startswith("/"):
        raise EvidenceError(f"JSON Pointer {pointer!r} must be empty or start with '/'")
    current = document
    walked = ""
    for raw in pointer[1:].split("/"):
        token = raw.replace("~1", "/").replace("~0", "~")
        walked += "/" + raw
        if isinstance(current, Mapping):
            if token not in current:
                raise EvidenceError(f"{walked!r}: no key {token!r}")
            current = current[token]
        elif isinstance(current, Sequence) and not isinstance(current, str):
            if not _ARRAY_INDEX.fullmatch(token):
                raise EvidenceError(f"{walked!r}: {token!r} is not a list index")
            index = int(token)
            if index >= len(current):
                raise EvidenceError(
                    f"{walked!r}: index {index} is out of range ({len(current)} items)"
                )
            current = current[index]
        else:
            raise EvidenceError(
                f"{walked!r}: can't step into a {type(current).__name__}"
            )
    return current
