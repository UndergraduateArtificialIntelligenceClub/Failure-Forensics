"""stack manager to keep track of what step is running right now"""

from contextvars import ContextVar

# Context variable holding the active span IDs for the current context.
# A tuple is used so the shared default can never be mutated in place.
_active_span_stack: ContextVar[tuple[str, ...]] = ContextVar(
    "_active_span_stack", default=()
)


def push_span_id(span_id: str) -> None:
    """Push a new active span ID onto the stack."""
    _active_span_stack.set((*_active_span_stack.get(), span_id))


def pop_span_id() -> None:
    """Pop the current span ID off the stack."""
    stack = _active_span_stack.get()
    if stack:
        _active_span_stack.set(stack[:-1])


def get_current_parent_id() -> str | None:
    """Get the active parent span ID (the top of the stack), if any."""
    stack = _active_span_stack.get()
    return stack[-1] if stack else None
