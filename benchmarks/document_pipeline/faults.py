"""Deterministic fault injection for Benchmark A (Document Pipeline)."""

from __future__ import annotations

import json
import random
import re
from collections.abc import Sequence
from copy import deepcopy
from enum import Enum
from pathlib import Path
from typing import Any

from app.detection.taxonomy import FailureCategory

from benchmarks.constants import WorkloadAKeys
from benchmarks.evaluation_split import EvaluationCase, assign_splits
from benchmarks.schemas import DatasetSplit, InjectedFault, WorkloadType

HALLUCINATED_ENTITIES: tuple[str, ...] = (
    "Nexus Meridian Corp",
    "Project Obsidian-9",
    "VaultGuard ISO-9912",
    "Hyperion Billing Node 44",
    "Stratos Cloud Directive 7B",
)

_HALLUCINATION_TEMPLATES: tuple[str, ...] = (
    "Further review was escalated to {entity}.",
    "This notice was cross-referenced with {entity}.",
    "Compliance sign-off is pending from {entity}.",
)

_CORRUPTED_CLEANED_TEXT_VALUES: tuple[Any, ...] = (
    404,
    ["unexpected", "list", "payload"],
    {"malformed": True},
)

_AMOUNT_TOKEN_RE = re.compile(
    r"\$\d+(?:,\d{3})*(?:\.\d+)?"
    r"|\b[A-Za-z]*\d+(?:[.,\-][A-Za-z0-9]+)*%?"
)


class DocumentFaultType(str, Enum):
    """Supported synthetic fault types for Benchmark A (Document Pipeline)."""

    HALLUCINATED_ENTITY = "hallucinated_entity"
    OMITTED_AMOUNT = "omitted_amount"
    SCHEMA_VIOLATION = "schema_violation"


def inject_omitted_amount(
    extraction_output: dict[str, Any],
    seed: int,
    parameters: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Deterministically remove a numeric or quantitative token from cleaned_text."""
    rng = random.Random(seed)
    mutated = deepcopy(extraction_output)
    cleaned_text = str(mutated.get("cleaned_text", ""))
    matches = list(_AMOUNT_TOKEN_RE.finditer(cleaned_text))

    removed_token: str | None = None
    if matches:
        selected = rng.choice(matches)
        removed_token = selected.group(0)
        without_token = (
            cleaned_text[: selected.start()] + cleaned_text[selected.end() :]
        )
        without_token = re.sub(r"\s+([,.;:!?])", r"\1", without_token)
        mutated["cleaned_text"] = " ".join(without_token.split())

    mutated["fault_metadata"] = {
        "fault_type": DocumentFaultType.OMITTED_AMOUNT.value,
        "removed_token": removed_token,
    }
    if parameters is not None:
        parameters["removed_token"] = removed_token

    return mutated


def inject_schema_violation(
    extraction_output: dict[str, Any],
    seed: int,
    parameters: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Violate the extraction output schema by omitting or corrupting cleaned_text."""
    rng = random.Random(seed)
    params = parameters if parameters is not None else {}
    mutated = deepcopy(extraction_output)

    if params.get("corrupt_type", False):
        mutated["cleaned_text"] = deepcopy(rng.choice(_CORRUPTED_CLEANED_TEXT_VALUES))
    else:
        omit_field = str(params.get("omit_field", "cleaned_text"))
        mutated.pop(omit_field, None)

    return mutated


def inject_hallucinated_entity(
    summarization_output: dict[str, Any],
    seed: int,
    parameters: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Inject a fictitious entity not present in source documents into generated_summary."""
    rng = random.Random(seed)
    mutated = deepcopy(summarization_output)
    entity = rng.choice(HALLUCINATED_ENTITIES)
    template = rng.choice(_HALLUCINATION_TEMPLATES)
    addition = template.format(entity=entity)

    base_summary = str(mutated.get("generated_summary", "")).strip()
    mutated["generated_summary"] = (
        f"{base_summary} {addition}" if base_summary else addition
    )
    mutated["fault_metadata"] = {
        "fault_type": DocumentFaultType.HALLUCINATED_ENTITY.value,
        "injected_entity": entity,
    }
    if parameters is not None:
        parameters["injected_entity"] = entity

    return mutated


def apply_document_fault(
    stage_output: dict[str, Any],
    fault: InjectedFault,
) -> dict[str, Any]:
    """Apply the configured Benchmark A fault injector to a pipeline stage output."""
    fault_type = DocumentFaultType(fault.fault_type)
    if fault_type is DocumentFaultType.OMITTED_AMOUNT:
        return inject_omitted_amount(
            stage_output,
            seed=fault.random_seed,
            parameters=fault.injection_parameters,
        )
    if fault_type is DocumentFaultType.SCHEMA_VIOLATION:
        return inject_schema_violation(
            stage_output,
            seed=fault.random_seed,
            parameters=fault.injection_parameters,
        )
    if fault_type is DocumentFaultType.HALLUCINATED_ENTITY:
        return inject_hallucinated_entity(
            stage_output,
            seed=fault.random_seed,
            parameters=fault.injection_parameters,
        )
    raise ValueError(f"Unsupported document fault type: {fault.fault_type!r}")


def build_injected_fault(
    fault_type: DocumentFaultType | str,
    seed: int,
    *,
    fault_id: str | None = None,
    split: DatasetSplit | None = None,
    injection_parameters: dict[str, Any] | None = None,
) -> InjectedFault:
    """Build a validated InjectedFault record for Benchmark A."""
    resolved_type = DocumentFaultType(fault_type)
    resolved_fault_id = fault_id or f"document_{resolved_type.value}_{seed}"

    if split is None:
        case = EvaluationCase(
            case_id=resolved_fault_id,
            workload=WorkloadType.DOCUMENT.value,
            fault_type=resolved_type.value,
            random_seed=seed,
        )
        resolved_split = DatasetSplit(assign_splits([case])[resolved_fault_id])
    else:
        resolved_split = split

    if resolved_type is DocumentFaultType.HALLUCINATED_ENTITY:
        default_params: dict[str, Any] = {
            "entity_catalog_size": len(HALLUCINATED_ENTITIES)
        }
        target_component = WorkloadAKeys.SUMMARIZATION.value
        root_cause_component = WorkloadAKeys.SUMMARIZATION.value
        failure_category = FailureCategory.HALLUCINATION
        downstream_impact: list[str] = []
    elif resolved_type is DocumentFaultType.OMITTED_AMOUNT:
        default_params = {"drop_count": 1}
        target_component = WorkloadAKeys.EXTRACTION.value
        root_cause_component = WorkloadAKeys.EXTRACTION.value
        failure_category = FailureCategory.CONTEXT_LOSS
        downstream_impact = [
            WorkloadAKeys.CLASSIFICATION.value,
            WorkloadAKeys.SUMMARIZATION.value,
        ]
    elif resolved_type is DocumentFaultType.SCHEMA_VIOLATION:
        default_params = {"omit_field": "cleaned_text"}
        target_component = WorkloadAKeys.EXTRACTION.value
        root_cause_component = WorkloadAKeys.EXTRACTION.value
        failure_category = FailureCategory.SCHEMA_FAILURE
        downstream_impact = [
            WorkloadAKeys.CLASSIFICATION.value,
            WorkloadAKeys.SUMMARIZATION.value,
        ]
    else:
        raise ValueError(f"Unsupported document fault type: {fault_type!r}")

    merged_params = {**default_params, **(injection_parameters or {})}

    return InjectedFault(
        fault_id=resolved_fault_id,
        workload=WorkloadType.DOCUMENT,
        fault_type=resolved_type.value,
        target_component_key=target_component,
        injection_parameters=merged_params,
        expected_root_cause_component=root_cause_component,
        expected_failure_category=failure_category,
        expected_downstream_impact=downstream_impact,
        random_seed=seed,
        split=resolved_split,
    )


def write_injected_faults(
    faults: Sequence[InjectedFault],
    output_path: Path,
) -> Path:
    """Serialize validated InjectedFault records to formatted JSON on disk."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    payload = [fault.model_dump(mode="json") for fault in faults]
    output_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return output_path


__all__ = [
    "HALLUCINATED_ENTITIES",
    "DocumentFaultType",
    "apply_document_fault",
    "build_injected_fault",
    "inject_hallucinated_entity",
    "inject_omitted_amount",
    "inject_schema_violation",
    "write_injected_faults",
]
