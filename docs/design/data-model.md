# Data Model

## Entity relationships

```mermaid
erDiagram
  PROJECT ||--o{ API_KEY : has
  PROJECT ||--o{ TRACE : owns
  PROJECT ||--o{ DATASET : owns
  TRACE ||--|{ SPAN : contains
  SPAN ||--o{ SPAN_LINK : "produces (from)"
  SPAN ||--o{ SPAN_LINK : "consumes (to)"
  TRACE ||--o{ QUALITY_SIGNAL : has
  TRACE ||--o{ FLAG : has
  TRACE ||--o{ ANALYSIS_JOB : has
  ANALYSIS_JOB ||--o| DIAGNOSIS : produces
  DIAGNOSIS ||--o{ DIAGNOSIS_CLAIM : has
  DIAGNOSIS_CLAIM }o--o{ EVIDENCE_REF : cites
  DIAGNOSIS ||--o{ HUMAN_FEEDBACK : receives
  HUMAN_FEEDBACK ||--o| EVAL_CASE : creates
  DATASET ||--o{ EVAL_CASE : contains
  DATASET ||--o{ EVAL_RUN : "run as"
```

## Core schemas

=== "Trace"
    ```text
    id, project_id, external_trace_id?
    started_at, ended_at
    status: ok | error | incomplete            (operational)
    health: healthy | degraded | failed | unknown   (from detection)
    root_span_id, total_latency_ms
    total_input_tokens, total_output_tokens
    estimated_cost_usd: Decimal(12,6)
    pipeline_version, git_commit?, tags (JSONB)
    feedback_status: none | flagged | reviewed
    ```

=== "Span / SpanLink"
    ```text
    Span
    id, trace_id, parent_span_id?, name
    component_key        e.g. "rag.reranker" (stable across runs)
    type: llm | retrieval | reranker | tool | agent | transform | guardrail | custom
    started_at, ended_at, latency_ms
    status: ok | error | timeout | cancelled
    input_ref, output_ref, prompt_ref, raw_response_ref
    model_provider, model_name, prompt_version, component_version
    input_tokens, output_tokens, estimated_cost_usd
    error_type, error_message, attributes (JSONB)

    SpanLink
    from_span_id (producer), to_span_id (consumer)
    relation: consumes_output_of | retries | follows
    ```

=== "QualitySignal"
    ```text
    id, trace_id, span_id? (null for trace-level signals)
    detector_type: rule | statistic | decision_gate | llm_judge | user_flag
    check_name, verdict: pass | fail | review | unknown
    score, confidence (0..1)
    failure_family?, failure_category?   (from taxonomy.py)
    evidence_ids[], evaluator_version, created_at
    ```

=== "Diagnosis"
    ```text
    Diagnosis
    id, trace_id, analysis_job_id
    root_cause_span_id, root_cause_component_key
    candidate_causes [{span_id, score, rationale}]
    failure_family, failure_category, confidence
    explanation, explanation_pre_gate
    propagation_path [span_id]
    span_roles {span_id: healthy | root_cause | propagated | degraded | failed_output | unknown}
    grounded, human_status: unreviewed | confirmed | corrected | unsure
    explainer_model, analysis_version, created_at

    DiagnosisClaim
    id, diagnosis_id, text, evidence_ids[]
    status: supported | inference | unsupported_removed

    EvidenceRef
    id, trace_id, span_id?
    source_type: span_input | span_output | document | tool_response | quality_signal | rule_result | metadata
    field_path / object_ref, excerpt_or_summary, content_hash (sha256)
    ```

=== "EvalCase"
    ```text
    id, dataset_id, source_trace_id?
    input_fixture (object ref), expected_behavior
    expected_root_cause_component, expected_root_cause_span_type
    expected_failure_category, golden_output?, labels
    created_from: human_confirmed | injected_fault | curated | fixed_regression
    ```

=== "Supporting"
    ```text
    Project      : id, name, owner_user_id, capture_policy, retention_days
    ApiKey       : id, project_id, prefix (display only), key_hash (argon2id),
                   created_at, revoked_at   (see "API keys" below)
    Flag         : id, trace_id, span_id?, reason, source (user|api|detector), created_by
    AnalysisJob  : id, kind, target_id, state (queued|running|succeeded|failed|cancelled),
                   progress, stage, error, attempts, timestamps
    HumanFeedback: id, diagnosis_id, reviewer_id, decision (confirm|correct|unsure),
                   corrected_span_id?, corrected_category?, note
    Dataset      : id, project_id, name, kind (golden|failure|injected), version
    EvalRun      : id, dataset_id, pipeline_version, baseline_run_id?, job_id,
                   pass_count, fail_count, metrics, recommendation
    AuditLog     : id, project_id, actor_id, action, target, before, after
    ```

## Fault-injection record

```text
InjectedFault
fault_id, workload (document | rag | agent), fault_type
target_component_key, injection_parameters (JSONB)
expected_root_cause_component, expected_failure_category
expected_downstream_impact [component_key]
random_seed, split (dev | heldout)
```

## API keys

Project API keys authenticate ingestion. Management routes use the verified
Auth0 user subject as `owner_user_id`. See [console authentication](../deployment.md#console-authentication)
for setup and response codes.

### Token format

```text
ff_<key_id>.<secret>
```

| Part | Value |
|---|---|
| `ff_` | Fixed marker that makes tokens easy to recognize and redact. |
| `key_id` | The `api_keys.id` UUID in lowercase canonical form, with hyphens. |
| `secret` | 43 URL-safe Base64 characters from `secrets.token_urlsafe(32)` (256 random bits). |

`POST /v1/projects/{project_id}/api-keys` returns the full token once, in the
`api_key` field of the `201` response, with `Cache-Control: no-store`. The server
stores only an Argon2id hash of the secret in `key_hash`; it never stores the token
or the secret. `key_hash` uses a redacting column type, so SQLAlchemy logs show
`'<redacted>'` instead of the hash, in parameters and in DEBUG result rows.

### Lookup and revocation

1. Parse the bearer token. If it does not match the format, reject it.
2. Select the row with `id = key_id AND revoked_at IS NULL`. The UUID primary key
   identifies exactly one row.
3. Verify the secret against `key_hash`. Knowing a key ID is not enough to
   authenticate.

Any failure returns `401` with `WWW-Authenticate: Bearer`, without saying which
step failed. Every request reads PostgreSQL, so a revoked key is rejected on the
next request. If a verification cache is added later, its lifetime must keep
revocation within 60 seconds (KAN-41). `DELETE …/api-keys/{key_id}` sets
`revoked_at` once; repeated calls return `204` and keep the original timestamp.

### Prefix

`prefix` is `ff_` plus the first 8 hex digits of the key ID, for example
`ff_1a2b3c4d`. It is a display label for the settings UI, logs and support. It is
not unique, it is not used for lookup, and it is never enough to authenticate.

### Ingestion (KAN-39)

`POST /v1/ingest/batch` must declare `app.auth.require_ingestion_project` as a
dependency and use the project UUID it returns:

```python
@router.post("/v1/ingest/batch", status_code=status.HTTP_202_ACCEPTED)
def ingest_batch(
    batch: IngestBatch,
    project_id: Annotated[UUID, Depends(require_ingestion_project)],
    session: DatabaseSession,
) -> IngestBatchResponse:
    ...
```

- The dependency returns the UUID of the project that owns the key, or responds
  `401`. FastAPI caches dependencies per request, so the key lookup and the batch
  writes share the same `DatabaseSession`.
- Write the authenticated project UUID on every trace the batch creates or
  updates: the minimal trace row for spans that arrive before trace metadata, and
  the trace metadata upsert.
- Never take the project from the request body. The SDK's `Trace.project` is a
  client-supplied label, not an identity.
- Trace IDs are globally unique (an open team decision). Until that changes, the
  upsert must not modify a trace that belongs to another project: use
  `ON CONFLICT (id) DO UPDATE … WHERE traces.project_id = excluded.project_id`,
  and reject the batch when no row was written.

## API surface

| Method | Endpoint | Purpose | Tier |
|---|---|---|---|
| POST | `/v1/projects` | Create project | MVP |
| GET | `/v1/projects/{id}` | Project details and settings | MVP |
| POST / DELETE | `/v1/projects/{id}/api-keys[/{key_id}]` | Create (shown once) or revoke key | MVP |
| POST | `/v1/ingest/batch` | Idempotent upsert of traces, spans, links | MVP |
| POST | `/v1/traces/{id}/complete` | Trigger assembly and detection | MVP |
| GET | `/v1/traces`, `/v1/traces/{id}` | List / detail with spans, links, signals | MVP |
| POST | `/v1/traces/{id}/flags` | Flag a bad output | MVP |
| POST | `/v1/traces/{id}/analyses` | Start forensic analysis job | MVP |
| GET | `/v1/jobs/{id}` | Job status and progress | MVP |
| GET | `/v1/diagnoses`, `/v1/diagnoses/{id}` | Failures list / diagnosis detail with claims, evidence, roles | MVP |
| POST | `/v1/diagnoses/{id}/feedback` | Confirm / correct / unsure | MVP |
| POST | `/v1/eval-cases` | Create eval case | MVP |
| GET, POST | `/v1/datasets` | List / create datasets | MVP |
| POST, GET | `/v1/eval-runs[/{id}]` | Regression run and results | Target |
| GET | `/v1/analytics/overview` | Dashboard metrics | Stretch |
| POST | `/v1/exports` | Export diagnoses / results | Stretch |
| POST | `/v1/experiments` | Comparison experiment | Stretch |
| GET | `/health`, `/ready` | Liveness / readiness | MVP |
