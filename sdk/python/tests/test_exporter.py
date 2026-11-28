import threading
import time
from typing import Any

from failure_forensics.exporter import BatchingExporter

Trace = dict[str, Any]


def make_trace(span_count: int) -> Trace:
    return {"trace_id": "t", "spans": [{} for _ in range(span_count)]}


def test_sends_when_100_spans_buffered() -> None:
    sent: list[list[Trace]] = []
    done = threading.Event()

    def sender(batch: list[Trace]) -> None:
        sent.append(batch)
        done.set()

    exporter = BatchingExporter(sender, flush_interval=60)
    for _ in range(9):
        exporter(make_trace(10))
    assert sent == []
    exporter(make_trace(10))
    assert done.wait(2)
    assert len(sent) == 1
    assert sum(len(t["spans"]) for t in sent[0]) == 100
    exporter.shutdown()


def test_sends_after_one_second_even_if_not_full() -> None:
    sent: list[list[Trace]] = []
    done = threading.Event()

    def sender(batch: list[Trace]) -> None:
        sent.append(batch)
        done.set()

    exporter = BatchingExporter(sender, flush_interval=0.2)
    exporter(make_trace(1))
    assert done.wait(2)
    assert len(sent) == 1
    exporter.shutdown()


def test_retries_three_times_with_backoff() -> None:
    calls = 0
    delays: list[float] = []

    def flaky(batch: list[Trace]) -> None:
        nonlocal calls
        calls += 1
        raise RuntimeError("network down")

    exporter = BatchingExporter(flaky, flush_interval=60, sleep=delays.append)
    exporter(make_trace(1))
    exporter.flush()
    assert calls == 4  # 1 try + 3 retries
    assert delays == [0.5, 1.0, 2.0]
    exporter.shutdown()


def test_succeeds_after_a_retry() -> None:
    attempts: list[int] = []

    def flaky(batch: list[Trace]) -> None:
        attempts.append(1)
        if len(attempts) < 2:
            raise RuntimeError("temporary")

    exporter = BatchingExporter(flaky, flush_interval=60, sleep=lambda s: None)
    exporter(make_trace(1))
    exporter.flush()
    assert len(attempts) == 2
    exporter.shutdown()


def test_never_raises_into_user_code() -> None:
    def broken(batch: list[Trace]) -> None:
        raise RuntimeError("boom")

    exporter = BatchingExporter(broken, sleep=lambda s: None)
    exporter(make_trace(1))
    exporter.flush()
    exporter.shutdown()
    exporter({"not": "a trace"})  # odd input must not raise either


def test_shutdown_sends_remaining() -> None:
    sent: list[list[Trace]] = []
    exporter = BatchingExporter(sent.append, flush_interval=60)
    exporter(make_trace(3))
    exporter.shutdown()
    assert len(sent) == 1
    time.sleep(0.05)
