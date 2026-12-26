# RCA fixture traces

Hand-built traces with a known root cause, for testing the root-cause engine before the detectors and benchmark apps exist. They come from [KAN-28](https://pranav01.atlassian.net/browse/KAN-28). [KAN-45](https://pranav01.atlassian.net/browse/KAN-45) turns them into pytest cases. The algorithm they test is described in `docs/design/rca-algorithm.md`.

## Files

| Fixture | Workload | Root cause | Category | What it tests |
|---|---|---|---|---|
| `rag-01-reranker-demotes-relevant-doc` | RAG | `rag.reranker` | RETRIEVAL / RERANKING_FAILURE | The demo case. Root cause in the middle of the chain. |
| `rag-02-relevant-doc-missing` | RAG | `rag.retriever` | RETRIEVAL / RETRIEVAL_MISS | Bad state carried through four later steps. A rule that returns `unknown` is ignored. |
| `rag-03-topk-cutoff-drops-relevant-doc` | RAG | `rag.context_builder` | CONFIGURATION / PARAMETER_REGRESSION | Category comes from the strongest signal that has one. |
| `rag-04-retriever-timeout` | RAG | `rag.retriever` | PIPELINE / TIMEOUT | Operational error. A span with no signals on the path gets `unknown`. RCA v0 must pass this one. |
| `rag-05-healthy` | RAG | none | none | No failure. RCA must not invent a root cause. |
| `rag-06-reranker-demotes-no-links` | RAG | `rag.reranker` | RETRIEVAL / RERANKING_FAILURE | Same run as rag-01 with no span links. Fallback edges give the same answer at lower confidence. |
| `doc-01-hallucinated-entity` | Document | `doc.extraction` | MODEL / HALLUCINATION | Fan-out. A downstream step that stays correct is `healthy`, not `propagated`. |
| `doc-02-summary-omits-amount` | Document | `doc.summarization` | MODEL / INSTRUCTION_FAILURE | Root cause at the last step. Healthy upstream steps are not blamed. |
| `doc-03-schema-violation` | Document | `doc.extraction` | PIPELINE / SCHEMA_FAILURE | The exception surfaces one step later than the cause. RCA v0 gets this wrong by design. |

## Format

One JSON object per file, `fixture_format: 1`.

| Key | Contents |
|---|---|
| `fixture_id`, `workload`, `description` | What the fixture is and why it exists. |
| `fault` | The injected fault (`fault_type`, `target_component_key`, `injection_parameters`), or `null` for the healthy trace. A subset of `InjectedFault`. |
| `trace` | One `Trace` row, with fields from `docs/design/data-model.md`. |
| `spans` | `Span` rows. `input` and `output` are inline JSON instead of `input_ref` / `output_ref`, so the files stay readable. A loader writes them to object storage or inlines them. |
| `links` | `SpanLink` rows (`from_span_id` is the producer, `to_span_id` is the consumer). |
| `signals` | `QualitySignal` rows. Hand-written stand-ins for what the detectors (KAN-42 to KAN-80) will produce, so RCA can be tested on its own. `details` is a proposed new field, see the design doc. |
| `flags` | `Flag` rows. Each user flag also appears in `signals` as a `user_flag` signal on the root span. |
| `expected` | The answer, keyed by `component_key` so it doesn't depend on span IDs. |

`expected` contains:

- `status`: `diagnosed`, `inconclusive` or `no_failure`.
- `min_rca_version`: `v0` if RCA v0 (KAN-59, earliest operational error) should already pass, otherwise `v1` (KAN-81).
- `root_cause_component`, `root_cause_span_type`, `failure_family`, `failure_category`.
- `propagation_path`: component keys from the root cause to the failed output, in data-flow order.
- `span_roles`: one role per component key.
- `link_source`: `links` if the path uses only recorded span links, `fallback` if any edge was inferred.
- `confidence_range`: `[low, high]` bounds rather than an exact number, because the confidence formula will be tuned.

IDs, timestamps and costs are made up but consistent. Trace IDs are 32 hex characters and span IDs are 16, matching OpenTelemetry. All data is synthetic.

## Tests that use these files

| File | What it does |
|---|---|
| `backend/tests/test_rca_fixtures.py` | Checks the raw JSON: IDs, links, dotted component keys, taxonomy values, expected paths and roles. |
| `backend/tests/rca_fixture_support.py` | Loads a fixture into an `RcaTrace` (the RCA engine's input) and an `ExpectedRca`, and compares an `RcaResult` with the expectation. Not a test file itself. |
| `backend/tests/test_rca_fixture_loader.py` | Every fixture loads without losing a record, and a broken file fails with a message naming the file and field. |
| `backend/tests/test_rca_expected_results.py` | Runs `analyze_trace` on every fixture with RCA v0 and v1 and checks the result. Also tests the comparison code itself. |

Run them with `cd backend && pytest tests/test_rca_*.py`.

### Loading a fixture

```python
from rca_fixture_support import FIXTURE_DIR, load_fixture

from app.forensics.rca import RcaVersion

fixture = load_fixture(FIXTURE_DIR / "rag-01-reranker-demotes-relevant-doc.json")
fixture.trace  # RcaTrace: spans, links, signals, flags
fixture.expected.root_cause_component  # "rag.reranker"
fixture.span_id_for("rag.reranker")  # the span ID behind a component key
fixture.applies_to(RcaVersion.V0)  # False: this one needs v1
```

The loader converts the data-model field names used in the JSON (`id`, `type`) into the RCA input types (`span_id`, `span_type`). Enum values are checked against the taxonomy and the RCA enums, and timestamps must carry a timezone. Anything wrong raises `FixtureFormatError`, starting with the file name.

### What gets checked

`compare(fixture, result, version)` returns a list of problems, empty when the result matches:

- **RCA v0** is checked on `status` and the root-cause component only.
- **RCA v1** is also checked on the root cause's span type, family, category, `propagation_path` and every span role. Unless the expected status is `no_failure`, it is checked on `link_source` and on confidence falling inside `confidence_range` (bounds included).
- Either way, `root_cause_component_key` must agree with `root_cause_span_id`.

### Before and after the engine exists

RCA v0 (KAN-59) is implemented, so the v0 cases assert: rag-04 and rag-05 pass. v1 raises `NotImplementedError` until KAN-81, and its cases report as **xfail** with that story's key. Once v1 is implemented, those tests start asserting with no change to the test file.

`backend/tests/test_rca_v0_fixtures.py` also records what v0 returns on each fixture it isn't meant to solve: `inconclusive` on the six semantic failures, and summarization (the step that raised) on doc-03.

A fixture whose `min_rca_version` is later than the version under test is marked `xfail(strict=True)`. Today that is every fixture except rag-04 and rag-05 under v0. If v0 ever gets one of those right, the test fails as **XPASS**, which means that fixture's `min_rca_version` should be lowered to `v0`.

`span_roles` for `propagated` versus `degraded` depends on the provisional threshold ε. Expect to update those two values when the thresholds are tuned (KAN-117).

### Adding a fixture

1. Copy the closest existing file and give it a new `fixture_id`, which must match the file name.
2. Keep component keys dotted and unique within the file, and give every component a role in `expected.span_roles`.
3. Set `min_rca_version` to `v0` only if the root cause has an explicit `error` or `timeout` status.
4. Run `pytest tests/test_rca_*.py`. The loader and `test_rca_fixtures.py` catch format mistakes. The comparison self-tests confirm the expectation is consistent.
