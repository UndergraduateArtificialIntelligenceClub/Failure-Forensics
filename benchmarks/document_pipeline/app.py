"""Benchmark A: Document processing pipeline instrumented with Failure Forensics."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from copy import deepcopy
from pathlib import Path
from typing import Any

from failure_forensics import Forensics, InMemoryExporter

from benchmarks.constants import WorkloadAKeys
from benchmarks.document_pipeline.faults import (
    DocumentFaultType,
    apply_document_fault,
    build_injected_fault,
    write_injected_faults,
)
from benchmarks.schemas import InjectedFault

DEFAULT_DATASET_PATH = (
    Path(__file__).resolve().parent.parent / "datasets" / "document_samples.json"
)
DEFAULT_ENDPOINT = "http://localhost:8000/v1/ingest/batch"


class HttpBatchExporter:
    """Exporter that buffers traces and posts them as a JSON batch via stdlib urllib."""

    def __init__(
        self,
        endpoint: str = DEFAULT_ENDPOINT,
        api_key: str | None = None,
        timeout: float = 10.0,
    ) -> None:
        self.endpoint = endpoint
        self.api_key = api_key
        self.timeout = timeout
        self.traces: list[dict[str, Any]] = []

    def __call__(self, trace: dict[str, Any]) -> None:
        self.traces.append(deepcopy(trace))

    def flush(self) -> dict[str, Any] | None:
        """Send all buffered traces to the configured ingestion endpoint."""
        if not self.traces:
            return None

        payload = json.dumps({"traces": self.traces}).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        request = urllib.request.Request(
            self.endpoint,
            data=payload,
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=self.timeout) as response:
            raw_body = response.read().decode("utf-8")
            if raw_body.strip():
                parsed: dict[str, Any] = json.loads(raw_body)
                return parsed
            return {"status": getattr(response, "status", 200)}


def extract_text(raw_text: str) -> dict[str, Any]:
    cleaned_text = " ".join(raw_text.split())
    return {
        "step_key": WorkloadAKeys.EXTRACTION.value,
        "input_text": raw_text,
        "cleaned_text": cleaned_text,
    }


def classify_text(cleaned_text: str) -> dict[str, Any]:
    text_lower = cleaned_text.lower()
    billing_kw = ["billing", "invoice", "charge", "credit", "subscription"]
    account_kw = ["administrator", "admin", "tenant", "ownership", "deprovisioning"]
    policy_kw = ["policy", "compliance", "compliant", "encryption", "zero-trust"]
    tech_kw = [
        "error",
        "bug",
        "issue",
        "version",
        "tls",
        "timeout",
        "database",
        "gateway",
    ]

    if any(k in text_lower for k in billing_kw):
        category = "Billing"
    elif any(k in text_lower for k in account_kw):
        category = "Account"
    elif any(k in text_lower for k in policy_kw):
        category = "Policy"
    elif any(k in text_lower for k in tech_kw):
        category = "Technical"
    else:
        category = "General"

    return {
        "step_key": WorkloadAKeys.CLASSIFICATION.value,
        "cleaned_text": cleaned_text,
        "predicted_category": category,
    }


def summarize_text(cleaned_text: str) -> dict[str, Any]:
    sentences = [s.strip() for s in re.split(r"\.(?:\s+|$)", cleaned_text) if s.strip()]
    summary = ". ".join(sentences[:2]) + ("." if sentences else "")
    return {
        "step_key": WorkloadAKeys.SUMMARIZATION.value,
        "cleaned_text": cleaned_text,
        "generated_summary": summary,
    }


def run_pipeline(
    doc_fixture: dict[str, Any],
    client: Forensics | None = None,
    *,
    fault: InjectedFault | None = None,
) -> dict[str, Any]:
    tracer = client or Forensics(
        project="document-benchmark",
        exporter=InMemoryExporter(),
    )

    @tracer.trace(name="document_pipeline", pipeline_version="doc-v1")
    def _execute() -> dict[str, Any]:
        raw_text = doc_fixture.get("text", "")
        with tracer.span(
            "extract",
            type="transform",
            component=WorkloadAKeys.EXTRACTION.value,
            input={"doc_id": doc_fixture.get("id"), "text": raw_text},
        ) as ext_span:
            ext_res = extract_text(raw_text)
            if (
                fault is not None
                and fault.target_component_key == WorkloadAKeys.EXTRACTION.value
            ):
                ext_res = apply_document_fault(ext_res, fault)
            ext_span.set_output(ext_res)

        with tracer.span(
            "classify",
            type="custom",
            component=WorkloadAKeys.CLASSIFICATION.value,
            input={"cleaned_text": ext_res.get("cleaned_text")},
            inputs_from=[ext_span],
        ) as cls_span:
            cleaned_text = ext_res["cleaned_text"]
            if not isinstance(cleaned_text, str):
                raise TypeError(
                    "Expected 'cleaned_text' to be str, "
                    f"got {type(cleaned_text).__name__}"
                )
            cls_res = classify_text(cleaned_text)
            if (
                fault is not None
                and fault.target_component_key == WorkloadAKeys.CLASSIFICATION.value
            ):
                cls_res = apply_document_fault(cls_res, fault)
            cls_span.set_output(cls_res)

        with tracer.span(
            "summarize",
            type="custom",
            component=WorkloadAKeys.SUMMARIZATION.value,
            input={"cleaned_text": ext_res.get("cleaned_text")},
            inputs_from=[ext_span],
        ) as sum_span:
            cleaned_text = ext_res["cleaned_text"]
            if not isinstance(cleaned_text, str):
                raise TypeError(
                    "Expected 'cleaned_text' to be str, "
                    f"got {type(cleaned_text).__name__}"
                )
            sum_res = summarize_text(cleaned_text)
            if (
                fault is not None
                and fault.target_component_key == WorkloadAKeys.SUMMARIZATION.value
            ):
                sum_res = apply_document_fault(sum_res, fault)
            sum_span.set_output(sum_res)

        return {
            "doc_id": doc_fixture.get("id"),
            "steps": {
                WorkloadAKeys.EXTRACTION.value: ext_res,
                WorkloadAKeys.CLASSIFICATION.value: cls_res,
                WorkloadAKeys.SUMMARIZATION.value: sum_res,
            },
            "predicted_category": cls_res["predicted_category"],
            "generated_summary": sum_res["generated_summary"],
        }

    return _execute()


def run_benchmark(
    dataset_path: Path = DEFAULT_DATASET_PATH,
    *,
    endpoint: str = DEFAULT_ENDPOINT,
    api_key: str | None = None,
    dry_run: bool = False,
    fault: InjectedFault | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Run the instrumented document pipeline over a dataset and export traces."""
    with open(dataset_path, "r", encoding="utf-8") as f:
        docs: list[dict[str, Any]] = json.load(f)

    exporter: InMemoryExporter | HttpBatchExporter
    if dry_run:
        exporter = InMemoryExporter()
    else:
        exporter = HttpBatchExporter(endpoint=endpoint, api_key=api_key)

    client = Forensics(
        project="document-benchmark",
        api_key=api_key,
        exporter=exporter,
    )

    results: list[dict[str, Any]] = []
    for doc in docs:
        try:
            results.append(run_pipeline(doc, client=client, fault=fault))
        except (KeyError, TypeError) as exc:
            if fault is None:
                raise
            results.append(
                {
                    "doc_id": doc.get("id"),
                    "status": "error",
                    "error": {
                        "type": type(exc).__name__,
                        "message": str(exc),
                    },
                    "predicted_category": None,
                    "generated_summary": None,
                }
            )

    traces = list(exporter.traces)

    if isinstance(exporter, HttpBatchExporter):
        exporter.flush()

    return results, traces


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Run Benchmark A (Document Pipeline) with Failure Forensics instrumentation."
        ),
    )
    parser.add_argument(
        "--dataset",
        type=Path,
        default=DEFAULT_DATASET_PATH,
        help=f"Path to document fixtures JSON (default: {DEFAULT_DATASET_PATH})",
    )
    parser.add_argument(
        "--endpoint",
        type=str,
        default=os.environ.get("FF_INGEST_URL", DEFAULT_ENDPOINT),
        help=(
            "Ingestion batch endpoint URL "
            f"(default: $FF_INGEST_URL or {DEFAULT_ENDPOINT})"
        ),
    )
    parser.add_argument(
        "--api-key",
        type=str,
        default=os.environ.get("FF_API_KEY"),
        help="API key for Bearer authentication (default: $FF_API_KEY)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run locally with InMemoryExporter without making HTTP requests.",
    )
    parser.add_argument(
        "--fault",
        type=str,
        choices=[fault_type.value for fault_type in DocumentFaultType],
        default=None,
        help="Optional synthetic fault type to inject into the document pipeline.",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=101,
        help="Deterministic random seed for fault injection (default: 101).",
    )
    parser.add_argument(
        "--fault-output",
        type=Path,
        default=None,
        help="Optional output path to write generated InjectedFault JSON record(s).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    fault: InjectedFault | None = None
    if args.fault is not None:
        fault = build_injected_fault(args.fault, seed=args.seed)

    try:
        results, traces = run_benchmark(
            dataset_path=args.dataset,
            endpoint=args.endpoint,
            api_key=args.api_key,
            dry_run=args.dry_run,
            fault=fault,
        )
    except urllib.error.URLError as exc:
        print(
            f"Error: Unable to reach ingestion server at {args.endpoint}: {exc.reason}\n"
            "Start the ingestion backend or re-run with --dry-run to execute locally.",
            file=sys.stderr,
        )
        return 1

    if fault is not None:
        if args.fault_output is not None:
            write_injected_faults([fault], args.fault_output)
        print(
            f"Injected fault: fault_id={fault.fault_id} "
            f"expected_root_cause_component={fault.expected_root_cause_component} "
            f"expected_failure_category={fault.expected_failure_category.value}"
        )
        if args.fault_output is not None:
            print(f"Wrote InjectedFault record to {args.fault_output}")

    mode_msg = (
        "dry-run (in-memory only)" if args.dry_run else f"exported to {args.endpoint}"
    )
    print(f"Processed {len(results)} document(s) [{mode_msg}]:")
    for result, trace in zip(results, traces, strict=True):
        component_keys = [span.get("component_key") for span in trace.get("spans", [])]
        print(
            f"  - doc_id={result['doc_id']} "
            f"category={result['predicted_category']} "
            f"status={trace.get('status')} "
            f"trace_id={trace['trace_id']} "
            f"spans={component_keys}"
        )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
