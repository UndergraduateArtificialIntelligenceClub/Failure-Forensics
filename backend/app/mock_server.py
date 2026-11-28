"""Runnable contract mock for frontend and integration development."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, FastAPI, Query, Response, Security, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.api_models import (
    AnalysisCreate,
    AnalysisCreated,
    ApiKeyCreate,
    ApiKeyCreated,
    CandidateCause,
    CompleteTraceResponse,
    Dataset,
    DatasetCreate,
    DatasetList,
    DiagnosisClaim,
    DiagnosisDetail,
    DiagnosisList,
    DiagnosisSummary,
    Error,
    EvalCase,
    EvalCaseCreate,
    EvidenceRef,
    Feedback,
    FeedbackCreate,
    Flag,
    FlagCreate,
    HealthStatus,
    IngestBatchRequest,
    IngestBatchResponse,
    Job,
    Project,
    ProjectCreate,
    QualitySignal,
    ReadyStatus,
    SpanRole,
    Trace,
    TraceDetail,
    TraceHealth,
    TraceListResponse,
    TraceStatus,
)

DESCRIPTION = """Public Failure Forensics API v1 contract.

This runnable mock returns deterministic examples for frontend and integration
development. It does not persist data. Production implementations must preserve
these request and response shapes.
"""

api_key_scheme = HTTPBearer(
    auto_error=False,
    scheme_name="ApiKeyAuth",
    description="Project API key sent as a bearer token",
)


def accept_mock_api_key(
    credentials: Annotated[
        HTTPAuthorizationCredentials | None,
        Security(api_key_scheme),
    ] = None,
) -> None:
    """Describe authentication without rejecting local mock requests."""
    del credentials


UNAUTHORIZED: dict[int | str, dict[str, Any]] = {
    status.HTTP_401_UNAUTHORIZED: {
        "model": Error,
        "description": "Missing, invalid or revoked API key",
    }
}
NOT_FOUND: dict[int | str, dict[str, Any]] = {
    status.HTTP_404_NOT_FOUND: {
        "model": Error,
        "description": "The resource does not exist in this project",
    }
}
PAYLOAD_TOO_LARGE: dict[int | str, dict[str, Any]] = {
    status.HTTP_413_CONTENT_TOO_LARGE: {
        "model": Error,
        "description": "Request body exceeds the ingest size limit",
    }
}

app = FastAPI(
    title="Failure Forensics API",
    version="1.0.0",
    description=DESCRIPTION,
)
# Everything under /v1 needs a project API key. Health checks stay open so
# load balancers and orchestrators can probe them (blueprint section 13).
v1 = APIRouter(
    prefix="/v1",
    dependencies=[Depends(accept_mock_api_key)],
    responses=UNAUTHORIZED,
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:3000", "http://127.0.0.1:3000"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

NOW = datetime(2026, 11, 27, 12, 0, tzinfo=UTC)
TRACE_ID = "0123456789abcdef0123456789abcdef"
SPAN_ID = "0123456789abcdef"


def example_trace() -> Trace:
    return Trace(
        id=TRACE_ID,
        project_id="proj_demo",
        external_trace_id=TRACE_ID,
        started_at=NOW,
        ended_at=NOW,
        status=TraceStatus.OK,
        health=TraceHealth.HEALTHY,
        root_span_id=SPAN_ID,
        total_latency_ms=12.5,
        total_input_tokens=20,
        total_output_tokens=8,
        estimated_cost_usd="0.000120",
        pipeline_version="v1",
    )


@app.get("/health", response_model=HealthStatus, tags=["service"])
def health() -> HealthStatus:
    """Liveness probe. Does not require authentication."""
    return HealthStatus()


@app.get(
    "/ready",
    response_model=ReadyStatus,
    tags=["service"],
    responses={
        status.HTTP_503_SERVICE_UNAVAILABLE: {
            "model": ReadyStatus,
            "description": "A dependency check failed",
        }
    },
)
def ready() -> ReadyStatus:
    """Readiness probe with dependency checks. Does not require authentication."""
    return ReadyStatus(checks={"database": "ok", "object_store": "ok"})


@v1.post(
    "/projects",
    response_model=Project,
    status_code=status.HTTP_201_CREATED,
    tags=["projects"],
)
def create_project(request: ProjectCreate) -> Project:
    return Project(id="proj_demo", **request.model_dump())


@v1.get(
    "/projects/{project_id}",
    response_model=Project,
    tags=["projects"],
    responses=NOT_FOUND,
)
def get_project(project_id: str) -> Project:
    """Project details and settings."""
    return Project(
        id=project_id,
        name="Demo project",
        capture_policy="metadata",
        retention_days=30,
    )


@v1.post(
    "/projects/{project_id}/api-keys",
    response_model=ApiKeyCreated,
    status_code=status.HTTP_201_CREATED,
    tags=["projects"],
    responses=NOT_FOUND,
)
def create_api_key(project_id: str, request: ApiKeyCreate) -> ApiKeyCreated:
    del project_id, request
    return ApiKeyCreated(id="key_demo", prefix="ff_demo", key="ff_demo_mock_secret")


@v1.delete(
    "/projects/{project_id}/api-keys/{key_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    tags=["projects"],
    responses=NOT_FOUND,
)
def revoke_api_key(project_id: str, key_id: str) -> Response:
    del project_id, key_id
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@v1.post(
    "/ingest/batch",
    response_model=IngestBatchResponse,
    status_code=status.HTTP_202_ACCEPTED,
    tags=["ingestion"],
    responses=PAYLOAD_TOO_LARGE,
)
def ingest_batch(request: IngestBatchRequest) -> IngestBatchResponse:
    """Idempotent upsert of traces, spans and links, keyed by ``trace_id``.

    A batch holds 1 to 100 traces. More than 100 traces fails validation with
    422. A body over the byte size limit is rejected with 413 before parsing.
    """
    return IngestBatchResponse(
        accepted=len(request.traces),
        trace_ids=[trace.trace_id for trace in request.traces],
    )


@v1.post(
    "/traces/{trace_id}/complete",
    response_model=CompleteTraceResponse,
    status_code=status.HTTP_202_ACCEPTED,
    tags=["traces"],
    responses=NOT_FOUND,
)
def complete_trace(trace_id: str) -> CompleteTraceResponse:
    return CompleteTraceResponse(trace_id=trace_id)


@v1.get("/traces", response_model=TraceListResponse, tags=["traces"])
def list_traces(
    status_filter: Annotated[TraceStatus | None, Query(alias="status")] = None,
    health: TraceHealth | None = None,
    pipeline_version: str | None = None,
    started_after: datetime | None = None,
    started_before: datetime | None = None,
    flagged: bool | None = None,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 25,
) -> TraceListResponse:
    del (
        status_filter,
        health,
        pipeline_version,
        started_after,
        started_before,
        flagged,
    )
    return TraceListResponse(
        items=[example_trace()], page=page, page_size=page_size, total=1
    )


@v1.get(
    "/traces/{trace_id}",
    response_model=TraceDetail,
    tags=["traces"],
    responses=NOT_FOUND,
)
def get_trace(trace_id: str) -> TraceDetail:
    """Trace detail with spans, links and quality signals."""
    return TraceDetail(
        **example_trace().model_dump(exclude={"id", "external_trace_id"}),
        id=trace_id,
        external_trace_id=trace_id,
        signals=[
            QualitySignal(
                id="signal_demo",
                trace_id=trace_id,
                span_id=SPAN_ID,
                detector_type="rule",
                check_name="retrieval_empty_context",
                verdict="pass",
                score=1.0,
                confidence=1.0,
                evaluator_version="rules-v1",
                created_at=NOW,
            )
        ],
    )


@v1.post(
    "/traces/{trace_id}/flags",
    response_model=Flag,
    status_code=status.HTTP_201_CREATED,
    tags=["traces"],
    responses=NOT_FOUND,
)
def flag_trace(trace_id: str, request: FlagCreate) -> Flag:
    return Flag(id="flag_demo", trace_id=trace_id, **request.model_dump())


@v1.post(
    "/traces/{trace_id}/analyses",
    response_model=AnalysisCreated,
    status_code=status.HTTP_202_ACCEPTED,
    tags=["analysis"],
    responses=NOT_FOUND,
)
def start_analysis(trace_id: str, request: AnalysisCreate) -> AnalysisCreated:
    del trace_id, request
    return AnalysisCreated(job_id="job_demo")


@v1.get("/jobs/{job_id}", response_model=Job, tags=["analysis"], responses=NOT_FOUND)
def get_job(job_id: str) -> Job:
    return Job(
        id=job_id,
        kind="root_cause",
        target_id=TRACE_ID,
        state="succeeded",
        progress=1,
        stage="complete",
    )


def example_diagnosis(diagnosis_id: str = "diag_demo") -> DiagnosisSummary:
    return DiagnosisSummary(
        id=diagnosis_id,
        trace_id=TRACE_ID,
        root_cause_component_key="rag.retriever",
        failure_family="retrieval",
        failure_category="missing_relevant_context",
        confidence=0.91,
        human_status="unreviewed",
    )


@v1.get("/diagnoses", response_model=DiagnosisList, tags=["diagnoses"])
def list_diagnoses(
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 25,
) -> DiagnosisList:
    return DiagnosisList(
        items=[example_diagnosis()], page=page, page_size=page_size, total=1
    )


@v1.get(
    "/diagnoses/{diagnosis_id}",
    response_model=DiagnosisDetail,
    tags=["diagnoses"],
    responses=NOT_FOUND,
)
def get_diagnosis(diagnosis_id: str) -> DiagnosisDetail:
    """Diagnosis with candidate causes, span roles, claims and evidence."""
    return DiagnosisDetail(
        **example_diagnosis(diagnosis_id).model_dump(),
        analysis_job_id="job_demo",
        root_cause_span_id=SPAN_ID,
        candidate_causes=[
            CandidateCause(
                span_id=SPAN_ID,
                score=0.91,
                rationale="Retrieved context did not contain the cited fact.",
            )
        ],
        explanation="The retriever omitted the relevant source document.",
        propagation_path=[SPAN_ID],
        span_roles={SPAN_ID: SpanRole.ROOT_CAUSE},
        claims=[
            DiagnosisClaim(
                id="claim_demo",
                diagnosis_id=diagnosis_id,
                text="The retriever returned no chunk from the policy document.",
                evidence_ids=["evidence_demo"],
                status="supported",
            )
        ],
        evidence=[
            EvidenceRef(
                id="evidence_demo",
                trace_id=TRACE_ID,
                span_id=SPAN_ID,
                source_type="span_output",
                field_path="output.documents",
                excerpt_or_summary="3 chunks returned, none from policy.pdf",
                content_hash="0" * 64,
            )
        ],
        grounded=True,
        analysis_version="rca-v1",
        created_at=NOW,
    )


@v1.post(
    "/diagnoses/{diagnosis_id}/feedback",
    response_model=Feedback,
    status_code=status.HTTP_201_CREATED,
    tags=["diagnoses"],
    responses=NOT_FOUND,
)
def create_feedback(diagnosis_id: str, request: FeedbackCreate) -> Feedback:
    return Feedback(
        id="feedback_demo", diagnosis_id=diagnosis_id, decision=request.decision
    )


@v1.post(
    "/eval-cases",
    response_model=EvalCase,
    status_code=status.HTTP_201_CREATED,
    tags=["evaluation"],
)
def create_eval_case(request: EvalCaseCreate) -> EvalCase:
    return EvalCase(
        id="case_demo",
        dataset_id=request.dataset_id,
        source_trace_id=request.source_trace_id,
        expected_behavior=request.expected_behavior,
        created_from=request.created_from,
    )


@v1.get("/datasets", response_model=DatasetList, tags=["evaluation"])
def list_datasets(
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 25,
) -> DatasetList:
    dataset = Dataset(
        id="dataset_demo",
        project_id="proj_demo",
        name="Demo failures",
        kind="failure",
        version=1,
    )
    return DatasetList(items=[dataset], page=page, page_size=page_size, total=1)


@v1.post(
    "/datasets",
    response_model=Dataset,
    status_code=status.HTTP_201_CREATED,
    tags=["evaluation"],
)
def create_dataset(request: DatasetCreate) -> Dataset:
    return Dataset(id="dataset_demo", version=1, **request.model_dump())


app.include_router(v1)
