# Root-cause analysis design

| | |
|---|---|
| Status | Draft for review |
| Owner | T5 AI Forensics (Sashreek) |
| Reviewer | T1 (Pranav) |
| Jira | [KAN-28](https://pranav01.atlassian.net/browse/KAN-28) |
| GitHub | [Issue #8](https://github.com/UndergraduateArtificialIntelligenceClub/Failure-Forensics/issues/8) · [PR #10](https://github.com/UndergraduateArtificialIntelligenceClub/Failure-Forensics/pull/10) |
| Covers | Blueprint v1.1 §10.1 |

!!! note "AI use"
    Drafted with Claude (Claude Code) from the blueprint notes in this repository and the FF Confluence space. The owner reviews it and is responsible for it before T1 review.

This page defines how the forensics engine picks the root cause of a failed trace, which spans it labels as propagated or degraded, and how sure it is. It is the design for RCA v0 ([KAN-59](https://pranav01.atlassian.net/browse/KAN-59)) and RCA v1 ([KAN-81](https://pranav01.atlassian.net/browse/KAN-81)). The fixture traces it is tested against live in `backend/tests/fixtures/rca/`.

## Scope

RCA runs inside the analysis job that starts when a trace is flagged or fails ([KAN-77](https://pranav01.atlassian.net/browse/KAN-77)). It reads stored data and never calls a model. It does not:

- detect problems. Detectors (T4) write `QualitySignal`s, and RCA only combines them.
- write the explanation. That is the explainer ([KAN-93](https://pranav01.atlassian.net/browse/KAN-93)).
- check claims against evidence. That is the grounding gate ([KAN-105](https://pranav01.atlassian.net/browse/KAN-105)).
- rank candidates with the final score. That is [KAN-74](https://pranav01.atlassian.net/browse/KAN-74) and [KAN-86](https://pranav01.atlassian.net/browse/KAN-86). This page uses a placeholder.

## Inputs and output

| Input | Source | Used for |
|---|---|---|
| `Trace` | Ingestion (T2) | Root span, operational status |
| `Span` rows | Ingestion (T2) | Status, timing, parent, `component_key`, type |
| `SpanLink` rows | SDK `inputs_from` (T2) | Data-flow edges |
| `QualitySignal` rows | Detectors (T4) and user flags | How bad each span's output is |
| `Flag` rows | User or API (T3) | Which span to start from |

The output fills the RCA fields of `Diagnosis` ([KAN-89](https://pranav01.atlassian.net/browse/KAN-89)):

| Field | Meaning |
|---|---|
| `status` | `diagnosed`, `inconclusive` or `no_failure` |
| `root_cause_span_id`, `root_cause_component_key` | The chosen span |
| `failure_family`, `failure_category` | From the taxonomy, or null |
| `confidence` | 0 to 1, see step 9 |
| `candidate_causes` | Up to 3 `{span_id, score, rationale}` |
| `propagation_path` | Span IDs from the root cause to the failed output |
| `span_roles` | One role per span: `healthy`, `root_cause`, `propagated`, `degraded`, `failed_output`, `unknown` |
| `link_source` | New field. `links` if the path uses only recorded links, `fallback` if any edge was inferred |

## Three numbers per span

The algorithm reduces each span to three numbers.

- **Badness** `b(s)`, from 0 to 1. How bad this span's own output looks, from its signals and status. It is null when the span has no information.
- **Input badness** `b_in(s)`. The worst effective badness among the spans whose output `s` consumed.
- **Quality drop** `Δ(s) = b(s) − b_in(s)`. A high Δ means the span received good input and produced bad output, so it introduced the problem. A Δ near zero means it passed on a problem it was given.

"The earliest step that made things worse" from the blueprint becomes "the earliest span with a large Δ".

## Parameters

All numbers are first guesses. They get tuned on the dev split only ([KAN-117](https://pranav01.atlassian.net/browse/KAN-117), ADR-007).

| Name | Default | Meaning |
|---|---|---|
| θ (theta) | 0.5 | Minimum Δ for a root cause |
| ε (epsilon) | 0.1 | Δ above which an on-path span is `degraded` instead of `propagated` |
| τ (tau) | 0.2 | Badness at or above which a span counts as bad |
| Candidate minimum | 0.3 | Minimum Δ to appear in `candidate_causes` |
| Inconclusive below | 0.3 | Confidence below which the result is `inconclusive` |
| Fallback edge confidence | 0.5 | Confidence of an inferred edge |
| Detector weights | rule 1.0, statistic 0.6, decision_gate 0.8, llm_judge 0.8, user_flag 1.0 | How much each detector type counts |

In code these are `RcaParameters` (all but the detector weights, which arrive with v1). It rejects values outside 0 to 1, and orders that make no sense: ε must be below θ, the candidate minimum and τ must not exceed θ, and τ must be above 0. τ ≤ θ matters because a root cause has to count as bad to start a propagation path.

## Algorithm

### Step 1. Validate the trace

- Index spans by ID. A span whose `parent_span_id` is missing stays in the trace as a top-level span, and the result records a warning.
- Skip links that point from a span to itself or name a span that isn't in the trace, and record a warning. Merge duplicate links.
- If the edges contain a cycle, drop the lowest-confidence edge in the cycle and record a warning. If the edges tie, drop the edge into the span that started first. Repeat until no cycle is left.
- A trace with `status = incomplete` is still analysed, and the result records a warning.

### Step 2. Score each span

For each span, look at its signals with verdict `fail`, `review` or `pass`. Signals with verdict `unknown` are ignored, because a rule that could not run tells us nothing. Trace-level signals (`span_id` null) attach to the root span.

```text
b(s) = max( 1.0 if status in {error, timeout} else 0,
            max over fail/review signals of  weight(detector) × confidence × (1.0 for fail, 0.5 for review) )
```

If a span has no fail/review signal and no operational error, one or more `pass` signals establish `b(s) = 0`. If it has no signal at all, `b(s)` is null. A pass never offsets a fail or review: the maximum failure evidence still wins. This lets a downstream step prove that it produced a healthy output from bad input, which is the `doc-01` classification case.

### Step 3. Build the data-flow graph

Nodes are spans. Edges run from producer to consumer.

1. Every `SpanLink` with `relation = consumes_output_of` becomes an edge with confidence 1.0. `retries` and `follows` are not data flow and are skipped in v1.
2. Fallback F1. For a span with no incoming link, add an edge from the previous sibling under the same parent: the sibling that ended last at or before this span started. Confidence 0.5. The first child, or a child that overlaps all earlier siblings, has no previous sibling and becomes a source. Top-level spans count as siblings of each other.
3. Fallback F2. For a span with children but no incoming link from any child, add an edge from its last-ending child. Confidence 0.5. This connects the root span, whose output is the final answer, to the step that produced it.

Both fallbacks are computed once, before cycles are broken. The code is in `backend/app/forensics/graph.py`, described under [Code](#code).

### Step 4. Pick the start node

The start node is the failed output. Use the `span_id` on the flag if there is one, otherwise the trace's root span. Collect every ancestor of the start node along data-flow edges. Only ancestors can be causes.

### Step 5. Walk the graph

Go through spans in topological order (producers first):

```text
b_in(s)  = max(b_eff(p) for each producer p of s), or 0 if s has no producers
b_eff(s) = b(s) if b(s) is not null, else b_in(s)
Δ(s)     = b(s) − b_in(s), or null if b(s) is null
```

`b_eff` lets a span with no signals pass on what it received. Without it, a span with no detectors would look healthy and the next span would be blamed (fixture rag-04).

### Step 6. Choose the root cause

1. Qualifying spans are ancestors of the start node, other than the start node itself, with Δ ≥ θ, that are connected to the start node through bad spans: there is a chain of data-flow edges from the span to the start node on which every span has `b_eff ≥ τ`.
2. Drop any qualifying span that has another qualifying span among its ancestors. This keeps the earliest ones.

The connection rule stops an absorbed problem from being blamed. In A (bad) → H (proven healthy) → C (bad) → output, H shows that A's problem stopped there, so C is the cause of this failure and A only appears as a candidate. Without the rule, "earliest" would pick A and leave a hole in the propagation path. A span has to be *proven* healthy (`b = 0`, from pass signals) to absorb a problem. A span with no information passes on what it received, so it never breaks the chain.
3. If more than one remains (parallel branches), take the highest Δ. On a tie, take the one that comes first in topological order. The rest become candidates.
4. If nothing qualifies, the status is `inconclusive` when the start node or any ancestor is bad (b ≥ τ), and `no_failure` otherwise. A flagged trace is always bad, so it is never `no_failure`.

The start node can't be its own root cause. If the only bad span is the final output, we have no evidence about where the problem started, so the result is `inconclusive`. The evidence-sufficiency gate ([KAN-104](https://pranav01.atlassian.net/browse/KAN-104)) can then ask for more evidence.

### Step 7. Propagation path and roles

The propagation path is the chain the bad state travelled: the root cause, the start node, and every span that lies on a chain of bad spans (`b_eff ≥ τ`) from the root cause to the start node, in topological order.

| Role | Rule |
|---|---|
| `root_cause` | The span chosen in step 6 |
| `failed_output` | The start node |
| `degraded` | On the path, has its own signals, Δ > ε. It made things a bit worse. |
| `propagated` | On the path, has its own signals, Δ ≤ ε. It passed the problem on. |
| `unknown` | On the path with no signals of its own, or off the path but bad |
| `healthy` | Off the path and `b_eff < τ` |

A span downstream of the root cause is not automatically propagated. In doc-01 the classifier consumes the bad extraction, but its own output is correct, so it stays `healthy` and off the path.

### Step 8. Family and category

Take the root cause's `fail` or `review` signals that carry a `failure_category`, and use the one with the highest weight × confidence. If there are none and the root cause timed out, use `PIPELINE / TIMEOUT`. Otherwise leave both null so the DecisionGate ([KAN-91](https://pranav01.atlassian.net/browse/KAN-91)) can classify it.

### Step 9. Confidence, status and candidates

```text
confidence = Δ(root cause) × (weakest edge on the strongest path from the root cause to the start node)
```

With recorded links on every hop the second factor is 1.0. If any hop is inferred it is 0.5. If confidence falls below 0.3, the status becomes `inconclusive` but the root cause is still returned. The UI shows this as the inconclusive state in the KAN-31 wireframes, with the closest candidates.

Until KAN-74 defines the real score, `candidate_causes` holds the ancestors with Δ ≥ 0.3, sorted by Δ and then by start time, top 3.

## Worked example: the demo trace

Fixture `rag-01`. The retriever puts the right document at rank 2, the reranker moves it to rank 8, the top-5 cutoff drops it, and the generator answers "14 days" instead of "30 days".

```mermaid
flowchart LR
  QR[rag.query_rewrite<br>healthy] --> RT[rag.retriever<br>healthy]
  QR --> RR
  RT --> RR[rag.reranker<br>ROOT CAUSE]
  RR --> CB[rag.context_builder<br>propagated]
  CB --> GEN[rag.generator<br>degraded]
  GEN --> P[rag.pipeline<br>failed output]
```

| Span | Strongest signal | b | b_in | Δ | Role |
|---|---|---|---|---|---|
| `rag.query_rewrite` | judge pass | 0 | 0 | 0 | healthy |
| `rag.retriever` | judge pass (right doc at rank 2) | 0 | 0 | 0 | healthy |
| `rag.reranker` | rule fail 0.85, right doc moved 2 → 8 | 0.85 | 0 | **0.85** | root_cause |
| `rag.context_builder` | rule fail 0.8, right doc not in context | 0.8 | 0.85 | −0.05 | propagated |
| `rag.generator` | correctness rule fail 0.95 | 0.95 | 0.8 | 0.15 | degraded |
| `rag.pipeline` | user flag | 1.0 | 0.95 | 0.05 | failed_output |

Only the reranker passes θ = 0.5. Confidence is 0.85 × 1.0 = 0.85, and the category comes from the reranker's signal: `RETRIEVAL / RERANKING_FAILURE`.

Fixture `rag-06` is the same run without span links. Fallback edges rebuild the same chain, so the root cause and roles are unchanged, but confidence drops to 0.85 × 0.5 = 0.425 and `link_source` is `fallback`.

## RCA v0

KAN-59 ships first, before detectors exist. It uses the same steps with a simpler badness: `b(s)` is 1.0 for a span with status `error` or `timeout` or a user flag. Every other span has no information (null), not 0. A status of `ok` only says the step didn't crash, not that its output was good. A `cancelled` span is not an operational failure either.

Because spans without information pass on what they received (step 5), v0 finds the earliest operational error on the way to the failed output, even with `ok` steps in between. Those in-between steps get the role `unknown`. v0 never labels a span `degraded`, because its drops are always 0 or 1.

v0 finds operational failures (rag-04) and reports no failure on healthy traces (rag-05). On the semantic fixtures it returns `inconclusive`, because nothing errored. On doc-03 it blames summarization, the earliest span that errored, while the cause is the extraction step's bad output. That is the case for v1.

## Code

### Data-flow graph (KAN-44)

`backend/app/forensics/graph.py` builds the graph from steps 1 and 3. Everything after it in the algorithm walks this graph.

```python
from app.forensics.graph import build_data_flow_graph

graph = build_data_flow_graph(spans, links)

graph.ancestors(root_span_id)  # step 4: every span the failed output depends on
graph.topological_order()      # step 5: producers first, ties broken by start time
graph.producers(span_id)       # spans whose output span_id consumed
graph.incoming(span_id)        # the same, as Edge objects with confidence and source
graph.edge(producer, consumer) # one Edge, or None
graph.has_fallback_edges       # feeds link_source in step 9
graph.warnings                 # what the builder had to repair
```

**Inputs.** Any span objects with `span_id`, `parent_span_id`, `started_at` and `ended_at`, and any link objects with `from_span_id`, `to_span_id` and `relation`. The SDK contract models and the ingestion models fit as they are. Database rows use `id` instead of `span_id`, so wrap them in `SpanNode` (and links in `DataLink`). Timestamps must be all timezone-aware or all naive.

**Edges.** Each `Edge` has a `producer`, a `consumer`, a `confidence` and a `source`:

| `source` | Rule | Confidence |
|---|---|---|
| `link` | A recorded `consumes_output_of` link | 1.0 |
| `sibling_order` | Fallback F1 | `fallback_confidence`, 0.5 by default |
| `last_child` | Fallback F2 | `fallback_confidence` |

`fallback_confidence` must be above 0 and below 1, so a fallback edge is always weaker than a link.

**Repairs.** The builder fixes messy input instead of failing, and lists each fix in `graph.warnings`:

| `code` | Cause | What happens |
|---|---|---|
| `missing_parent` | `parent_span_id` names a span that isn't in the trace | The span becomes top-level |
| `self_link` | A link from a span to itself | The link is skipped |
| `dangling_link` | A link names a span that isn't in the trace | The link is skipped |
| `cycle_broken` | The edges form a cycle | The weakest edge is removed and kept in `graph.dropped_edges` |

It raises `ValueError` only for input it can't order: duplicate span IDs, a span that ends before it starts, or a `fallback_confidence` out of range.

**Guarantees.** The graph is always acyclic. The result doesn't depend on the order of the input spans or links. Duplicate links merge into one edge, and a repeated bad link gives one warning.

**Cycle tie-break.** Remove the edge with the lowest confidence. On a tie, remove the edge into the span that started first, then the edge out of the span that started first.

**Tests.** Run with `cd backend && pytest tests/test_forensics_graph*.py`.

| File | What it checks |
|---|---|
| `test_forensics_graph.py` | One or more hand-built traces per rule: links, both fallbacks and their tie-breaks, repairs, cycles, queries, input types |
| `test_forensics_graph_properties.py` | Nine properties on 400 seeded random traces: acyclic order, confidences, every valid link kept or dropped for a cycle, F1 and F2 applied exactly when the rules say, ancestor/descendant consistency, one warning per problem, and input-order independence. A last test fails if the generator stops producing any edge source or warning code. |
| `test_forensics_graph_fixtures.py` | The nine RCA fixtures: clean graphs that reach the root, no fallback edges where links exist, and rag-06 rebuilt from fallbacks in the same order as rag-01 |

### RCA engine and v0 (KAN-59)

`backend/app/forensics/engine.py` implements steps 4 to 9 and the v0 scoring. Call it through the interface:

```python
from app.forensics.rca import RcaParameters, RcaVersion, analyze_trace

result = analyze_trace(trace, version=RcaVersion.V0)
result.status               # diagnosed, inconclusive or no_failure
result.root_cause_span_id   # None unless a root cause was found
result.propagation_path     # span IDs, root cause first, failed output last
result.span_roles           # one SpanRole per span ID
result.candidate_causes     # up to max_candidates, biggest drop first
result.warnings             # repairs the graph builder made (step 1)

analyze_trace(trace, version=RcaVersion.V0, parameters=RcaParameters(inconclusive_below=0.6))
```

**How versions plug in.** `locate_root_cause(trace, badness, parameters, categorize)` runs steps 4 to 9 for any version. A version supplies two functions: a step 2 scorer that returns badness per span ID (`v0_badness`), and a step 8 rule that returns family and category for the chosen span (`v0_category`). KAN-81 adds a v1 scorer that reads every signal with the detector weights, and a v1 category rule that reads the root cause's signals. Steps 4 to 9 stay as they are. `RcaVersion.V1` raises `NotImplementedError` until then.

**v0 in short.** Errors, timeouts and flags are bad (1.0). Everything else has no information. A timeout's category is `PIPELINE / TIMEOUT`. Any other error is left uncategorised for the DecisionGate (KAN-91).

**Candidates.** Until KAN-74 and KAN-86 define the ranking score, candidates are the ancestors with a drop of at least the candidate minimum, ordered by drop and then by data-flow order. The rationale names the component, the drop and its reason, for example `rag.retriever: quality drop 1.00 (status timeout)`.

**Tests.** Run with `cd backend && pytest tests/test_rca_v0*.py tests/test_rca_expected_results.py`.

| File | What it checks |
|---|---|
| `test_rca_v0.py` | Hand-built traces for each rule: v0 scoring, earliest error, absorbed errors (with a scorer that proves a span healthy), parallel errors, flags on a span, the failed output never being its own cause, paths and roles, timeout category, fallback confidence, inconclusive thresholds, candidates, warnings, and parameter validation |
| `test_rca_v0_properties.py` | Eight properties on 300 seeded random traces with random statuses, links and flags: `no_failure` exactly when nothing relevant is bad, the root cause is an earliest error or flag, roles are complete, the path is ordered from cause to output, confidence matches the path strength, candidates are sorted ancestors, and the result doesn't depend on input order. A last test fails if the generator stops producing any status. |
| `test_rca_v0_fixtures.py` | What v0 returns on every fixture. On the two fixtures with explicit errors it returns the earliest error span (the KAN-59 acceptance criterion). It solves rag-04, blames summarization on doc-03 (the known v0 limit), finds no failure in rag-05, and is inconclusive on the six semantic failures. |
| `test_rca_expected_results.py` | From KAN-45. The v0 cases now assert: rag-04 and rag-05 pass, and the seven fixtures that need v1 are strict xfail under v0. |

## Code

### Data-flow graph (KAN-44)

`backend/app/forensics/graph.py` builds the graph from steps 1 and 3. Everything after it in the algorithm walks this graph.

```python
from app.forensics.graph import build_data_flow_graph

graph = build_data_flow_graph(spans, links)

graph.ancestors(root_span_id)  # step 4: every span the failed output depends on
graph.topological_order()      # step 5: producers first, ties broken by start time
graph.producers(span_id)       # spans whose output span_id consumed
graph.incoming(span_id)        # the same, as Edge objects with confidence and source
graph.edge(producer, consumer) # one Edge, or None
graph.has_fallback_edges       # feeds link_source in step 9
graph.warnings                 # what the builder had to repair
```

**Inputs.** Any span objects with `span_id`, `parent_span_id`, `started_at` and `ended_at`, and any link objects with `from_span_id`, `to_span_id` and `relation`. The SDK contract models and the ingestion models fit as they are. Database rows use `id` instead of `span_id`, so wrap them in `SpanNode` (and links in `DataLink`). Timestamps must be all timezone-aware or all naive.

**Edges.** Each `Edge` has a `producer`, a `consumer`, a `confidence` and a `source`:

| `source` | Rule | Confidence |
|---|---|---|
| `link` | A recorded `consumes_output_of` link | 1.0 |
| `sibling_order` | Fallback F1 | `fallback_confidence`, 0.5 by default |
| `last_child` | Fallback F2 | `fallback_confidence` |

`fallback_confidence` must be above 0 and below 1, so a fallback edge is always weaker than a link.

**Repairs.** The builder fixes messy input instead of failing, and lists each fix in `graph.warnings`:

| `code` | Cause | What happens |
|---|---|---|
| `missing_parent` | `parent_span_id` names a span that isn't in the trace | The span becomes top-level |
| `self_link` | A link from a span to itself | The link is skipped |
| `dangling_link` | A link names a span that isn't in the trace | The link is skipped |
| `cycle_broken` | The edges form a cycle | The weakest edge is removed and kept in `graph.dropped_edges` |

It raises `ValueError` only for input it can't order: duplicate span IDs, a span that ends before it starts, or a `fallback_confidence` out of range.

**Guarantees.** The graph is always acyclic. The result doesn't depend on the order of the input spans or links. Duplicate links merge into one edge, and a repeated bad link gives one warning.

**Cycle tie-break.** Remove the edge with the lowest confidence. On a tie, remove the edge into the span that started first, then the edge out of the span that started first.

**Tests.** Run with `cd backend && pytest tests/test_forensics_graph*.py`.

| File | What it checks |
|---|---|
| `test_forensics_graph.py` | One or more hand-built traces per rule: links, both fallbacks and their tie-breaks, repairs, cycles, queries, input types |
| `test_forensics_graph_properties.py` | Nine properties on 400 seeded random traces: acyclic order, confidences, every valid link kept or dropped for a cycle, F1 and F2 applied exactly when the rules say, ancestor/descendant consistency, one warning per problem, and input-order independence. A last test fails if the generator stops producing any edge source or warning code. |
| `test_forensics_graph_fixtures.py` | The nine RCA fixtures: clean graphs that reach the root, no fallback edges where links exist, and rag-06 rebuilt from fallbacks in the same order as rag-01 |

## Fixture traces

Nine fixtures, six RAG and three document. Each has an expected root cause, category, path and roles. The format is described in the fixture README.

| Fixture | Fault | Expected root cause | Category | What it tests |
|---|---|---|---|---|
| rag-01 | Reranker demotes the right doc | `rag.reranker` | RETRIEVAL / RERANKING_FAILURE | The demo case |
| rag-02 | Right doc removed from the index | `rag.retriever` | RETRIEVAL / RETRIEVAL_MISS | Long propagation, `unknown` verdict ignored |
| rag-03 | `top_k` changed from 5 to 1 | `rag.context_builder` | CONFIGURATION / PARAMETER_REGRESSION | Category picked from the strongest categorised signal |
| rag-04 | Vector store timeout | `rag.retriever` | PIPELINE / TIMEOUT | Operational error, span with no signals on the path, v0 case |
| rag-05 | None | none | none | No false positive |
| rag-06 | Same as rag-01, no links | `rag.reranker` | RETRIEVAL / RERANKING_FAILURE | Fallback edges, lower confidence |
| doc-01 | Extraction invents a customer name | `doc.extraction` | MODEL / HALLUCINATION | Fan-out, correct downstream step stays healthy |
| doc-02 | Summary leaves out the amount | `doc.summarization` | MODEL / INSTRUCTION_FAILURE | Root cause at the last step |
| doc-03 | Amount emitted as a string | `doc.extraction` | PIPELINE / SCHEMA_FAILURE | Error raised one step after the cause, v0 fails |

The signals in the fixtures are hand-written stand-ins for detector output, so RCA can be tested before T4's detectors land.

`backend/tests/test_rca_fixtures.py` validates all nine fixtures, their IDs, links, dotted component keys, taxonomy values, expected paths and span roles. It also locks the pass-only badness rule used by `doc-01`.

### RCA interface and expected results (KAN-45)

`backend/app/forensics/rca.py` fixes the engine's interface so the expected results can be tested before the engine exists:

```python
from app.forensics.rca import RcaVersion, analyze_trace

result = analyze_trace(trace, version=RcaVersion.V1)  # RcaTrace in, RcaResult out
```

| Type | Holds |
|---|---|
| `RcaTrace` | `trace_id`, `root_span_id`, and tuples of `RcaSpan`, `RcaLink`, `RcaSignal` and `RcaFlag`. Rejects duplicate span IDs and references to unknown spans. |
| `RcaSpan` | `span_id`, `parent_span_id`, `component_key`, `span_type`, `status`, `started_at`, `ended_at`. It has the fields the data-flow graph reads, so it can go straight into `build_data_flow_graph`. |
| `RcaSignal` | `detector_type`, `check_name`, `verdict`, `confidence`, `score` and an optional taxonomy family and category. `span_id` is None for a trace-level signal. |
| `RcaResult` | The output fields listed under [Inputs and output](#inputs-and-output): `status`, root cause span and component key, family, category, `confidence`, `link_source`, `propagation_path` and `span_roles` (both by span ID), `candidate_causes`. |

`RcaResult` also carries `warnings`: the repairs the data-flow graph builder made. Thresholds come from `RcaParameters`, described under [Parameters](#parameters).

RCA v0 is implemented (KAN-59, see [RCA engine and v0](#rca-engine-and-v0-kan-59)). v1 raises `NotImplementedError` until KAN-81. `backend/tests/test_rca_expected_results.py` runs `analyze_trace` on all nine fixtures under both versions. The v1 cases report xfail until v1 exists, then start asserting. The fixture README explains the rules and how to add a fixture.

## Interfaces with other roles

| With | What RCA needs or provides |
|---|---|
| T2 SDK and ingestion | `consumes_output_of` links between steps. A link from the step that produces the final answer to the root span would avoid fallback F2. |
| T4 Detection | Signals with `failure_family` and `failure_category` where the detector knows them. A `details` field on `QualitySignal` (see open questions). Agreement on detector weights. |
| T3 Backend | `Diagnosis` fields above, plus the new `link_source` (KAN-89). |
| T5 Evidence (KAN-29) | Each signal and role decision becomes an `EvidenceRef` that the explainer can cite. See the evidence and claim model page. |
| T6 Frontend | Role colours come from `span_roles`. `inconclusive` maps to the inconclusive screen. |
| T7 Benchmarks | Each `InjectedFault` records the expected `component_key` and category, using the same names as these fixtures. |

## Decisions and open questions

1. **Component key format — decided.** Dotted keys (`rag.reranker`, `doc.extraction`) are canonical across RCA, benchmarks and eval cases. Span IDs remain run-specific and are never used as benchmark labels.
2. **Expected categories per fault.** Some are judgement calls: omitted amount as `INSTRUCTION_FAILURE`, top-k cutoff as `PARAMETER_REGRESSION`, vector store timeout as `PIPELINE / TIMEOUT` rather than `DEPENDENCY_FAILURE`. For T4, who owns the taxonomy (KAN-26), and T7.
3. **Defaults.** θ, ε, τ and the detector weights are guesses. They get tuned on the dev split only.
4. **Max of fails.** Pass signals never offset a fail. That is simple and explainable, but a span with one weak fail and three strong passes still scores high. Worth revisiting once real detectors exist.
5. **Root span as the final output.** We treat the root span's output as the answer and connect it to its last child if no link exists. T2 could have the SDK link it automatically.
6. **`QualitySignal.details`.** The fixtures add a free-form `details` object (for example `rank_before`, `rank_after`) so evidence can point at the specific finding. The current data model has no such field. For T4 and T1.
7. **Benchmark A extraction.** In PR #6 the extraction step only cleans whitespace, but the planned faults (hallucinated entity, omitted amount) need it to extract fields. The document fixtures assume field extraction. For T7.
8. **Parallel causes.** When two branches both qualify we report one root cause and keep the other as a candidate. A diagnosis with two root causes would need changes to the data model.
