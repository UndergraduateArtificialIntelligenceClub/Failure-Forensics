"""Batching exporter: buffers traces and sends them to the API in batches."""

from __future__ import annotations

import atexit
import logging
import threading
import time
from collections.abc import Callable
from typing import Any

TracePayload = dict[str, Any]
Sender = Callable[[list[TracePayload]], None]

logger = logging.getLogger(__name__)


class BatchingExporter:
    """Buffer traces and send them in batches of up to ``max_spans`` spans.

    A batch is sent when ``max_spans`` spans are buffered or when
    ``flush_interval`` seconds pass, whichever comes first. Sending happens on
    a background thread, so user code is never blocked. Failed sends are
    retried ``max_retries`` times with exponential backoff, and no error is
    ever raised into user code.
    """

    def __init__(
        self,
        sender: Sender,
        *,
        max_spans: int = 100,
        flush_interval: float = 1.0,
        max_retries: int = 3,
        backoff: float = 0.5,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._sender = sender
        self._max_spans = max_spans
        self._flush_interval = flush_interval
        self._max_retries = max_retries
        self._backoff = backoff
        self._sleep = sleep
        self._buffer: list[TracePayload] = []
        self._span_count = 0
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        atexit.register(self.shutdown)

    def __call__(self, trace: TracePayload) -> None:
        """Queue one trace. Never raises."""
        try:
            with self._lock:
                self._buffer.append(trace)
                self._span_count += len(trace.get("spans", []))
                full = self._span_count >= self._max_spans
            if full:
                self._wake.set()
        except Exception:
            logger.exception("failure_forensics: could not queue trace")

    def flush(self) -> None:
        """Send everything buffered right now. Never raises."""
        try:
            while True:
                batch = self._take()
                if not batch:
                    return
                self._send_with_retry(batch)
        except Exception:
            logger.exception("failure_forensics: flush failed")

    def shutdown(self) -> None:
        """Stop the background thread and send what is left. Never raises."""
        try:
            self._stop.set()
            self._wake.set()
            if self._thread is not threading.current_thread():
                self._thread.join(timeout=5)
            self.flush()
        except Exception:
            logger.exception("failure_forensics: shutdown failed")

    def _run(self) -> None:
        while not self._stop.is_set():
            self._wake.wait(self._flush_interval)
            self._wake.clear()
            self.flush()

    def _take(self) -> list[TracePayload]:
        """Remove up to ``max_spans`` spans' worth of traces from the buffer."""
        with self._lock:
            batch: list[TracePayload] = []
            spans = 0
            while self._buffer:
                size = len(self._buffer[0].get("spans", []))
                if batch and spans + size > self._max_spans:
                    break
                batch.append(self._buffer.pop(0))
                spans += size
            self._span_count -= spans
            return batch

    def _send_with_retry(self, batch: list[TracePayload]) -> None:
        for attempt in range(self._max_retries + 1):
            try:
                self._sender(batch)
                return
            except Exception:
                if attempt == self._max_retries:
                    logger.exception(
                        "failure_forensics: dropping batch after %d retries",
                        self._max_retries,
                    )
                    return
                self._sleep(self._backoff * (2**attempt))
