"""Authenticated runtime subprocess plumbing shared by the two DSH profiles."""

from __future__ import annotations

from collections.abc import Callable
import json
import os
from pathlib import Path
from queue import Empty, Queue
import signal
import subprocess
import sys
from threading import Event, Lock, Thread
import time

from .dsh_profile import isolated_environment
from .observation_v2.routes import CloudRouteError
from .telemetry import TelemetryDelivery

_STOP = object()
_PROGRESS_LIMIT = 8


class SDKWorker:
    def __init__(self, home: Path, token: str, *, label: str) -> None:
        self._label = label
        if not sys.executable:
            raise CloudRouteError(f"{self._label} requires a Python executable")
        worker = Path(__file__).with_name("dsh_worker.py")
        self._process = subprocess.Popen(
            [sys.executable, "-I", "-u", str(worker)], cwd=home,
            env=isolated_environment(home, token), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, encoding="utf-8", bufsize=1,
            start_new_session=os.name == "posix",
        )
        self._stdin_lock = Lock()
        self._output: Queue = Queue()
        self._progress_lock = Lock()
        self._progress: tuple[str, Callable[[dict], None]] | None = None
        self._progress_delivery: TelemetryDelivery | None = None
        self._reader = Thread(target=self._read, daemon=True, name="mochi-dsh-sdk")
        self._reader.start()

    def _read(self) -> None:
        assert self._process.stdout is not None
        try:
            for line in self._process.stdout:
                frame = json.loads(line)
                if isinstance(frame, dict) and frame.get("kind") == "progress":
                    with self._progress_lock:
                        binding = self._progress
                        delivery = self._progress_delivery
                        if (binding is not None and delivery is not None and frame.get("request_id") == binding[0]
                                and frame.keys() == {"kind", "request_id", "stage"} and frame["stage"] == "preparing"):
                            self._progress = None
                            delivery(binding[1], frame)
                    continue
                if isinstance(frame, dict) and frame.get("kind") == "result":
                    with self._progress_lock:
                        if self._progress is not None and frame.get("request_id") == self._progress[0]:
                            self._progress = None
                self._output.put(frame)
        except (ValueError, OSError):
            pass
        finally:
            self._output.put(_STOP)

    def _write(self, value: dict) -> None:
        assert self._process.stdin is not None
        with self._stdin_lock:
            self._process.stdin.write(json.dumps(value, ensure_ascii=False, allow_nan=False) + "\n")
            self._process.stdin.flush()

    def request(
        self, value: dict, *, timeout: float, expected: str, cancelled: Event | None = None,
        on_progress: Callable[[dict], None] | None = None,
    ) -> dict:
        expires = time.monotonic() + timeout
        write_done: Queue = Queue(1)
        request_id = value.get("request_id")
        binding = (request_id, on_progress) if isinstance(request_id, str) and on_progress is not None else None

        def write() -> None:
            try:
                self._write(value)
            except (OSError, TypeError, ValueError):
                write_done.put(False)
            else:
                write_done.put(True)

        def receive(queue: Queue):
            while True:
                if cancelled is not None and cancelled.is_set():
                    raise CloudRouteError(f"{self._label} runtime was closed")
                remaining = expires - time.monotonic()
                if remaining <= 0:
                    raise CloudRouteError(f"{self._label} runtime timed out")
                try:
                    return queue.get(timeout=min(0.1, remaining))
                except Empty:
                    continue

        if binding is not None:
            with self._progress_lock:
                if self._progress_delivery is None:
                    self._progress_delivery = TelemetryDelivery(
                        lambda callback, frame: callback(frame), name="mochi-dsh-progress", capacity=_PROGRESS_LIMIT,
                    )
                self._progress = binding
        try:
            Thread(target=write, daemon=True, name="mochi-dsh-sdk-input").start()
            if not receive(write_done):
                raise CloudRouteError(f"{self._label} runtime is unavailable")
            response = receive(self._output)
        finally:
            if binding is not None:
                with self._progress_lock:
                    if self._progress is binding:
                        self._progress = None
        if response is _STOP or not isinstance(response, dict):
            raise CloudRouteError(f"{self._label} runtime exited unexpectedly")
        if response.get("kind") != expected:
            if response.get("error") == "ModuleNotFoundError":
                raise CloudRouteError(f"The {self._label} runtime is unavailable on this platform")
            raise CloudRouteError(f"{self._label} runtime could not complete the request")
        if binding is not None and response.get("request_id") != request_id:
            raise CloudRouteError(f"{self._label} runtime returned the wrong request")
        return response

    def close(self, *, in_flight: bool, abort: bool = False) -> None:
        process = self._process

        def kill() -> None:
            try:
                if os.name == "posix":
                    os.killpg(process.pid, signal.SIGKILL)
                else:
                    process.kill()
            except ProcessLookupError:
                pass

        try:
            if process.poll() is None:
                if abort:
                    kill()
                else:
                    self._write({"kind": "close"})
                    process.wait(1.5 if in_flight else 4.0)
        except (subprocess.TimeoutExpired, OSError, ValueError):
            if process.poll() is None:
                kill()
        finally:
            process.wait()
            self._reader.join(timeout=1)
            if self._progress_delivery is not None:
                self._progress_delivery.close()
            if process.stdin is not None:
                process.stdin.close()
            if process.stdout is not None:
                process.stdout.close()
