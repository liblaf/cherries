# Copyright (c) 2026 liblaf
"""Capture source at start, register files during a run, and sync on finish."""

from __future__ import annotations

import functools
import inspect
import json
import logging
import math
import os
import shutil
import sys
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import Any, Self, TextIO, cast, get_type_hints

import polars as pl
from pydantic import BaseModel
from pydantic_settings import BaseSettings, SettingsConfigDict

from . import _git, _logs
from ._io import (
    METRIC_SCHEMA,
    RunMeta,
    artifact_paths,
    atomic_bytes,
    copy_input,
    dump_yaml,
    empty_artifacts,
    files_to_copy,
    index_outputs,
    is_valid_relpath,
    lock_run,
    lock_store,
    now,
    prune_empty_parents,
    run_directory,
    sync_outputs,
    validate_metadata,
    validate_run_id,
    write_yaml,
)
from ._storage import (
    RUN_LOG_PATTERN,
    LocalStore,
    Run,
    RunStatus,
    default_store,
    require_finished,
    verify_run_metadata,
)
from ._version import __version__

_logger = logging.getLogger("liblaf.cherries")
_active: ActiveRun | None = None


# --- Experiment runner and configuration -------------------------------------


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


def _resolve_config_type(main: Callable[..., Any]) -> type[BaseModel] | None:
    target: Any = main.func if isinstance(main, functools.partial) else main
    if not inspect.isroutine(target) and callable(target):
        target = target.__call__
    if (
        inspect.iscoroutinefunction(target)
        or inspect.isasyncgenfunction(target)
        or inspect.isgeneratorfunction(target)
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
    config_type = get_type_hints(target).get(first.name)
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
        name=name,
        description=description,
        tags=tags,
        params=params,
        extras=extras,
    ):
        return main(resolved_config) if resolved_config is not None else main()


# --- Run lifecycle -----------------------------------------------------------


@dataclass
class _DebugRun:
    run_id: str
    step: int = 0
    directory: Path | None = None
    status: RunStatus = RunStatus.RUNNING


@dataclass
class _Run:
    run_id: str
    directory: Path
    store: LocalStore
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
    manager. Normal exit publishes the run and updates
    [`dir`][liblaf.cherries.ActiveRun.dir] to the finalized directory.
    Exceptions preserve diagnostics in the `.tmp` directory.
    """

    def __init__(self, state: _Run | _DebugRun) -> None:
        self._state = state

    @property
    def id(self) -> str:
        """Return the run's UUIDv7 identifier."""
        return self._state.run_id

    @property
    def status(self) -> RunStatus:
        """Return the current state, including after leaving the context."""
        if isinstance(self._state, _DebugRun):
            return self._state.status
        if self._state.directory.suffix != ".tmp":
            return RunStatus.FINISHED
        return RunStatus.RUNNING if _active is self else RunStatus.FAILED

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
        if _active is not self:
            return
        if exc_val is None or self.debug:
            _finish(self._state, publish=exc_val is None)
            return
        _logger.error("Cherries run failed: %s", self.id, exc_info=exc_val)
        try:
            _finish(self._state, publish=False)
        except Exception as recording_error:  # noqa: BLE001 - preserve the experiment failure
            exc_val.add_note(f"Cherries recording failed: {recording_error}")


def active_run() -> ActiveRun:
    """Return the active [`ActiveRun`][liblaf.cherries.ActiveRun] handle.

    Raises:
        RuntimeError: If no run is active.
    """
    if _active is None:
        raise RuntimeError("No active Cherries run")
    return _active


def _current() -> _Run | _DebugRun:
    # Module-level helpers share the handle's state without exposing it on the API.
    return active_run()._state  # noqa: SLF001


def start(
    *,
    name: str | None = None,
    description: str | None = None,
    tags: Sequence[str] = (),
    params: Mapping[str, Any] | None = None,
    extras: Mapping[str, Any] | None = None,
) -> ActiveRun:
    """Start an experiment at step `0` and capture its Git source.

    Returns an [`ActiveRun`][liblaf.cherries.ActiveRun] handle that also works
    as a context manager (`with cherries.start() as run:`). When `DEBUG=1` is
    set in the environment at start time, skips Git checks, log redirection,
    and all disk recording while still returning a handle with a UUIDv7 `id`.

    The project name comes from the repository's Git `origin` URL.

    Args:
        name: Human-readable run name. Defaults to the entry script stem.
        description: Optional run description.
        tags: Sequence of string tags attached to the run.
        params: Optional parameter mapping serialized into `run.yaml`.
        extras: Optional freeform extras mapping serialized into `run.yaml`.

    Returns:
        Active run handle with `id`, `dir`, `status`, `debug` and context-manager support.

    Raises:
        RuntimeError: If a run is already active, not running from a script
            file, or Git capture / `origin` remote resolution fails.
        TypeError: If `tags` is passed as a bare `str`.
    """
    global _active  # noqa: PLW0603
    if _active is not None:
        raise RuntimeError("A Cherries run is already active")
    if isinstance(tags, str):
        raise TypeError("tags must be a sequence of strings, not str")
    if os.getenv("DEBUG") == "1":
        _active = ActiveRun(_DebugRun(run_id=str(uuid.uuid7())))
        return _active
    start_time = now()
    entry = _script()
    store = LocalStore(entry.parent)
    repo = store.repo
    entry_bytes = entry.read_bytes()
    source = _git.capture(repo)
    run_id = str(uuid.uuid7())
    data: dict[str, Any] = {
        "id": run_id,
        "version": __version__,
        "project": store.project,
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
    directory = run_directory(store.runs_dir, run_id, start_time, unfinished=True)
    directory.mkdir(parents=True)
    with ExitStack() as setup:
        setup.callback(prune_empty_parents, directory.parent, store.root)
        setup.callback(shutil.rmtree, directory, ignore_errors=True)
        lock = setup.enter_context(ExitStack())
        streams = setup.enter_context(ExitStack())
        lock.enter_context(lock_run(directory))
        source_dir = directory / "src"
        atomic_bytes(source_dir / entry.name, entry_bytes)
        if source.patch:
            atomic_bytes(source_dir / "diff.patch", source.patch)
        atomic_bytes(directory / "run.yaml", encoded)
        streams.enter_context(_logs.capture(directory / "logs"))
        _logger.info("Cherries started %s", run_id)
        current = _Run(
            run_id=run_id,
            directory=directory,
            store=store,
            entry=entry,
            metadata=data,
            lock=lock,
            streams=streams,
            inputs=set(),
            input_sources={},
            outputs=set(),
        )
        setup.pop_all()
        _active = ActiveRun(current)
        return _active


def _save_record(current: _Run, *, publish: bool) -> dict[str, dict[str, Any]]:
    # Persist time.end before indexing outputs so end time excludes hashing.
    current.metadata["time"]["end"] = now()
    write_yaml(current.directory / "run.yaml", current.metadata)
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
    outputs_dir = current.directory / "outputs"
    output_entries, missing = index_outputs(outputs_dir, current.outputs)
    current.metadata["artifacts"]["outputs"] = output_entries
    validate_metadata(
        current.metadata,
        expected_run_id=current.run_id,
        unfinished=not publish,
    )
    write_yaml(current.directory / "run.yaml", current.metadata)
    if publish and missing:
        raise FileNotFoundError("Missing declared outputs: " + ", ".join(missing))
    return output_entries


def _finish(current: _Run | _DebugRun, *, publish: bool) -> None:
    global _active  # noqa: PLW0603
    try:
        if isinstance(current, _DebugRun):
            current.status = RunStatus.FINISHED if publish else RunStatus.FAILED
            return
        with current.lock:
            with current.streams:
                try:
                    output_entries = _save_record(current, publish=publish)
                except BaseException:
                    _logger.exception("Failed to save Cherries run %s", current.run_id)
                    raise
            if publish:
                destination = current.directory.with_name(current.run_id)
                with lock_store(current.store.root, shared=True):
                    current.directory.rename(destination)
                current.directory = destination
                print(f"Cherries saved {current.run_id}", file=sys.stderr)
                if output_entries:
                    sync_outputs(
                        destination / "outputs",
                        _study_dir(current) / "data",
                        output_entries,
                    )
    finally:
        _active = None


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
    _finish(_current(), publish=True)


# --- Path and artifact helpers -----------------------------------------------


def _script() -> Path:
    main_file = getattr(sys.modules.get("__main__"), "__file__", None)
    if not main_file:
        raise RuntimeError("Cherries requires running from a Python script file")
    entry = Path(cast("str", main_file)).resolve()
    if entry.parent.name != "src":
        raise RuntimeError(
            f"Experiment script must reside in a 'src/' directory: {entry}"
        )
    return entry


def _study_dir(current: _Run | _DebugRun | None = None) -> Path:
    entry = current.entry if isinstance(current, _Run) else _script()
    return entry.parent.parent


def _write_path(root: Path, path: str | os.PathLike[str]) -> Path:
    base = root.resolve()
    result = (base / path).resolve()
    if result == base or not result.is_relative_to(base):
        raise ValueError(f"Path must be inside {base}: {path}")
    result.parent.mkdir(parents=True, exist_ok=True)
    return result


def _resolve_input(
    path: str | os.PathLike[str],
    name: str | None,
    *,
    study: Path,
) -> tuple[Path, str]:
    data_root = (study / "data").resolve()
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


def _collect_inputs(
    current: _Run, files: Mapping[str, Path], *, upstream: RunMeta | None = None
) -> None:
    entries = current.metadata["artifacts"]["inputs"]
    count = len(entries)
    copy_input(
        files,
        current.directory / "inputs",
        entries,
        current.input_sources,
        upstream=upstream,
    )
    if len(entries) != count:
        current.metadata["artifacts"]["inputs"] = dict(sorted(entries.items()))
        write_yaml(current.directory / "run.yaml", current.metadata)


def input(path: str | os.PathLike[str], *, name: str | None = None) -> Path:  # noqa: A001
    """Capture an input file or directory and return the copy to read.

    Call this inside `main` or after [`start`][liblaf.cherries.start] once the
    configuration has been resolved. Repeated calls use the first copy.
    Treat it as read-only. If a reader needs adjacent files, register their
    containing directory together.

    Args:
        path: Path relative to `<study>/data`, or an absolute path anywhere.
        name: Optional relative POSIX path stored under `<run>/inputs/`.
            Defaults to the path relative to `<study>/data` when inside it, or
            to the resolved basename for external paths.

    Returns:
        Absolute path under the run's `inputs/`, or the original in debug mode.

    Raises:
        RuntimeError: If no run is active.
        FileNotFoundError: If the input is missing when Cherries captures it.
        ValueError: If `path` resolves to `<study>/data` itself, contains run
            logs, `name` is invalid, or two inputs share an archive path.
    """
    current = _current()
    resolved, logical = _resolve_input(path, name, study=_study_dir(current))
    if isinstance(current, _DebugRun):
        return resolved
    directory = current.directory / "inputs"
    captured = directory / logical
    if (resolved, logical) in current.inputs:
        return captured
    with lock_store(current.store.root, shared=True):
        files = {}
        for src, dst in files_to_copy(resolved, captured):
            if src.full_match(RUN_LOG_PATTERN):
                raise ValueError(f"Cannot register a Cherries log as input: {src}")
            files[dst.relative_to(directory).as_posix()] = src
        _collect_inputs(current, files)
        if not files:
            captured.mkdir(parents=True, exist_ok=True)
        current.inputs.add((resolved, logical))
    return captured


def input_from(
    run_id: str,
    name: str | os.PathLike[str],
    digest: str | None = None,
) -> Path:
    """Read a named output of a finished local run during the current run.

    Each selected file is checked against the upstream manifest. Recording
    saves the verified copy under `inputs/<run_id>/<name>` and records the
    producer for [lineage](../../../how-to/lineage.md).

    Args:
        run_id: ID of a finished run in this repository's local store.
        name: File or directory relative to the upstream `outputs/`.
        digest: Optional expected lowercase SHA-256 for a single file.

    Returns:
        Path to the captured input, or the original output in debug mode.

    Raises:
        RuntimeError: If no run is active.
        FileNotFoundError: If the run or its registered output is missing.
        ValueError: If the selection is invalid or the content differs.
    """
    current = _current()
    validate_run_id(run_id)
    logical = os.fspath(name)
    if not is_valid_relpath(logical):
        raise ValueError(f"Invalid output name: {logical}")
    if isinstance(current, _DebugRun):
        store = default_store()
        return _input_from(current, store, store.get(run_id), logical, digest)
    with lock_store(current.store.root, shared=True):
        return _input_from(
            current, current.store, current.store.get(run_id), logical, digest
        )


def _input_from(
    current: _Run | _DebugRun,
    store: LocalStore,
    upstream: Run,
    logical: str,
    digest: str | None,
) -> Path:
    require_finished(upstream.dir)
    meta = verify_run_metadata(upstream.dir, store.runs_dir)
    run_id = meta.id
    outputs = meta.artifacts.outputs
    if logical in outputs:
        expected = {logical}
        if digest is not None and digest != outputs[logical].sha256:
            raise ValueError(f"SHA-256 digest mismatch for {run_id}/outputs/{logical}")
    else:
        expected = {key for key in outputs if key.startswith(f"{logical}/")}
        if not expected:
            raise FileNotFoundError(f"No registered output: {run_id}/outputs/{logical}")
        if digest is not None:
            raise ValueError("A digest can only be supplied for a single file")

    root = upstream.dir / "outputs"
    source = root / logical
    if source.resolve(strict=True) != source:
        raise ValueError(f"Symlink in local artifacts: {source}")
    files = {path.relative_to(root).as_posix(): path for path in artifact_paths(source)}
    if files.keys() != expected:
        raise ValueError(
            f"Output files differ for {run_id}/outputs/{logical}: "
            f"missing={sorted(expected - files.keys())}, "
            f"unlisted={sorted(files.keys() - expected)}"
        )
    if isinstance(current, _DebugRun):
        for key, path in files.items():
            outputs[key].check(path)
        return source
    _collect_inputs(current, files, upstream=meta)
    return current.directory / "inputs" / run_id / logical


def output(path: str | os.PathLike[str]) -> Path:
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
        return _write_path(_study_dir() / "data", path)
    result = _write_path(current.directory / "outputs", path)
    current.outputs.add(result)
    return result


def tmp(path: str | os.PathLike[str]) -> Path:
    """Resolve a scratch path inside `<study>/tmp`, creating parent directories.

    Files under `<study>/tmp` are never copied into run records.

    Args:
        path: Path relative to `<study>/tmp` (or an absolute path inside it).

    Returns:
        Absolute resolved path inside `<study>/tmp`.

    Raises:
        ValueError: If `path` resolves to `<study>/tmp` itself or escapes it.
    """
    return _write_path(_study_dir() / "tmp", path)


# --- Metrics -----------------------------------------------------------------


def _check_int(name: str, value: int) -> None:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int, got {type(value).__name__}")
    if not -(1 << 63) <= value < (1 << 63):
        raise ValueError(f"{name} must fit in a signed 64-bit integer")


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
    metrics: Mapping[str, float],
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
