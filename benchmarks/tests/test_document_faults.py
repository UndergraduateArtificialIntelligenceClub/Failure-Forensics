"""Unit tests for Benchmark A deterministic fault injection (KAN-49)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from app.detection.taxonomy import FailureCategory
from failure_forensics import Forensics, InMemoryExporter, Trace
from pydantic import TypeAdapter

from benchmarks.document_pipeline.app import main, run_benchmark, run_pipeline
from benchmarks.document_pipeline.faults import (
    HALLUCINATED_ENTITIES,
    DocumentFaultType,
    build_injected_fault,
    write_injected_faults,
)
from benchmarks.schemas import InjectedFault

FAULTS_ADAPTER = TypeAdapter(list[InjectedFault])

SAMPLE_MULTI_AMOUNT_DOC = {
    "id": "doc_amounts",
    "text": (
        "Effective November 15, all workstations must enforce AES-256 encryption "
        "with a 48-hour grace period across 120 nodes. "
        "Please consult the security portal for details."
    ),
}


def test_hallucinated_entity_fault_and_reproducibility() -> None:
    fault_a = build_injected_fault(DocumentFaultType.HALLUCINATED_ENTITY, seed=102)
    fault_b = build_injected_fault(DocumentFaultType.HALLUCINATED_ENTITY, seed=102)
    fault_c = build_injected_fault(DocumentFaultType.HALLUCINATED_ENTITY, seed=999)

    assert fault_a.target_component_key == "doc.summarization"
    assert fault_a.expected_root_cause_component == "doc.summarization"
    assert fault_a.expected_failure_category is FailureCategory.HALLUCINATION
    assert fault_a.expected_downstream_impact == []

    exp_a = InMemoryExporter()
    res_a = run_pipeline(
        SAMPLE_MULTI_AMOUNT_DOC,
        client=Forensics(project="document-benchmark", exporter=exp_a),
        fault=fault_a,
    )

    exp_b = InMemoryExporter()
    res_b = run_pipeline(
        SAMPLE_MULTI_AMOUNT_DOC,
        client=Forensics(project="document-benchmark", exporter=exp_b),
        fault=fault_b,
    )

    exp_c = InMemoryExporter()
    res_c = run_pipeline(
        SAMPLE_MULTI_AMOUNT_DOC,
        client=Forensics(project="document-benchmark", exporter=exp_c),
        fault=fault_c,
    )

    assert res_a["generated_summary"] == res_b["generated_summary"]
    assert res_a["generated_summary"] != res_c["generated_summary"]

    injected_entity = fault_a.injection_parameters["injected_entity"]
    assert injected_entity in HALLUCINATED_ENTITIES
    assert injected_entity not in SAMPLE_MULTI_AMOUNT_DOC["text"]
    assert injected_entity in res_a["generated_summary"]

    trace_a = Trace.model_validate(exp_a.traces[0])
    trace_b = Trace.model_validate(exp_b.traces[0])
    assert trace_a.status.value == "ok"
    sum_span_a = next(
        s for s in trace_a.spans if s.component_key == "doc.summarization"
    )
    sum_span_b = next(
        s for s in trace_b.spans if s.component_key == "doc.summarization"
    )
    assert sum_span_a.output == sum_span_b.output
    assert injected_entity in sum_span_a.output["generated_summary"]


def test_omitted_amount_fault_propagates_and_is_reproducible() -> None:
    fault_a = build_injected_fault(DocumentFaultType.OMITTED_AMOUNT, seed=103)
    fault_b = build_injected_fault(DocumentFaultType.OMITTED_AMOUNT, seed=103)

    assert fault_a.target_component_key == "doc.extraction"
    assert fault_a.expected_root_cause_component == "doc.extraction"
    assert fault_a.expected_failure_category is FailureCategory.CONTEXT_LOSS
    assert fault_a.expected_downstream_impact == [
        "doc.classification",
        "doc.summarization",
    ]

    exp_a = InMemoryExporter()
    res_a = run_pipeline(
        SAMPLE_MULTI_AMOUNT_DOC,
        client=Forensics(project="document-benchmark", exporter=exp_a),
        fault=fault_a,
    )

    exp_b = InMemoryExporter()
    res_b = run_pipeline(
        SAMPLE_MULTI_AMOUNT_DOC,
        client=Forensics(project="document-benchmark", exporter=exp_b),
        fault=fault_b,
    )

    assert (
        res_a["steps"]["doc.extraction"]["cleaned_text"]
        == (res_b["steps"]["doc.extraction"]["cleaned_text"])
    )
    assert res_a["generated_summary"] == res_b["generated_summary"]

    removed_token = fault_a.injection_parameters["removed_token"]
    assert isinstance(removed_token, str) and len(removed_token) > 0
    assert removed_token in SAMPLE_MULTI_AMOUNT_DOC["text"]
    assert removed_token not in res_a["steps"]["doc.extraction"]["cleaned_text"]
    assert removed_token not in res_a["generated_summary"]

    # Verify different seeds can select distinct numeric tokens
    distinct_outputs = {
        run_pipeline(
            SAMPLE_MULTI_AMOUNT_DOC,
            fault=build_injected_fault(DocumentFaultType.OMITTED_AMOUNT, seed=seed),
        )["steps"]["doc.extraction"]["cleaned_text"]
        for seed in range(1, 20)
    }
    assert len(distinct_outputs) > 1

    trace = Trace.model_validate(exp_a.traces[0])
    assert trace.status.value == "ok"
    ext_span = next(s for s in trace.spans if s.component_key == "doc.extraction")
    assert ext_span.output["fault_metadata"]["removed_token"] == removed_token


def test_schema_violation_fault_errors_downstream_and_emits_trace() -> None:
    fault = build_injected_fault(DocumentFaultType.SCHEMA_VIOLATION, seed=101)

    assert fault.target_component_key == "doc.extraction"
    assert fault.expected_root_cause_component == "doc.extraction"
    assert fault.expected_failure_category is FailureCategory.SCHEMA_FAILURE
    assert fault.expected_downstream_impact == [
        "doc.classification",
        "doc.summarization",
    ]

    exporter = InMemoryExporter()
    client = Forensics(project="document-benchmark", exporter=exporter)

    with pytest.raises(KeyError, match="cleaned_text"):
        run_pipeline(SAMPLE_MULTI_AMOUNT_DOC, client=client, fault=fault)

    assert len(exporter.traces) == 1
    trace = Trace.model_validate(exporter.traces[0])
    assert trace.status.value == "error"
    assert trace.error is not None
    assert trace.error.type == "KeyError"

    spans_by_component = {span.component_key: span for span in trace.spans}
    assert "doc.extraction" in spans_by_component
    assert "doc.classification" in spans_by_component
    assert "cleaned_text" not in spans_by_component["doc.extraction"].output
    assert spans_by_component["doc.classification"].status.value == "error"
    assert spans_by_component["doc.classification"].error is not None
    assert spans_by_component["doc.classification"].error.type == "KeyError"


def test_schema_violation_corrupt_type_is_seed_deterministic() -> None:
    fault_a = build_injected_fault(
        DocumentFaultType.SCHEMA_VIOLATION,
        seed=7,
        injection_parameters={"corrupt_type": True},
    )
    fault_b = build_injected_fault(
        DocumentFaultType.SCHEMA_VIOLATION,
        seed=7,
        injection_parameters={"corrupt_type": True},
    )

    exp_a = InMemoryExporter()
    with pytest.raises(TypeError):
        run_pipeline(
            SAMPLE_MULTI_AMOUNT_DOC,
            client=Forensics(project="document-benchmark", exporter=exp_a),
            fault=fault_a,
        )

    exp_b = InMemoryExporter()
    with pytest.raises(TypeError):
        run_pipeline(
            SAMPLE_MULTI_AMOUNT_DOC,
            client=Forensics(project="document-benchmark", exporter=exp_b),
            fault=fault_b,
        )

    trace_a = Trace.model_validate(exp_a.traces[0])
    trace_b = Trace.model_validate(exp_b.traces[0])
    assert trace_a.status.value == "error"
    assert trace_b.status.value == "error"
    ext_a = next(s for s in trace_a.spans if s.component_key == "doc.extraction")
    ext_b = next(s for s in trace_b.spans if s.component_key == "doc.extraction")
    assert ext_a.output["cleaned_text"] == ext_b.output["cleaned_text"]
    assert not isinstance(ext_a.output["cleaned_text"], str)

    distinct_corruptions = set()
    for seed in range(1, 20):
        exp = InMemoryExporter()
        with pytest.raises(TypeError):
            run_pipeline(
                SAMPLE_MULTI_AMOUNT_DOC,
                client=Forensics(project="document-benchmark", exporter=exp),
                fault=build_injected_fault(
                    DocumentFaultType.SCHEMA_VIOLATION,
                    seed=seed,
                    injection_parameters={"corrupt_type": True},
                ),
            )
        ext = next(
            s
            for s in Trace.model_validate(exp.traces[0]).spans
            if s.component_key == "doc.extraction"
        )
        distinct_corruptions.add(json.dumps(ext.output["cleaned_text"]))
    assert len(distinct_corruptions) > 1


def test_run_benchmark_captures_schema_violation_errors() -> None:
    fault = build_injected_fault(DocumentFaultType.SCHEMA_VIOLATION, seed=101)
    results, traces = run_benchmark(dry_run=True, fault=fault)

    assert len(results) == 5
    assert len(traces) == 5
    for res, raw_trace in zip(results, traces, strict=True):
        assert res["status"] == "error"
        trace = Trace.model_validate(raw_trace)
        assert trace.status.value == "error"


def test_write_injected_faults_and_cli_fault_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    direct_path = tmp_path / "nested" / "direct_faults.json"
    faults = [
        build_injected_fault(DocumentFaultType.HALLUCINATED_ENTITY, seed=102),
        build_injected_fault(DocumentFaultType.OMITTED_AMOUNT, seed=103),
        build_injected_fault(DocumentFaultType.SCHEMA_VIOLATION, seed=101),
    ]
    written = write_injected_faults(faults, direct_path)
    assert written == direct_path
    loaded = FAULTS_ADAPTER.validate_json(direct_path.read_bytes())
    assert loaded == faults

    cli_fault_output = tmp_path / "cli_faults.json"
    exit_code = main(
        [
            "--dry-run",
            "--fault",
            "hallucinated_entity",
            "--seed",
            "102",
            "--fault-output",
            str(cli_fault_output),
        ]
    )
    assert exit_code == 0
    captured = capsys.readouterr().out
    assert "expected_root_cause_component=doc.summarization" in captured
    assert "expected_failure_category=HALLUCINATION" in captured

    cli_loaded = FAULTS_ADAPTER.validate_json(cli_fault_output.read_bytes())
    assert len(cli_loaded) == 1
    assert cli_loaded[0].fault_type == "hallucinated_entity"
    assert cli_loaded[0].expected_root_cause_component == "doc.summarization"
    assert cli_loaded[0].expected_failure_category is FailureCategory.HALLUCINATION
    assert cli_loaded[0].random_seed == 102
