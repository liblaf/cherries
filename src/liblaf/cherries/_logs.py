# Copyright (c) 2026 liblaf
"""Mirror Python and native stdout/stderr and Python logging into run logs."""

from __future__ import annotations

import ctypes
import fcntl
import logging
import os
import select
import sys
import threading
from collections.abc import Generator, Iterator
from contextlib import (
    ExitStack,
    closing,
    contextmanager,
    redirect_stderr,
    redirect_stdout,
)
from pathlib import Path
from typing import BinaryIO

import liblaf.logging as liblaf_logging

from ._io import now

_LIBC = ctypes.CDLL(None)
_FFLUSH = _LIBC.fflush
_FFLUSH.argtypes = [ctypes.c_void_p]
_FFLUSH.restype = ctypes.c_int


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        view = view[written:]


def _write_prefixed(stream: BinaryIO, chunk: bytes, *, at_line_start: bool) -> bool:
    stamp: bytes | None = None
    start_index = 0
    length = len(chunk)
    while start_index < length:
        if at_line_start:
            if stamp is None:
                stamp = f"{now()} ".encode("ascii")
            stream.write(stamp)
            at_line_start = False
        newline = chunk.find(b"\n", start_index)
        if newline == -1:
            stream.write(chunk[start_index:])
            break
        stream.write(chunk[start_index : newline + 1])
        start_index = newline + 1
        at_line_start = True
    stream.flush()
    return at_line_start


class _StreamTee:
    """Mirror one OS file descriptor to its original target and a timestamped log."""

    def __init__(self, fd: int, log_path: Path) -> None:
        self._error: Exception | None = None
        with ExitStack() as cleanup:
            self.saved_fd = os.dup(fd)
            cleanup.callback(os.close, self.saved_fd)
            self.log = cleanup.enter_context(log_path.open("ab"))
            self._stop = os.eventfd(0)
            cleanup.callback(os.close, self._stop)
            self.read_fd, write_fd = os.pipe()
            cleanup.callback(os.close, self.read_fd)
            self.redirected = cleanup.enter_context(
                os.fdopen(write_fd, "w", encoding="utf-8", buffering=1)
            )
            os.dup2(write_fd, fd)
            cleanup.callback(os.dup2, self.saved_fd, fd)
            self._thread = threading.Thread(
                target=self._pump, name=f"cherries-tee-{fd}", daemon=True
            )
            self._thread.start()
            self._cleanup = cleanup.pop_all()

    def _chunks(self) -> Iterator[bytes]:
        poller = select.poll()
        poller.register(self.read_fd, select.POLLIN)
        poller.register(self._stop, select.POLLIN)
        while self._stop not in dict(poller.poll()):
            chunk = os.read(self.read_fd, 65536)
            if not chunk:
                return
            yield chunk

        # A child process can hold stdout open indefinitely. Drain what was
        # queued at the end of the experiment without waiting for EOF.
        os.set_blocking(self.read_fd, False)
        capacity = fcntl.fcntl(self.read_fd, fcntl.F_GETPIPE_SZ)
        try:
            if chunk := os.read(self.read_fd, capacity):
                yield chunk
        except BlockingIOError:
            return

    def _pump(self) -> None:
        at_line_start = True
        mirror_open = True
        for chunk in self._chunks():
            if mirror_open:
                try:
                    _write_all(self.saved_fd, chunk)
                except OSError:
                    mirror_open = False
            if self._error is None:
                try:
                    at_line_start = _write_prefixed(
                        self.log, chunk, at_line_start=at_line_start
                    )
                except Exception as error:  # noqa: BLE001 - re-raised on the main thread
                    # Keep draining the pipe so the experiment can reach end().
                    self._error = error

    def close(self) -> None:
        with self._cleanup:
            os.eventfd_write(self._stop, 1)
            self._thread.join()
            if self._error is not None:
                raise self._error


def _flush_streams() -> None:
    sys.stdout.flush()
    sys.stderr.flush()
    _FFLUSH(None)


@contextmanager
def capture(logs_dir: Path) -> Generator[None]:
    """Capture Python and native streams, then restore the caller's logging."""
    logs_dir.mkdir()
    _flush_streams()
    with ExitStack() as cleanup:
        stdout = cleanup.enter_context(closing(_StreamTee(1, logs_dir / "stdout.log")))
        stderr = cleanup.enter_context(closing(_StreamTee(2, logs_dir / "stderr.log")))
        cleanup.enter_context(redirect_stdout(stdout.redirected))
        cleanup.enter_context(redirect_stderr(stderr.redirected))
        cleanup.callback(_flush_streams)

        root = logging.getLogger()
        cleanup.callback(root.setLevel, root.level)
        # Detach the caller's handlers before force=True can close them.
        for handler in reversed(root.handlers.copy()):
            root.removeHandler(handler)
            cleanup.callback(root.addHandler, handler)

        log_path = logs_dir / "root.log"
        log_path.touch()
        liblaf_logging.init(file=log_path, force=True)
        cleanup.callback(liblaf_logging.restore)
        for handler in root.handlers:
            cleanup.callback(handler.close)
            cleanup.callback(handler.flush)
            cleanup.callback(root.removeHandler, handler)
        yield
