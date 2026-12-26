"""SDK client for starting spans, decorating traced functions, and recording spans into the buffer."""

import functools
import uuid
from collections.abc import Callable
from typing import Any, ParamSpec, TypeVar

from failure_forensics.context import get_current_parent_id
from failure_forensics.models import Span, SpanType
from failure_forensics.span import SpanContextManager

P = ParamSpec("P")
R = TypeVar("R")


class Forensics:
    """High-level client that manages defaults, creates spans, and buffers validated Span models."""

    def __init__(
        self,
        project: str,
        api_key: str,
        endpoint: str | None = None,
        default_attributes: dict[str, Any] | None = None,
    ) -> None:
        self.project = project
        self.api_key = api_key
        self.endpoint = endpoint
        self.default_attributes: dict[str, Any] = (
            dict(default_attributes) if default_attributes else {}
        )
        self.buffer: list[Span] = []
        self._active_trace_id: str | None = None
        self._trace_depth: int = 0

    def span(
        self,
        name: str,
        span_type: SpanType | str = SpanType.CUSTOM,
        *,
        trace_id: str | None = None,
        inputs_from: list[Any] | None = None,
        component_key: str | None = None,
        attributes: dict[str, Any] | None = None,
        model_provider: str | None = None,
        model_name: str | None = None,
        prompt_version: str | None = None,
        component_version: str | None = None,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        estimated_cost_usd: float | None = None,
        input_ref: str | None = None,
        output_ref: str | None = None,
        prompt_ref: str | None = None,
        raw_response_ref: str | None = None,
    ) -> SpanContextManager:
        merged_attributes = dict(self.default_attributes)
        if attributes:
            merged_attributes.update(attributes)

        resolved_trace_id = trace_id or self._active_trace_id

        cm = SpanContextManager(
            name=name,
            span_type=span_type,
            inputs_from=inputs_from,
            trace_id=resolved_trace_id,
            client=self,
            component_key=component_key,
            attributes=merged_attributes,
            prompt_ref=prompt_ref,
            raw_response_ref=raw_response_ref,
        )
        cm.set_genai_metadata(
            system=model_provider,
            model=model_name,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=estimated_cost_usd,
            prompt_version=prompt_version,
            component_version=component_version,
            input_ref=input_ref,
            output_ref=output_ref,
        )
        return cm

    def trace(
        self,
        name: str | None = None,
        span_type: SpanType | str = SpanType.AGENT,
        *,
        component_key: str | None = None,
        attributes: dict[str, Any] | None = None,
    ) -> Callable[[Callable[P, R]], Callable[P, R]]:
        def decorator(func: Callable[P, R]) -> Callable[P, R]:
            @functools.wraps(func)
            def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
                span_name = name or func.__name__
                started_new_trace = (
                    self._trace_depth == 0
                    and self._active_trace_id is None
                    and get_current_parent_id() is None
                )
                trace_id: str | None
                if started_new_trace:
                    trace_id = uuid.uuid4().hex
                    self._active_trace_id = trace_id
                else:
                    trace_id = self._active_trace_id

                self._trace_depth += 1
                try:
                    with self.span(
                        span_name,
                        span_type=span_type,
                        trace_id=trace_id,
                        component_key=component_key,
                        attributes=attributes,
                    ):
                        return func(*args, **kwargs)
                finally:
                    self._trace_depth -= 1
                    if started_new_trace:
                        self._active_trace_id = None

            return wrapper

        return decorator

    def _record_span(self, span_cm: SpanContextManager) -> None:
        self.buffer.append(span_cm.to_model())
