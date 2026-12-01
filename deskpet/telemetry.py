"""Bounded delivery for optional events that must stay off the caller's path."""

from queue import Empty, Full, Queue
from threading import Event, Thread


class TelemetryDelivery:
    def __init__(self, sink, *, name, capacity=128):
        self._sink = sink
        self._pending = Queue(maxsize=capacity)
        self._closing = Event()
        try:
            Thread(target=self._drain, name=name, daemon=True).start()
        except RuntimeError:
            self._closing.set()

    def __call__(self, *args, **kwargs):
        if not self._closing.is_set():
            try:
                self._pending.put_nowait((args, kwargs))
            except Full:
                pass

    def close(self):
        self._closing.set()

    def _drain(self):
        while True:
            try:
                args, kwargs = self._pending.get(timeout=0.1)
            except Empty:
                if self._closing.is_set():
                    return
                continue
            try:
                self._sink(*args, **kwargs)
            except Exception:
                pass
