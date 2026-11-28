# OpenAPI v1 contract and mock server

**Jira:** [KAN-35](https://pranav01.atlassian.net/browse/KAN-35)

The versioned API contract is committed at `openapi/openapi-v1.json`. It covers
all MVP operations in the data-model API table, including projects and API keys,
ingestion, traces, analysis jobs, diagnoses, feedback, evaluation cases, datasets,
and service health.

Every `/v1` endpoint requires the project API key, sent as a bearer token in
the `Authorization` header. `/health` and `/ready` are open so load balancers
and orchestrators can probe them without a key (blueprint section 13). The local
mock documents the security scheme but accepts requests without a credential so
frontend development does not need a real key.

## Errors

Every non-validation error uses the shared `Error` schema, `{"detail": "..."}`.

| Status | When |
|---|---|
| 401 | Missing, invalid or revoked API key (any `/v1` endpoint) |
| 404 | The project, trace, job or diagnosis in the path does not exist |
| 413 | Ingest body is over the byte size limit |
| 422 | Request failed validation, including a batch of more than 100 traces |

A 422 uses FastAPI's `HTTPValidationError` shape, where `detail` is a list of
`{loc, msg, type}` objects, not a string. Clients must handle both shapes.

## Schema names

`Trace`, `TraceListResponse`, `Span` and `TraceDetail` match the names the
console's typed client already uses, so the frontend can generate its client
from this file. Trace detail includes `signals` (quality signals), and
diagnosis detail includes `candidate_causes`, `span_roles`, `claims` and
`evidence`.

The mock is intentionally non-persistent. It gives the frontend deterministic
responses while the production endpoints are implemented in their own Jira
stories.

## Run the mock

From the repository root:

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e "./backend[dev]"
PYTHONPATH=backend uvicorn app.mock_server:app --reload
```

The service is available at `http://localhost:8000`, interactive documentation
at `http://localhost:8000/docs`, and the live schema at
`http://localhost:8000/openapi.json`.

The frontend uses `NEXT_PUBLIC_API_URL=http://localhost:8000`, as shown in
`frontend/.env.example`. The mock allows browser requests from the local Next.js
development origins on port 3000.

## Update the contract

The FastAPI models are the executable source for the published JSON file.

```bash
PYTHONPATH=backend python scripts/export_openapi.py
PYTHONPATH=backend python scripts/export_openapi.py --check
```

Contract tests fail when an MVP operation is missing, and CI fails when the
committed JSON is stale.
