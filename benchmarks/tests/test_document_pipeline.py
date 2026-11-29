import json
import urllib.request
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

from failure_forensics import Forensics, InMemoryExporter, Trace

from benchmarks.constants import WorkloadAKeys, WorkloadCKeys
from benchmarks.document_pipeline.app import (
    classify_text,
    extract_text,
    run_benchmark,
    run_pipeline,
    summarize_text,
)


def test_agent_keys_exist():
    assert WorkloadCKeys.OBSERVATION.value == "agent.observation"
    assert WorkloadCKeys.REASONING.value == "agent.reasoning"


def test_extract_text():
    raw = "   Sample text   with   spaces.  "
    res = extract_text(raw)
    assert res["step_key"] == WorkloadAKeys.EXTRACTION.value
    assert res["cleaned_text"] == "Sample text with spaces."


def test_classify_text_billing():
    res = classify_text("This invoice has an issue with billing.")
    assert res["step_key"] == WorkloadAKeys.CLASSIFICATION.value
    assert res["predicted_category"] == "Billing"


def test_classify_text_fallback():
    res = classify_text("Random text without keywords.")
    assert res["predicted_category"] == "General"


def test_summarize_text():
    text = "First sentence. Second sentence. Third sentence."
    res = summarize_text(text)
    assert res["step_key"] == WorkloadAKeys.SUMMARIZATION.value
    assert res["generated_summary"] == "First sentence. Second sentence."


def test_summarize_text_preserves_version_numbers() -> None:
    text = "Service upgraded to version 2.14.0 yesterday. All health checks passed."
    result = summarize_text(text)
    assert "2.14.0" in result["generated_summary"]
    assert result["generated_summary"] == text


def test_run_pipeline_end_to_end():
    fixture = {
        "id": "doc_test",
        "text": "Billing invoice statement. Extra details here.",
    }
    output = run_pipeline(fixture)
    assert output["doc_id"] == "doc_test"
    assert WorkloadAKeys.EXTRACTION.value in output["steps"]
    assert WorkloadAKeys.CLASSIFICATION.value in output["steps"]
    assert WorkloadAKeys.SUMMARIZATION.value in output["steps"]
    assert output["predicted_category"] == "Billing"


def test_all_dataset_samples():
    dataset_path = Path(__file__).parent.parent / "datasets" / "document_samples.json"
    with open(dataset_path, "r", encoding="utf-8") as f:
        docs = json.load(f)

    assert len(docs) == 5
    for doc in docs:
        output = run_pipeline(doc)
        assert output["doc_id"] == doc["id"]
        assert output["predicted_category"] == doc["expected_category"]
        assert len(output["generated_summary"]) > 0


def test_run_pipeline_emits_valid_trace_and_links() -> None:
    exporter = InMemoryExporter()
    client = Forensics(project="document-benchmark", exporter=exporter)
    fixture = {
        "id": "doc_trace_test",
        "text": "Billing invoice discrepancy. Please credit the duplicate charge.",
    }

    output = run_pipeline(fixture, client=client)
    assert output["doc_id"] == "doc_trace_test"
    assert output["predicted_category"] == "Billing"

    assert len(exporter.traces) == 1
    raw_trace = exporter.traces[0]
    validated_trace = Trace.model_validate(raw_trace)

    assert validated_trace.project == "document-benchmark"
    assert validated_trace.name == "document_pipeline"
    assert validated_trace.pipeline_version == "doc-v1"
    assert len(validated_trace.spans) == 3

    component_keys = [span.component_key for span in validated_trace.spans]
    assert component_keys == [
        "doc.extraction",
        "doc.classification",
        "doc.summarization",
    ]

    for span in validated_trace.spans:
        assert span.input is not None
        assert span.output is not None

    spans_by_component = {span.component_key: span for span in validated_trace.spans}
    ext_span_id = spans_by_component["doc.extraction"].span_id
    cls_span_id = spans_by_component["doc.classification"].span_id
    sum_span_id = spans_by_component["doc.summarization"].span_id

    assert len(validated_trace.links) == 2
    observed_links = {
        (link.from_span_id, link.to_span_id, link.relation.value)
        for link in validated_trace.links
    }
    assert observed_links == {
        (ext_span_id, cls_span_id, "consumes_output_of"),
        (ext_span_id, sum_span_id, "consumes_output_of"),
    }


def test_run_benchmark_dry_run() -> None:
    dataset_path = Path(__file__).parent.parent / "datasets" / "document_samples.json"
    results, traces = run_benchmark(dataset_path=dataset_path, dry_run=True)

    assert len(results) == 5
    assert len(traces) == 5
    for trace in traces:
        validated = Trace.model_validate(trace)
        assert len(validated.spans) == 3
        assert len(validated.links) == 2


def test_run_benchmark_http_batch_export() -> None:
    dataset_path = Path(__file__).parent.parent / "datasets" / "document_samples.json"
    captured_requests: list[urllib.request.Request] = []

    mock_response = MagicMock()
    mock_response.status = 200
    mock_response.read.return_value = b'{"accepted": 5}'
    mock_response.__enter__.return_value = mock_response
    mock_response.__exit__.return_value = None

    def _fake_urlopen(
        request: urllib.request.Request,
        timeout: float = 10.0,
    ) -> Any:
        captured_requests.append(request)
        return mock_response

    with patch("urllib.request.urlopen", side_effect=_fake_urlopen):
        results, traces = run_benchmark(
            dataset_path=dataset_path,
            endpoint="http://example.test/v1/ingest/batch",
            api_key="test-key",
            dry_run=False,
        )

    assert len(results) == 5
    assert len(traces) == 5
    assert len(captured_requests) == 1

    req = captured_requests[0]
    assert req.full_url == "http://example.test/v1/ingest/batch"
    assert req.get_method() == "POST"
    assert req.get_header("Authorization") == "Bearer test-key"
    assert req.get_header("Content-type") == "application/json"

    assert isinstance(req.data, bytes)
    payload = json.loads(req.data.decode("utf-8"))
    assert "traces" in payload
    assert len(payload["traces"]) == 5
    for trace in payload["traces"]:
        Trace.model_validate(trace)
