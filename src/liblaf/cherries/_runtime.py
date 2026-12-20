# Copyright (c) 2026 liblaf
# ruff: noqa: EM101, EM102, TRY003
"""Capture source and inputs at start, isolate outputs, and sync on finish."""

from __future__ import annotations

import ctypes
import fcntl
import functools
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
from types import TracebackType
from typing import Any, BinaryIO, Self, TextIO, cast, get_type_hints

import liblaf.logging as liblaf_logging
import polars as pl
from pydantic import BaseModel
from pydantic_settings import BaseSettings, SettingsConfigDict

from . import _git
from ._io import (
    METRIC_SCHEMA,
    Pathish,
    atomic_bytes,
    copy_input,
    dump_yaml,
    empty_artifacts,
    index_outputs,
    is_valid_relpath,
    lock_run,
    now,
    run_directory,
    sync_outputs,
    validate_metadata,
    write_yaml,
)
from ._version import __version__

_logger = logging.getLogger("liblaf.cherries")
_entry: Path | None = None
_input_declarations: list[tuple[Path, str]] = []
_active: _Run | _DebugRun | None = None
_active_handle: ActiveRun | None = None


class BaseConfig(BaseSettings):
    """Base model for experiment parameters serialized into `run.yaml`.

    Subclass `BaseConfig` in an experiment script and annotate the first
    parameter of `main` with that subclass so [`run`][liblaf.cherries.run]
    parses CLI arguments into it (when no explicit `config` is passed) and
    records `model_dump(mode="json")` under `params`.
    """

    model_config = SettingsConfigDict(
        cli_kebab_case=True,
        cli_implicit_flags="dual",
        cli_parse_args=False,
    )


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
        _input_declarations.clear()
        _entry = entry
    return entry


def _resolve_under(subdir: str, path: Pathish) -> Path:
    base = (_script().parent.parent / subdir).resolve()
    result = (base / path).resolve()
    if result == base or not result.is_relative_to(base):
        raise ValueError(f"Path must be inside {base}: {path}")
    return result


def _resolve_input(path: Pathish, name: str | None) -> tuple[Path, str]:
    data_root = (_script().parent.parent / "data").resolve()
    raw = Path(path)
    candidate = raw if raw.is_absolute() else data_root / raw
    lexical = Path(os.path.normpath(candidate))
    resolved = candidate.resolve()
    if data_root in {lexical, resolved}:
        raise ValueError(f"Path must not be {data_root} itself: {path}")
    if name is not None:
        if not is_valid_relpath(name):
            raise ValueError(f"Invalid input name: {name}")
        logical = name
    elif lexical.is_relative_to(data_root):
        logical = lexical.relative_to(data_root).as_posix()
    elif resolved.is_relative_to(data_root):
        logical = resolved.relative_to(data_root).as_posix()
    else:
        logical = resolved.name
        if not is_valid_relpath(logical):
            raise ValueError(f"Cannot infer input name for {resolved}; pass name=")
    return resolved, logical


def input(path: Pathish, *, name: str | None = None) -> Path:  # noqa: A001
    """Resolve an input file or directory and save a copy before use.

    Relative paths resolve under `<study>/data`; absolute paths (or relative
    paths leaving `<study>/data`) may point anywhere on disk. A declaration at
    module scope is captured when recording starts. During a run, the first
    call saves the input before returning its resolved path. Keep that file or
    directory unchanged throughout the run.

    Args:
        path: Path relative to `<study>/data`, or an absolute path anywhere.
        name: Optional relative POSIX path stored under `<run>/inputs/`.
            Defaults to the path relative to `<study>/data` when inside it, or
            to the resolved basename for external paths.

    Returns:
        Absolute resolved path to read from.

    Raises:
        FileNotFoundError: If the input is missing when Cherries captures it.
        ValueError: If `path` resolves to `<study>/data` itself, `name` is
            invalid, or two different inputs map to the same archive path.
    """
    resolved, logical = _resolve_input(path, name)
    if _active is None:
        item = (resolved, logical)
        if item not in _input_declarations:
            _input_declarations.append(item)
    elif isinstance(_active, _Run):
        item = (resolved, logical)
        if item not in _active.inputs:
            _collect_inputs(_active, [item])
            _active.inputs.add(item)
    return resolved


def output(path: Pathish) -> Path:
    """Resolve an isolated output path for the active run.

    Must be called while a Cherries run is active (after [`start`][liblaf.cherries.start]
    or inside `main` passed to [`run`][liblaf.cherries.run]). In normal mode,
    returns `<run-dir>.tmp/outputs/<path>` so concurrent runs never overwrite
    each other; on successful completion, Cherries hashes the outputs and
    syncs them back to `<study>/data/<path>` using reflinks where supported.
    Under `DEBUG=1`, writes directly inside `<study>/data/`.

    Args:
        path: Path relative to outputs (or an absolute path inside the active
            outputs directory).

    Returns:
        Absolute resolved output path with parent directories created.

    Raises:
        RuntimeError: If no run is active.
        ValueError: If `path` resolves to the outputs root itself or escapes it.
    """
    current = _current()
    if isinstance(current, _DebugRun):
        result = _resolve_under("data", path)
        result.parent.mkdir(parents=True, exist_ok=True)
        return result
    outputs_root = (current.directory / "outputs").resolve()
    raw = Path(path)
    result = (raw if raw.is_absolute() else outputs_root / raw).resolve()
    if result == outputs_root or not result.is_relative_to(outputs_root):
        raise ValueError(f"Path must be inside {outputs_root}: {path}")
    result.parent.mkdir(parents=True, exist_ok=True)
    current.outputs.add(result)
    return result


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
    run_id: str
    step: int = 0
    directory: Path | None = None


@dataclass
class _Run:
    run_id: str
    directory: Path
    repo: Path
    entry: Path
    metadata: dict[str, Any]
    lock: ExitStack
    streams: ExitStack
    inputs: set[tuple[Path, str]]
    input_sources: dict[str, Path]
    outputs: set[Path]
    step: int = 0
    metrics: TextIO | None = None


class ActiveRun:
    """Handle to an active (or just-finished) Cherries run.

    Returned by [`start`][liblaf.cherries.start] and
    [`active_run`][liblaf.cherries.active_run]. Supports use as a context
    manager: normal exit calls [`end`][liblaf.cherries.end] and updates
    [`dir`][liblaf.cherries.ActiveRun.dir] to the finalized directory, while
    exceptions preserve diagnostics in the `.tmp` directory.
    """

    def __init__(self, state: _Run | _DebugRun) -> None:
        self._state = state

    @property
    def id(self) -> str:
        """Return the run's UUIDv7 identifier."""
        return self._state.run_id

    @property
    def dir(self) -> Path:
        """Return the run directory (`.tmp` while active, finalized after `end()`)."""
        directory = self._state.directory
        if directory is None:
            raise RuntimeError("No run directory in DEBUG=1 mode")
        return directory

    @property
    def debug(self) -> bool:
        """Return whether this run is executing in `DEBUG=1` mode."""
        return isinstance(self._state, _DebugRun)

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        if _active is not self._state:
            return
        if exc_type is None or isinstance(self._state, _DebugRun):
            end()
            return
        exc_info = (exc_type, exc_val, exc_tb) if exc_val is not None else True
        _logger.error("Cherries run failed", exc_info=exc_info)
        try:
            _finish(self._state, publish=False)
        except Exception as recording_error:  # noqa: BLE001 - preserve the experiment failure
            if exc_val is not None:
                exc_val.add_note(f"Cherries recording failed: {recording_error}")


def _current() -> _Run | _DebugRun:
    if _active is None:
        raise RuntimeError("No active Cherries run")
    return _active


def active_run() -> ActiveRun:
    """Return the active [`ActiveRun`][liblaf.cherries.ActiveRun] handle.

    Raises:
        RuntimeError: If no run is active.
    """
    if _active_handle is None:
        raise RuntimeError("No active Cherries run")
    return _active_handle


def start(
    *,
    project: str | None = None,
    name: str | None = None,
    description: str | None = None,
    tags: Sequence[str] = (),
    params: Mapping[str, Any] | None = None,
    extras: Mapping[str, Any] | None = None,
) -> ActiveRun:
    """Start an experiment at step `0`, capturing Git source and declared inputs.

    Returns an [`ActiveRun`][liblaf.cherries.ActiveRun] handle that also works
    as a context manager (`with cherries.start() as run:`). When `DEBUG=1` is
    set in the environment at start time, skips Git checks, log redirection,
    and all disk recording while still returning a handle with a UUIDv7 `id`.

    Args:
        project: Project name stored in `run.yaml`. Defaults to the repository
            name extracted from the `origin` Git remote URL.
        name: Human-readable run name. Defaults to the entry script stem.
        description: Optional run description.
        tags: Sequence of string tags attached to the run.
        params: Optional parameter mapping serialized into `run.yaml`.
        extras: Optional freeform extras mapping serialized into `run.yaml`.

    Returns:
        Active run handle with `id`, `dir`, and context-manager lifecycle.

    Raises:
        FileNotFoundError: If a previously declared input is missing.
        RuntimeError: If a run is already active, not running from a script
            file, or Git capture / `origin` remote resolution fails.
        TypeError: If `tags` is passed as a bare `str`.
    """
    global _active, _active_handle  # noqa: PLW0603
    if _active is not None:
        raise RuntimeError("A Cherries run is already active")
    if isinstance(tags, str):
        raise TypeError("tags must be a sequence of strings, not str")
    if os.getenv("DEBUG") == "1":
        debug_state = _DebugRun(run_id=str(uuid.uuid7()))
        handle = ActiveRun(debug_state)
        _active = debug_state
        _active_handle = handle
        return handle
    start_time = now()
    entry = _script()
    repo = _git.root(entry.parent)
    entry_bytes = entry.read_bytes()
    source = _git.capture(repo)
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
        "source": {
            "entry": entry.relative_to(repo).as_posix(),
            "base": source.base,
            "head": source.head,
        },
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
        source_dir = directory / "src"
        atomic_bytes(source_dir / entry.name, entry_bytes)
        if source.patch:
            atomic_bytes(source_dir / "diff.patch", source.patch)
        atomic_bytes(directory / "run.yaml", encoded)
        streams.enter_context(_capture(directory / "logs"))
        _logger.info("Cherries started %s", run_id)
        declared = list(_input_declarations)
        current = _Run(
            run_id=run_id,
            directory=directory,
            repo=repo,
            entry=entry,
            metadata=data,
            lock=lock,
            streams=streams,
            inputs=set(declared),
            input_sources={},
            outputs=set(),
        )
        try:
            _collect_inputs(current, declared)
        except Exception:
            _logger.exception("Cherries could not capture the declared inputs")
            raise
        setup.pop_all()
        handle = ActiveRun(current)
        _active = current
        _active_handle = handle
        return handle


def _collect_inputs(current: _Run, items: Sequence[tuple[Path, str]]) -> None:
    if not items:
        return
    directory = current.directory / "inputs"
    entries = current.metadata["artifacts"]["inputs"]
    try:
        for source, logical in sorted(items, key=lambda pair: (pair[1], pair[0])):
            source.stat()
            copy_input(source, logical, directory, entries, current.input_sources)
    finally:
        if entries:
            current.metadata["artifacts"]["inputs"] = dict(sorted(entries.items()))
            write_yaml(current.directory / "run.yaml", current.metadata)


def _save_record(current: _Run, *, publish: bool) -> dict[str, dict[str, Any]]:
    current.metadata["time"]["end"] = now()
    write_yaml(current.directory / "run.yaml", current.metadata)
    outputs_dir = current.directory / "outputs"
    output_entries, missing = index_outputs(outputs_dir, current.outputs)
    current.metadata["artifacts"]["outputs"] = output_entries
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
    validate_metadata(
        current.metadata,
        expected_run_id=current.run_id,
        unfinished=not publish,
    )
    write_yaml(current.directory / "run.yaml", current.metadata)
    if publish and missing:
        raise FileNotFoundError(
            "Missing declared artifacts: " + ", ".join(map(str, missing))
        )
    _logger.info("Cherries saved %s", current.run_id)
    return output_entries


def _finish(current: _Run, *, publish: bool) -> None:
    global _active, _active_handle  # noqa: PLW0603
    try:
        with current.lock:
            with current.streams:
                output_entries = _save_record(current, publish=publish)
            if publish:
                destination = current.directory.with_name(current.run_id)
                current.directory.rename(destination)
                current.directory = destination
                if output_entries:
                    sync_outputs(
                        destination / "outputs",
                        (current.entry.parent.parent / "data").resolve(),
                        output_entries,
                    )
    finally:
        _active = None
        _active_handle = None


def end() -> None:
    """Finish the active run, indexing outputs, publishing, and syncing to `<study>/data/`.

    Finalizes the `.tmp` directory atomically on success before syncing outputs
    back to `<study>/data/`. Under `DEBUG=1`, simply ends debug mode without
    writing to disk.

    Raises:
        RuntimeError: If no run is active.
        FileNotFoundError: If a declared output is missing.
        ValueError: If outputs contain symlinks, hard links, or unregistered files.
        OSError: If log flushing, publishing, or syncing outputs fails.
    """
    global _active, _active_handle  # noqa: PLW0603
    current = _current()
    if isinstance(current, _DebugRun):
        _active = None
        _active_handle = None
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
    hint_target: Any = main
    if isinstance(main, functools.partial):
        hint_target = main.func
    elif not inspect.isroutine(main) and callable(main):
        hint_target = main.__call__
    config_type = get_type_hints(hint_target).get(first.name)
    if not (isinstance(config_type, type) and issubclass(config_type, BaseModel)):
        raise TypeError(
            f"Parameter {first.name!r} of {name} must be annotated with a BaseConfig subclass, got {config_type!r}"
        )
    return config_type


def _resolve_config(
    main: Callable[..., Any],
    config_type: type[BaseModel] | None,
    config: BaseModel | None,
) -> BaseModel | None:
    name = getattr(main, "__name__", repr(main))
    if config is not None:
        if not isinstance(config, BaseModel):
            raise TypeError(
                f"config must be a BaseConfig instance, got {type(config).__name__}"
            )
        if config_type is None:
            raise TypeError(f"{name} does not accept a config parameter")
        if not isinstance(config, config_type):
            raise TypeError(
                f"Expected {config_type.__name__} for {name}, got {type(config).__name__}"
            )
        return config
    if config_type is None:
        return None
    if issubclass(config_type, BaseSettings):
        return config_type(_cli_parse_args=True)
    return config_type()


def run[T](
    main: Callable[..., T],
    *,
    config: BaseModel | None = None,
    project: str | None = None,
    name: str | None = None,
    description: str | None = None,
    tags: Sequence[str] = (),
    extras: Mapping[str, Any] | None = None,
) -> T:
    """Run an experiment and return the value produced by `main`.

    If `main` declares a positional parameter, its type annotation must be a
    [`BaseConfig`][liblaf.cherries.BaseConfig] (or Pydantic `BaseModel`)
    subclass. When `config` is omitted, `run` instantiates the subclass before
    starting recording (parsing CLI flags for `BaseConfig` / `BaseSettings`),
    saves `model_dump(mode="json")` under `run.yaml`'s `params`, and passes the
    instance to `main`.

    Args:
        main: Synchronous function taking either zero arguments or one
            `BaseConfig`-annotated positional parameter. Coroutines and
            generators are rejected before recording starts.
        config: Optional pre-constructed config instance, skipping CLI parsing.
        project: Project name stored in `run.yaml`. Defaults to the repository
            name extracted from the `origin` Git remote URL.
        name: Human-readable run name. Defaults to the entry script stem.
        description: Optional run description.
        tags: Sequence of string tags attached to the run.
        extras: Optional freeform extras mapping stored in `run.yaml`.

    Returns:
        The return value of `main`, including in debug mode.

    Raises:
        RuntimeError: If a run is already active or Git capture fails.
        TypeError: If `main` or `config` has an unsupported signature or type.
        FileNotFoundError: If an input is missing at capture time or an output
            is missing when the experiment finishes.
    """
    config_type = _resolve_config_type(main)
    resolved_config = _resolve_config(main, config_type, config)
    params: Mapping[str, Any] | None = None
    if resolved_config is not None and os.getenv("DEBUG") != "1":
        params = resolved_config.model_dump(mode="json")
    with start(
        project=project,
        name=name,
        description=description,
        tags=tags,
        params=params,
        extras=extras,
    ):
        return main(resolved_config) if resolved_config is not None else main()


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
