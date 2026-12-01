# Copyright (c) 2026 liblaf
# ruff: noqa: EM101, EM102, TRY003
"""Record an ordinary Python experiment, with paths registered at script load."""

from __future__ import annotations

import ctypes
import inspect
import json
import math
import os
import sys
import time
import traceback
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TextIO, cast, get_type_hints

import polars as pl
from pydantic import BaseModel

from . import _git
from ._io import (
    atomic_bytes,
    collect_artifacts,
    copy,
    dump_yaml,
    empty_artifacts,
    now,
    run_relative_path,
    uuid7,
    validate_metadata,
    write_yaml,
)

type Pathish = str | os.PathLike[str]
METRIC_SCHEMA = {
    "key": pl.String,
    "value": pl.Float64,
    "step": pl.Int64,
    "timestamp_ms": pl.Int64,
}
_entry: Path | None = None
_registered: dict[str, dict[Path, Path]] = {
    "inputs": {},
    "outputs": {},
}
_active: _Run | _DebugRun | None = None


class BaseConfig(BaseModel):
    """Base model for experiment parameters serialized into `run.yaml`.

    Subclass `BaseConfig` in an experiment script and annotate the first
    parameter of `main` with that subclass so [`run`][liblaf.cherries.run]
    instantiates it and records `model_dump(mode="json")` under `params`.
    """


def _check_int(name: str, value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int, got {type(value).__name__}")
    return value


def _script() -> Path:
    global _entry  # noqa: PLW0603
    main_file = getattr(sys.modules.get("__main__"), "__file__", None)
    if not main_file:
        raise RuntimeError("Cherries requires running from a Python script file")
    entry = Path(cast("str", main_file)).resolve()
    if _entry != entry:
        for paths in _registered.values():
            paths.clear()
        _entry = entry
    return entry


def _resolve_under(subdir: str, path: Pathish) -> tuple[Path, Path]:
    base = (_script().parent.parent / subdir).resolve()
    result = (base / path).resolve()
    name = result.relative_to(base)
    if name == Path():
        raise ValueError(f"Path must be inside {base}: {path}")
    return name, result


def _path(role: str, path: Pathish) -> Path:
    name, result = _resolve_under("data", path)
    if not isinstance(_active, _DebugRun):
        _registered[role][name] = result
    if role != "inputs":
        result.parent.mkdir(parents=True, exist_ok=True)
    return result


def input(path: Pathish) -> Path:  # noqa: A001
    """Resolve an input path inside `<study>/data` and register it for collection.

    Args:
        path: Path relative to `<study>/data` (or an absolute path inside it).

    Returns:
        Absolute resolved path inside `<study>/data`.

    Raises:
        ValueError: If `path` resolves to `<study>/data` itself or escapes it.
    """
    return _path("inputs", path)


def output(path: Pathish) -> Path:
    """Resolve an output path inside `<study>/data`, creating parent directories.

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
    _, result = _resolve_under("tmp", path)
    result.parent.mkdir(parents=True, exist_ok=True)
    return result


class _Capture:
    """Capture Python, native and subprocess stdout/stderr in one ordinary file."""

    def __init__(self, path: Path) -> None:
        self.streams = sys.stdout, sys.stderr
        self._flush()
        self.saved = os.dup(1), os.dup(2)
        self.log = path.open("ab", buffering=0)
        os.dup2(self.log.fileno(), 1)
        os.dup2(self.log.fileno(), 2)
        self.redirected = tuple(
            os.fdopen(os.dup(fd), "w", encoding="utf-8", buffering=1) for fd in (1, 2)
        )
        sys.stdout, sys.stderr = self.redirected

    @staticmethod
    def _flush() -> None:
        sys.stdout.flush()
        sys.stderr.flush()
        ctypes.CDLL(None).fflush(None)

    def close(self) -> None:
        self._flush()
        for stream in self.redirected:
            stream.close()
        sys.stdout, sys.stderr = self.streams
        for fd, saved in zip((1, 2), self.saved, strict=True):
            os.dup2(saved, fd)
            os.close(saved)
        self.log.close()


@dataclass
class _DebugRun:
    step: int = 0


@dataclass
class _Run:
    directory: Path
    repo: Path
    entry: Path
    metadata: dict[str, Any]
    capture: _Capture
    step: int = 0
    metrics: TextIO | None = field(default=None)


def _current() -> _Run | _DebugRun:
    if _active is None:
        raise RuntimeError("No active Cherries run")
    return _active


def start(
    *,
    project_id: str | None = None,
    name: str | None = None,
    description: str | None = None,
    tags: Sequence[str] = (),
    params: Mapping[str, Any] | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> None:
    """Start an experiment run at step `0`.

    When `DEBUG=1` is set in the environment at start time, skips Git checks,
    log redirection, and all disk recording while keeping workspace path helpers
    and step tracking active.

    Args:
        project_id: Project identifier stored in `run.yaml`. Defaults to the
            enclosing Git repository directory name.
        name: Human-readable run name. Defaults to the entry script stem.
        description: Optional run description.
        tags: Sequence of string tags attached to the run.
        params: Optional parameter mapping serialized into `run.yaml`.
        metadata: Optional freeform metadata mapping serialized into `run.yaml`.

    Raises:
        RuntimeError: If a run is already active, not running from a script
            file, or Git preflight fails.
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
    run_id = uuid7()
    data: dict[str, Any] = {
        "project-id": project_id or repo.name,
        "run-id": run_id,
        "run-name": name or entry.stem,
        **({"description": description} if description is not None else {}),
        "start-time": start_time,
        "end-time": None,
        "tags": list(tags),
        "params": dict(params or {}),
        "base-commit": None,
        "head-commit": None,
        "metadata": dict(metadata or {}),
        "artifacts": empty_artifacts(),
    }
    validate_metadata(data, expected_run_id=run_id, unfinished=True)
    encoded = dump_yaml(data)
    directory = (
        repo / "cherries" / "runs" / run_relative_path(run_id, start_time)
    ).with_name(f"{run_id}.tmp")
    directory.mkdir(parents=True)
    atomic_bytes(directory / "run.yaml", encoded)
    _active = _Run(directory, repo, entry, data, _Capture(directory / "run.log"))
    print(f"Cherries started {run_id}", file=sys.stderr)


def _collect_role(
    current: _Run, role: str, paths: Mapping[Path, Path], *, publish: bool
) -> None:
    collected: dict[str, dict[str, Any]] = {}
    try:
        for name, source in paths.items():
            if publish or source.exists():
                saved = copy(source, current.directory / role / name)
                for entry in collect_artifacts(saved, name):
                    collected[entry["name"]] = entry
    finally:
        if collected:
            current.metadata["artifacts"][role] = [
                collected[name] for name in sorted(collected)
            ]
            write_yaml(current.directory / "run.yaml", current.metadata)


def _finish(current: _Run, *, publish: bool) -> Path:
    global _active  # noqa: PLW0603
    try:
        current.metadata["end-time"] = now()
        write_yaml(current.directory / "run.yaml", current.metadata)
        for role, paths in _registered.items():
            _collect_role(current, role, paths, publish=publish)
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
        current.metadata["base-commit"] = source.base_commit
        current.metadata["head-commit"] = source.head_commit
        source_dir = current.directory / "src"
        copy(current.entry, source_dir / current.entry.name)
        if source.patch:
            atomic_bytes(source_dir / "diff.patch", source.patch)
        write_yaml(current.directory / "run.yaml", current.metadata)
        print(f"Cherries saved {current.metadata['run-id']}", file=sys.stderr)
    finally:
        if current.metrics is not None:
            current.metrics.close()
            current.metrics = None
        current.capture.close()
        for paths in _registered.values():
            paths.clear()
        _active = None
    if publish:
        destination = current.directory.with_name(
            current.directory.name.removesuffix(".tmp")
        )
        current.directory.rename(destination)
        return destination
    return current.directory


def end() -> None:
    """Finish the active run, saving artifacts, metrics, and Git state.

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


def _resolve_config_type(main: Callable[..., None]) -> type[BaseModel] | None:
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
    if not parameters or parameters[0].kind not in {
        inspect.Parameter.POSITIONAL_ONLY,
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
    }:
        if required:
            raise TypeError(
                f"Config parameter {required[0].name!r} of {name} must be positional"
            )
        return None
    first = parameters[0]
    config_type = get_type_hints(main).get(first.name)
    if not (isinstance(config_type, type) and issubclass(config_type, BaseModel)):
        raise TypeError(
            f"Parameter {first.name!r} of {name} must be annotated with a BaseConfig subclass, got {config_type!r}"
        )
    return config_type


def run(
    main: Callable[..., None],
    *,
    project_id: str | None = None,
    name: str | None = None,
    description: str | None = None,
    tags: Sequence[str] = (),
    metadata: Mapping[str, Any] | None = None,
) -> Path | None:
    """Execute an experiment entrypoint and record its outputs.

    If `main` declares a positional parameter, its type annotation must be a
    [`BaseConfig`][liblaf.cherries.BaseConfig] (or Pydantic `BaseModel`)
    subclass; `run` instantiates it with no arguments, saves its JSON dump
    under `run.yaml`'s `params`, and passes the instance to `main`.

    If `main` raises, the traceback, partial existing artifacts, metrics, and
    Git state are preserved in the unfinished `.tmp` directory before
    re-raising the original exception.

    Args:
        main: Experiment callable taking either zero arguments or one
            `BaseConfig`-annotated positional parameter.
        project_id: Project identifier stored in `run.yaml`.
        name: Human-readable run name. Defaults to the entry script stem.
        description: Optional run description.
        tags: Sequence of string tags attached to the run.
        metadata: Optional freeform metadata mapping stored in `run.yaml`.

    Returns:
        Path to the finalized run directory, or `None` when `DEBUG=1`.

    Raises:
        RuntimeError: If a run is already active or Git preflight/capture fails.
        TypeError: If `main`'s parameter annotation is missing or not a
            `BaseConfig` subclass.
    """
    start(
        project_id=project_id,
        name=name,
        description=description,
        tags=tags,
        metadata=metadata,
    )
    try:
        config_type = _resolve_config_type(main)
        if config_type is not None:
            config = config_type()
            if isinstance(_active, _Run):
                _active.metadata["params"] = config.model_dump(mode="json")
                write_yaml(_active.directory / "run.yaml", _active.metadata)
            main(config)
        else:
            main()
    except BaseException as error:
        if isinstance(_active, _DebugRun):
            end()
            raise
        traceback.print_exc()
        try:
            current = _current()
            assert isinstance(current, _Run)
            _finish(current, publish=False)
        except Exception as recording_error:  # noqa: BLE001 - preserve the experiment failure
            error.add_note(f"Cherries recording failed: {recording_error}")
        raise
    current = _current()
    if isinstance(current, _DebugRun):
        end()
        return None
    return _finish(current, publish=True)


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
        if isinstance(raw, bool):
            raise TypeError("Metric value must be numeric, not bool")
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
        current.metrics = (current.directory / "metrics.jsonl").open(
            "a", encoding="utf-8"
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
    """
    _check_int("step", step)
    _current().step = step
