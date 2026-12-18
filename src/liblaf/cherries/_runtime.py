# Copyright (c) 2026 liblaf
# ruff: noqa: EM101, EM102, TRY003
"""Capture experiment inputs before use and outputs when execution finishes."""

from __future__ import annotations

import ctypes
import fcntl
import inspect
import json
import logging
import math
import os
import select
import sys
import threading
import time
import uuid
from collections.abc import Callable, Generator, Iterator, Mapping, Sequence
from contextlib import (
    ExitStack,
    closing,
    contextmanager,
    redirect_stderr,
    redirect_stdout,
)
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, TextIO, cast, get_type_hints

import liblaf.logging as liblaf_logging
import polars as pl
from pydantic import BaseModel

from . import _git
from ._io import (
    ARTIFACT_ROLES,
    atomic_bytes,
    copy,
    copy_artifact,
    dump_yaml,
    empty_artifacts,
    lock_run,
    now,
    run_directory,
    validate_metadata,
    write_yaml,
)
from ._version import __version__

type Pathish = str | os.PathLike[str]
METRIC_SCHEMA = {
    "key": pl.String,
    "value": pl.Float64,
    "step": pl.Int64,
    "timestamp_ms": pl.Int64,
}
_logger = logging.getLogger("liblaf.cherries")
_entry: Path | None = None
_declarations: dict[str, set[Path]] = {role: set() for role in ARTIFACT_ROLES}
_active: _Run | _DebugRun | None = None


class BaseConfig(BaseModel):
    """Base model for experiment parameters serialized into `run.yaml`.

    Subclass `BaseConfig` in an experiment script and annotate the first
    parameter of `main` with that subclass so [`run`][liblaf.cherries.run]
    instantiates it and records `model_dump(mode="json")` under `params`.
    """


def _check_int(name: str, value: int) -> None:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int, got {type(value).__name__}")
    if not -(1 << 63) <= value < (1 << 63):
        raise ValueError(f"{name} must fit in a signed 64-bit integer")


def _script() -> Path:
    global _entry  # noqa: PLW0603
    main_file = getattr(sys.modules.get("__main__"), "__file__", None)
    if not main_file:
        raise RuntimeError("Cherries requires running from a Python script file")
    entry = Path(cast("str", main_file)).resolve()
    if entry.parent.name != "src":
        raise RuntimeError(
            f"Experiment script must reside in a 'src/' directory: {entry}"
        )
    if _entry != entry:
        for paths in _declarations.values():
            paths.clear()
        _entry = entry
    return entry


def _resolve_under(subdir: str, path: Pathish) -> Path:
    base = (_script().parent.parent / subdir).resolve()
    result = (base / path).resolve()
    if result == base or not result.is_relative_to(base):
        raise ValueError(f"Path must be inside {base}: {path}")
    return result


def _path(role: str, path: Pathish) -> Path:
    result = _resolve_under("data", path)
    if _active is None:
        _declarations[role].add(result)
    elif isinstance(_active, _Run) and result not in _active.paths[role]:
        if role == "inputs":
            _collect_role(_active, role, {result})
        _active.paths[role].add(result)
    if role == "outputs":
        result.parent.mkdir(parents=True, exist_ok=True)
    return result


def input(path: Pathish) -> Path:  # noqa: A001
    """Resolve a working input inside `<study>/data` and save it before use.

    A declaration at module scope is captured at the start of each recorded
    run. During a run, the first call saves the input before returning its
    working path. Keep that file or directory unchanged throughout the run.

    Args:
        path: Path relative to `<study>/data` (or an absolute path inside it).

    Returns:
        Absolute resolved path inside `<study>/data`.

    Raises:
        FileNotFoundError: If the input is missing when Cherries captures it.
        ValueError: If `path` resolves to `<study>/data` itself or escapes it.
    """
    return _path("inputs", path)


def output(path: Pathish) -> Path:
    """Resolve an output path inside `<study>/data`, creating parent directories.

    Each recorded run saves the final contents of its outputs at the end.
    Use a path separate from the inputs. Declarations at module scope apply
    to each run, and declarations inside the experiment apply only to that run.

    Args:
        path: Path relative to `<study>/data` (or an absolute path inside it).

    Returns:
        Absolute resolved path inside `<study>/data`.

    Raises:
        ValueError: If `path` resolves to `<study>/data` itself or escapes it.
    """
    return _path("outputs", path)


def tmp(path: Pathish) -> Path:
    """Resolve a scratch path inside `<study>/tmp`, creating parent directories.

    Files under `<study>/tmp` are never copied into run records.

    Args:
        path: Path relative to `<study>/tmp` (or an absolute path inside it).

    Returns:
        Absolute resolved path inside `<study>/tmp`.

    Raises:
        ValueError: If `path` resolves to `<study>/tmp` itself or escapes it.
    """
    result = _resolve_under("tmp", path)
    result.parent.mkdir(parents=True, exist_ok=True)
    return result


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        view = view[written:]


def _write_prefixed(stream: BinaryIO, chunk: bytes, *, at_line_start: bool) -> bool:
    stamp: bytes | None = None
    start = 0
    length = len(chunk)
    while start < length:
        if at_line_start:
            if stamp is None:
                stamp = f"{now()} ".encode("ascii")
            stream.write(stamp)
            at_line_start = False
        newline = chunk.find(b"\n", start)
        if newline == -1:
            stream.write(chunk[start:])
            break
        stream.write(chunk[start : newline + 1])
        start = newline + 1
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
            yield os.read(self.read_fd, capacity)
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
    ctypes.CDLL(None).fflush(None)


@contextmanager
def _capture(logs_dir: Path) -> Generator[None]:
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


@dataclass
class _DebugRun:
    step: int = 0


@dataclass
class _Run:
    directory: Path
    repo: Path
    entry: Path
    metadata: dict[str, Any]
    lock: ExitStack
    streams: ExitStack
    paths: dict[str, set[Path]]
    step: int = 0
    metrics: TextIO | None = None


def _current() -> _Run | _DebugRun:
    if _active is None:
        raise RuntimeError("No active Cherries run")
    return _active


def start(
    *,
    project: str | None = None,
    name: str | None = None,
    description: str | None = None,
    tags: Sequence[str] = (),
    params: Mapping[str, Any] | None = None,
    extras: Mapping[str, Any] | None = None,
) -> None:
    """Start an experiment at step `0` and save previously declared inputs.

    When `DEBUG=1` is set in the environment at start time, skips Git checks,
    log redirection, and all disk recording while keeping workspace path helpers
    and step tracking active.

    Args:
        project: Project name stored in `run.yaml`. Defaults to the repository
            name extracted from the `origin` Git remote URL.
        name: Human-readable run name. Defaults to the entry script stem.
        description: Optional run description.
        tags: Sequence of string tags attached to the run.
        params: Optional parameter mapping serialized into `run.yaml`.
        extras: Optional freeform extras mapping serialized into `run.yaml`.

    Raises:
        FileNotFoundError: If a previously declared input is missing.
        RuntimeError: If a run is already active, not running from a script
            file, or Git preflight / `origin` remote resolution fails.
        TypeError: If `tags` is passed as a bare `str`.
    """
    global _active  # noqa: PLW0603
    if _active is not None:
        raise RuntimeError("A Cherries run is already active")
    if isinstance(tags, str):
        raise TypeError("tags must be a sequence of strings, not str")
    if os.getenv("DEBUG") == "1":
        _active = _DebugRun()
        return
    start_time = now()
    entry = _script()
    repo = _git.root(entry.parent)
    _git.preflight(repo)
    resolved_project = project if project is not None else _git.project(repo)
    run_id = str(uuid.uuid7())
    data: dict[str, Any] = {
        "id": run_id,
        "version": __version__,
        "project": resolved_project,
        "name": entry.stem if name is None else name,
        **({"description": description} if description is not None else {}),
        "tags": list(tags),
        "extras": dict(extras or {}),
        "time": {
            "start": start_time,
            "end": None,
        },
        "source": None,
        "params": dict(params or {}),
        "artifacts": empty_artifacts(),
    }
    validate_metadata(data, expected_run_id=run_id, unfinished=True)
    encoded = dump_yaml(data).encode("utf-8")
    store_root = _git.main_root(repo) / "cherries"
    directory = run_directory(store_root / "runs", run_id, start_time, unfinished=True)
    directory.mkdir(parents=True)
    with ExitStack() as setup:
        lock = setup.enter_context(ExitStack())
        streams = setup.enter_context(ExitStack())
        lock.enter_context(lock_run(directory))
        atomic_bytes(directory / "run.yaml", encoded)
        streams.enter_context(_capture(directory / "logs"))
        _logger.info("Cherries started %s", run_id)
        paths = {role: declared.copy() for role, declared in _declarations.items()}
        current = _Run(directory, repo, entry, data, lock, streams, paths)
        try:
            _collect_role(current, "inputs", paths["inputs"])
        except Exception:
            _logger.exception("Cherries could not capture the declared inputs")
            raise
        setup.pop_all()
        _active = current


def _collect_role(current: _Run, role: str, paths: set[Path]) -> list[Path]:
    if not paths:
        return []
    missing: list[Path] = []
    directory = current.directory / role
    root = (current.entry.parent.parent / "data").resolve()
    entries = current.metadata["artifacts"][role]
    try:
        for source in sorted(paths):
            try:
                source.stat()
            except FileNotFoundError:
                if role == "inputs":
                    raise
                missing.append(source)
                continue
            copy_artifact(source, root, directory, entries)
    finally:
        if entries:
            current.metadata["artifacts"][role] = dict(sorted(entries.items()))
            write_yaml(current.directory / "run.yaml", current.metadata)
    return missing


def _save_record(current: _Run, *, publish: bool) -> None:
    current.metadata["time"]["end"] = now()
    write_yaml(current.directory / "run.yaml", current.metadata)
    missing = _collect_role(current, "outputs", current.paths["outputs"])
    if current.metrics is not None:
        current.metrics.close()
        current.metrics = None
        path = current.directory / "metrics.jsonl"
        pl.scan_ndjson(
            path,
            schema={**METRIC_SCHEMA, "value": pl.String},
        ).with_columns(pl.col("value").cast(pl.Float64)).select(
            list(METRIC_SCHEMA),
        ).sink_parquet(current.directory / "metrics.parquet")
        path.unlink()
    source = _git.capture(current.repo)
    current.metadata["source"] = {
        "entry": current.entry.relative_to(current.repo).as_posix(),
        "base": source.base,
        "head": source.head,
    }
    source_dir = current.directory / "src"
    copy(current.entry, source_dir / current.entry.name)
    if source.patch:
        atomic_bytes(source_dir / "diff.patch", source.patch)
    validate_metadata(
        current.metadata,
        expected_run_id=current.directory.name.removesuffix(".tmp"),
        unfinished=not publish,
    )
    write_yaml(current.directory / "run.yaml", current.metadata)
    if publish and missing:
        raise FileNotFoundError(
            "Missing declared artifacts: " + ", ".join(map(str, missing))
        )
    _logger.info("Cherries saved %s", current.metadata["id"])


def _finish(current: _Run, *, publish: bool) -> None:
    global _active  # noqa: PLW0603
    try:
        with current.lock:
            with current.streams:
                _save_record(current, publish=publish)
            if publish:
                destination = current.directory.with_name(current.metadata["id"])
                current.directory.rename(destination)
    finally:
        _active = None


def end() -> None:
    """Finish the active run, saving outputs, metrics, and Git state.

    Finalizes the `.tmp` directory atomically on success. Under `DEBUG=1`,
    simply ends debug mode without writing to disk.

    Raises:
        RuntimeError: If no run is active or end-of-run capture fails.
    """
    global _active  # noqa: PLW0603
    current = _current()
    if isinstance(current, _DebugRun):
        _active = None
        return
    _finish(current, publish=True)


def _resolve_config_type(main: Callable[..., Any]) -> type[BaseModel] | None:
    if (
        inspect.iscoroutinefunction(main)
        or inspect.isasyncgenfunction(main)
        or inspect.isgeneratorfunction(main)
    ):
        raise TypeError(
            "Expected a synchronous experiment function that runs to completion"
        )
    parameters = list(inspect.signature(main).parameters.values())
    required = [
        param
        for param in parameters
        if param.default is inspect.Parameter.empty
        and param.kind
        not in {inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD}
    ]
    name = getattr(main, "__name__", repr(main))
    if len(required) > 1:
        raise TypeError(f"{name} must accept at most one required config parameter")
    if required and required[0].kind is inspect.Parameter.KEYWORD_ONLY:
        raise TypeError(
            f"Config parameter {required[0].name!r} of {name} must be positional"
        )
    if not parameters or parameters[0].kind not in {
        inspect.Parameter.POSITIONAL_ONLY,
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
    }:
        return None
    first = parameters[0]
    config_type = get_type_hints(main).get(first.name)
    if not (isinstance(config_type, type) and issubclass(config_type, BaseModel)):
        raise TypeError(
            f"Parameter {first.name!r} of {name} must be annotated with a BaseConfig subclass, got {config_type!r}"
        )
    return config_type


def run[T](
    main: Callable[..., T],
    *,
    project: str | None = None,
    name: str | None = None,
    description: str | None = None,
    tags: Sequence[str] = (),
    extras: Mapping[str, Any] | None = None,
) -> T:
    """Run an experiment and return the value produced by `main`.

    If `main` declares a positional parameter, its type annotation must be a
    [`BaseConfig`][liblaf.cherries.BaseConfig] (or Pydantic `BaseModel`)
    subclass. `run` instantiates it with no arguments, saves its JSON dump
    under `run.yaml`'s `params`, and passes the instance to `main`.

    When recording, Cherries saves the outputs before returning. Use the ID
    in the completion log with `cherries path` to locate the saved files.
    If `main` raises, Cherries tries to save the traceback, available files,
    metrics and Git state in the unfinished `.tmp` directory before
    re-raising the original exception.

    Args:
        main: Synchronous function taking either zero arguments or one
            `BaseConfig`-annotated positional parameter. Coroutines and
            generators are rejected before recording starts.
        project: Project name stored in `run.yaml`. Defaults to the repository
            name extracted from the `origin` Git remote URL.
        name: Human-readable run name. Defaults to the entry script stem.
        description: Optional run description.
        tags: Sequence of string tags attached to the run.
        extras: Optional freeform extras mapping stored in `run.yaml`.

    Returns:
        The return value of `main`, including in debug mode.

    Raises:
        RuntimeError: If a run is already active or Git preflight/capture fails.
        TypeError: If `main` has an unsupported signature or execution mode.
        FileNotFoundError: If an input is missing at capture time or an output
            is missing when the experiment finishes.
    """
    config_type = _resolve_config_type(main)
    start(
        project=project,
        name=name,
        description=description,
        tags=tags,
        extras=extras,
    )
    try:
        if config_type is not None:
            config = config_type()
            if isinstance(_active, _Run):
                _active.metadata["params"] = config.model_dump(mode="json")
                write_yaml(_active.directory / "run.yaml", _active.metadata)
            result = main(config)
        else:
            result = main()
    except BaseException as error:
        if isinstance(_active, _DebugRun):
            end()
            raise
        _logger.exception("Cherries run failed")
        try:
            current = _current()
            assert isinstance(current, _Run)
            _finish(current, publish=False)
        except Exception as recording_error:  # noqa: BLE001 - preserve the experiment failure
            error.add_note(f"Cherries recording failed: {recording_error}")
        raise
    end()
    return result


def log_metric(
    key: str,
    value: float,
    *,
    step: int | None = None,
    timestamp_ms: int | None = None,
) -> None:
    """Append and flush a single scalar metric for the active run.

    Args:
        key: Metric name.
        value: Numeric value (`NaN`, `inf`, and `-inf` are supported).
        step: Explicit step number. Defaults to [`get_step`][liblaf.cherries.get_step].
        timestamp_ms: Explicit Unix timestamp in milliseconds. Defaults to the
            current wall time.

    Raises:
        RuntimeError: If no run is active.
        TypeError: If `key`, `value`, `step`, or `timestamp_ms` has an invalid type.
        ValueError: If `step` or `timestamp_ms` exceeds the signed 64-bit range.
    """
    log_metrics({key: value}, step=step, timestamp_ms=timestamp_ms)


def log_metrics(
    metrics: Mapping[str, int | float],
    *,
    step: int | None = None,
    timestamp_ms: int | None = None,
) -> None:
    """Append a batch of metrics in mapping order and flush once.

    All rows in the batch share the same `step` and `timestamp_ms`.

    Args:
        metrics: Mapping of metric names to numeric values (`NaN`, `inf`, and
            `-inf` are supported).
        step: Explicit step number. Defaults to [`get_step`][liblaf.cherries.get_step].
        timestamp_ms: Explicit Unix timestamp in milliseconds. Defaults to the
            current wall time.

    Raises:
        RuntimeError: If no run is active.
        TypeError: If any key, value, `step`, or `timestamp_ms` has an invalid type.
        ValueError: If `step` or `timestamp_ms` exceeds the signed 64-bit range.
    """
    if step is not None:
        _check_int("step", step)
    if timestamp_ms is not None:
        _check_int("timestamp_ms", timestamp_ms)
    current = _current()
    if not metrics:
        return
    stamp = time.time_ns() // 1_000_000 if timestamp_ms is None else timestamp_ms
    resolved_step = current.step if step is None else step
    lines: list[str] = []
    for key, raw in metrics.items():
        if not isinstance(key, str):
            raise TypeError(f"Metric key must be a str, got {type(key).__name__}")
        if isinstance(raw, (bool, str, bytes, bytearray)):
            raise TypeError(f"Metric value must be numeric, got {type(raw).__name__}")
        value = float(raw)
        if isinstance(current, _DebugRun):
            continue
        encoded = (
            value
            if math.isfinite(value)
            else {math.inf: "Infinity", -math.inf: "-Infinity"}.get(value, "NaN")
        )
        row = {
            "key": key,
            "value": encoded,
            "step": resolved_step,
            "timestamp_ms": stamp,
        }
        lines.append(json.dumps(row, allow_nan=False) + "\n")
    if isinstance(current, _DebugRun):
        return
    if current.metrics is None:
        current.metrics = current.streams.enter_context(
            (current.directory / "metrics.jsonl").open("a", encoding="utf-8")
        )
    current.metrics.writelines(lines)
    current.metrics.flush()


def get_step() -> int:
    """Return the active run's current step, initially `0`.

    Raises:
        RuntimeError: If no run is active.
    """
    return _current().step


def set_step(step: int) -> None:
    """Set the active run's current step without auto-incrementing on log.

    Args:
        step: Integer step value.

    Raises:
        RuntimeError: If no run is active.
        TypeError: If `step` is not an `int` (or is a `bool`).
        ValueError: If `step` exceeds the signed 64-bit range.
    """
    _check_int("step", step)
    _current().step = step
