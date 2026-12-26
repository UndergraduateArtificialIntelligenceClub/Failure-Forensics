"""Canonical JSON, content hashes and JSON Pointers (KAN-68)."""

import hashlib
from collections import OrderedDict
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest

from app.evidence.encoding import (
    EvidenceError,
    canonical_json,
    content_hash,
    escape_pointer_token,
    is_content_hash,
    join_pointer,
    resolve_pointer,
)

# ------------------------------------------------------------ canonical JSON


def test_canonical_json_sorts_keys_and_drops_whitespace() -> None:
    assert canonical_json({"b": 1, "a": [1, 2, {"d": None, "c": True}]}) == (
        b'{"a":[1,2,{"c":true,"d":null}],"b":1}'
    )


def test_canonical_json_ignores_key_order() -> None:
    first = OrderedDict([("x", 1), ("y", 2)])
    second = OrderedDict([("y", 2), ("x", 1)])

    assert canonical_json(first) == canonical_json(second)


def test_canonical_json_keeps_non_ascii_as_utf8() -> None:
    assert canonical_json("Zürich · 東京") == '"Zürich · 東京"'.encode()


def test_tuples_encode_like_lists() -> None:
    assert canonical_json((1, "a")) == canonical_json([1, "a"])


@pytest.mark.parametrize(
    "value",
    [
        float("nan"),
        float("inf"),
        {"a": float("-inf")},
        datetime(2026, 1, 1, tzinfo=UTC),
        Decimal("1.50"),
        {1, 2},
        {1: "not a string key"},
        [object()],
    ],
    ids=[
        "nan",
        "inf",
        "nested -inf",
        "datetime",
        "decimal",
        "set",
        "int key",
        "object",
    ],
)
def test_non_json_values_are_rejected(value: Any) -> None:
    with pytest.raises(EvidenceError):
        canonical_json(value)


def test_rejection_names_where_the_bad_value_is() -> None:
    with pytest.raises(EvidenceError, match="/a~1b/1"):
        canonical_json({"a/b": [1, Decimal(2)]})


# ---------------------------------------------------------------- hashes


def test_content_hash_is_sha256_of_canonical_json() -> None:
    value = {"rank": 8, "doc_id": "kb_annual_refund"}
    expected = hashlib.sha256(b'{"doc_id":"kb_annual_refund","rank":8}').hexdigest()

    assert content_hash(value) == f"sha256:{expected}"
    assert is_content_hash(content_hash(value))


def test_known_hash_of_a_scalar() -> None:
    # The illustrative tool_response example in docs/design/evidence-model.md.
    assert content_hash(15000) == (
        "sha256:d4c999ae43633bd2036188d2bca68e1be8202b2cc1f3a1c42a728eaff7d2483d"
    )


def test_different_values_hash_differently() -> None:
    assert content_hash({"rank": 2}) != content_hash({"rank": 8})
    assert content_hash("8") != content_hash(8)
    assert content_hash([1, 2]) != content_hash([2, 1])


@pytest.mark.parametrize(
    "text",
    ["", "sha256:", "sha256:" + "0" * 63, "sha1:" + "0" * 64, "sha256:" + "G" * 64],
)
def test_malformed_hashes_are_recognised(text: str) -> None:
    assert not is_content_hash(text)


# ------------------------------------------------------- JSON Pointer (RFC 6901)

# The example document from RFC 6901 section 5.
RFC_DOCUMENT: dict[str, Any] = {
    "foo": ["bar", "baz"],
    "": 0,
    "a/b": 1,
    "c%d": 2,
    "e^f": 3,
    "g|h": 4,
    "i\\j": 5,
    'k"l': 6,
    " ": 7,
    "m~n": 8,
}


@pytest.mark.parametrize(
    ("pointer", "expected"),
    [
        ("", RFC_DOCUMENT),
        ("/foo", ["bar", "baz"]),
        ("/foo/0", "bar"),
        ("/", 0),
        ("/a~1b", 1),
        ("/c%d", 2),
        ("/e^f", 3),
        ("/g|h", 4),
        ("/i\\j", 5),
        ('/k"l', 6),
        ("/ ", 7),
        ("/m~0n", 8),
    ],
)
def test_rfc_6901_examples(pointer: str, expected: Any) -> None:
    assert resolve_pointer(RFC_DOCUMENT, pointer) == expected


@pytest.mark.parametrize(
    ("pointer", "message"),
    [
        ("foo", "must be empty or start with '/'"),
        ("/missing", "no key 'missing'"),
        ("/foo/2", "index 2 is out of range"),
        ("/foo/01", "not a list index"),
        ("/foo/-", "not a list index"),
        ("/foo/x", "not a list index"),
        ("/foo/0/0", "can't step into a str"),
        ("/a~1b/x", "can't step into a int"),
    ],
)
def test_bad_pointers_raise(pointer: str, message: str) -> None:
    with pytest.raises(EvidenceError, match=message):
        resolve_pointer(RFC_DOCUMENT, pointer)


def test_tilde_is_unescaped_after_slash() -> None:
    # "~01" must decode to "~1", not to "/": the order of unescaping matters.
    assert resolve_pointer({"~1": "right", "/": "wrong"}, "/~01") == "right"


def test_tuples_can_be_indexed() -> None:
    assert resolve_pointer({"t": ("a", "b")}, "/t/1") == "b"


@pytest.mark.parametrize("key", ["plain", "a/b", "m~n", "~1", "~/~", "", " "])
def test_escaping_round_trips(key: str) -> None:
    document = {key: "value"}

    assert resolve_pointer(document, "/" + escape_pointer_token(key)) == "value"


def test_join_pointer_builds_paths_from_keys_and_indexes() -> None:
    assert join_pointer(["documents", 1, "doc_id"]) == "/documents/1/doc_id"
    assert join_pointer(["a/b", "m~n"]) == "/a~1b/m~0n"
    assert join_pointer([]) == ""
