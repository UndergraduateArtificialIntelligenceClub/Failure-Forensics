"""Randomized property tests for evidence pointers and hashes (KAN-68).

Each seed builds a random JSON document with nested objects and lists,
awkward keys (``/``, ``~``, empty, unicode) and every scalar type, then checks
the rules evidence depends on. Seeds are fixed, so a failure reproduces:
``pytest tests/test_evidence_properties.py -k "seed-7"``.
"""

import copy
import json
import random
from datetime import UTC, datetime
from typing import Any

import pytest

from app.evidence.encoding import (
    canonical_json,
    content_hash,
    join_pointer,
    resolve_pointer,
)
from app.evidence.refs import EvidenceFactory
from app.evidence.store import verify

SEEDS = range(200)
KEYS = ["a", "b", "doc_id", "a/b", "m~n", "~1", "", " ", "rank", "émoji 🙂", "0", "-"]
NOW = datetime(2026, 11, 28, tzinfo=UTC)


def random_json(rng: random.Random, depth: int = 0) -> Any:
    kind = rng.random()
    if depth >= 4 or kind < 0.35:
        return rng.choice(
            [
                rng.randint(-1000, 1000),
                round(rng.uniform(-10, 10), rng.randint(0, 6)),
                rng.choice(KEYS),
                rng.choice([True, False, None]),
                "",
            ]
        )
    if kind < 0.7:
        keys = rng.sample(KEYS, rng.randint(0, 5))
        return {key: random_json(rng, depth + 1) for key in keys}
    return [random_json(rng, depth + 1) for _ in range(rng.randint(0, 4))]


def all_pointers(
    value: Any, tokens: tuple[str | int, ...] = ()
) -> list[tuple[str, Any]]:
    found = [(join_pointer(tokens), value)]
    if isinstance(value, dict):
        for key, item in value.items():
            found += all_pointers(item, (*tokens, key))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            found += all_pointers(item, (*tokens, index))
    return found


def shuffled(value: Any, rng: random.Random) -> Any:
    if isinstance(value, dict):
        items = list(value.items())
        rng.shuffle(items)
        return {key: shuffled(item, rng) for key, item in items}
    if isinstance(value, list):
        return [shuffled(item, rng) for item in value]
    return value


def document(seed: int) -> dict[str, Any]:
    rng = random.Random(seed)
    # "seed" guarantees at least one leaf, so every property has work to do.
    return {"payload": random_json(rng), "extra": random_json(rng), "seed": seed}


params = pytest.mark.parametrize("seed", SEEDS, ids=lambda seed: f"seed-{seed}")


@params
def test_every_pointer_resolves_to_its_value(seed: int) -> None:
    doc = document(seed)

    for pointer, value in all_pointers(doc):
        assert resolve_pointer(doc, pointer) == value


@params
def test_hash_ignores_key_order(seed: int) -> None:
    doc = document(seed)

    assert content_hash(shuffled(doc, random.Random(seed))) == content_hash(doc)


@params
def test_canonical_json_round_trips(seed: int) -> None:
    doc = document(seed)

    assert json.loads(canonical_json(doc)) == doc


@params
def test_every_ref_verifies_against_an_untouched_copy(seed: int) -> None:
    doc = document(seed)
    factory = EvidenceFactory("t", analysis_job_id="j", clock=lambda: NOW)

    refs = [factory.span_output("s", doc, pointer) for pointer, _ in all_pointers(doc)]

    copied = copy.deepcopy(doc)
    assert all(verify(ref, copied) for ref in refs)
    assert len({ref.id for ref in refs}) == len(refs)


@params
def test_changing_a_leaf_breaks_exactly_the_refs_that_cover_it(seed: int) -> None:
    doc = document(seed)
    rng = random.Random(seed + 1)
    leaves = [
        (p, v) for p, v in all_pointers(doc) if not isinstance(v, dict | list) and p
    ]
    assert leaves
    target, old = rng.choice(leaves)
    factory = EvidenceFactory("t", analysis_job_id="j", clock=lambda: NOW)
    refs = {p: factory.span_output("s", doc, p) for p, _ in all_pointers(doc)}

    changed = copy.deepcopy(doc)
    parent_pointer, _, last = target.rpartition("/")
    parent = resolve_pointer(changed, parent_pointer)
    key: Any = (
        int(last)
        if isinstance(parent, list)
        else last.replace("~1", "/").replace("~0", "~")
    )
    parent[key] = f"changed-{old!r}"

    for pointer, ref in refs.items():
        covers = target == pointer or target.startswith(pointer + "/") or pointer == ""
        assert verify(ref, changed) is not covers, pointer
