# Copyright (c) 2026 liblaf
"""Ordinary files, safe YAML, reflinks, and Pydantic-validated run metadata."""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
import shutil
import stat
import tempfile
from collections.abc import Generator, Iterator, Mapping
from collections.abc import Set as AbstractSet
from contextlib import AbstractContextManager, ExitStack, contextmanager
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Annotated, Any, BinaryIO, override

import polars as pl
import yaml
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator
from yaml.constructor import ConstructorError

if TYPE_CHECKING or yaml.__with_libyaml__:
    from yaml import CSafeDumper as SafeDumper
    from yaml import CSafeLoader as SafeLoader
else:
    from yaml import SafeDumper, SafeLoader

ARTIFACT_ROLES = ("inputs", "outputs")
METRIC_SCHEMA = {
    "key": pl.String,
    "value": pl.Float64,
    "step": pl.Int64,
    "timestamp_ms": pl.Int64,
}
_COMMIT_PATTERN = r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$"
_REFLINK_FALLBACK_ERRNOS = frozenset(
    {
        errno.EOPNOTSUPP,
        errno.ENOTTY,
        errno.EXDEV,
        errno.EINVAL,
        errno.ENOSYS,
        errno.EBADF,
    }
)


def is_safe_name(value: str) -> bool:
    """Return whether value is a single safe path segment without traversal."""
    return is_valid_relpath(value) and "/" not in value


def validate_run_id(value: str) -> str:
    """Validate a manifest ID, excluding paths and temporary directory names."""
    if not isinstance(value, str) or not is_safe_name(value) or value.endswith(".tmp"):
        raise ValueError(f"Invalid run ID: {value}")
    return value


type RunId = Annotated[str, AfterValidator(validate_run_id)]


def is_valid_relpath(value: str) -> bool:
    """Return whether value is a canonical relative POSIX path without traversal."""
    path = PurePosixPath(value)
    return bool(
        value
        and value != "."
        and "\\" not in value
        and "\0" not in value
        and not path.is_absolute()
        and ".." not in path.parts
        and path.as_posix() == value
    )


def _check_timestamp(value: str) -> str:
    parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%S%z")
    if parsed.isoformat(timespec="seconds") != value:
        raise ValueError("Invalid timestamp: expected YYYY-mm-ddTHH:MM:SS±HH:MM")
    return value


class ArtifactEntry(BaseModel):
    """One recorded artifact entry inside run.yaml.artifacts."""

    model_config = ConfigDict(extra="forbid", strict=True)

    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size: int = Field(ge=0)

    def check(self, path: Path) -> None:
        """Compare one file to its recorded content."""
        if identity(path) != (self.sha256, self.size):
            raise ValueError(f"Artifact content mismatch: {path}")


class InputEntry(ArtifactEntry):
    """An input can identify a specific producing run."""

    from_run: RunId | None = None

    @field_validator("from_run")
    @classmethod
    def _non_null_from_run(cls, value: str | None) -> str:
        if value is None:
            raise ValueError("from_run must be a run ID or omitted")
        return value


def _check_artifact_names(names: AbstractSet[str]) -> None:
    """A file cannot also be a directory containing another artifact."""
    for name in names:
        if not is_valid_relpath(name):
            raise ValueError(f"Invalid artifact name: {name}")
        if any(parent.as_posix() in names for parent in PurePosixPath(name).parents):
            raise ValueError(f"Artifact file/directory conflict: {name}")


class Artifacts(BaseModel):
    """Input and output artifact manifests for a run."""

    model_config = ConfigDict(extra="forbid", strict=True)

    inputs: dict[str, InputEntry]
    outputs: dict[str, ArtifactEntry]

    @field_validator("inputs", "outputs")
    @classmethod
    def _valid_non_conflicting(
        cls, entries: dict[str, ArtifactEntry]
    ) -> dict[str, ArtifactEntry]:
        _check_artifact_names(entries.keys())
        return entries


class RunTime(BaseModel):
    """Start and end timestamps for a run."""

    model_config = ConfigDict(extra="forbid", strict=True)

    start: str
    end: str | None

    @field_validator("start", "end")
    @classmethod
    def _valid_timestamp(cls, value: str | None) -> str | None:
        return None if value is None else _check_timestamp(value)


class SourceMeta(BaseModel):
    """Entry script path and Git commits captured for a run."""

    model_config = ConfigDict(extra="forbid", strict=True)

    entry: str
    base: str = Field(pattern=_COMMIT_PATTERN)
    head: str = Field(pattern=_COMMIT_PATTERN)

    @field_validator("entry")
    @classmethod
    def _valid_entry(cls, value: str) -> str:
        path = PurePosixPath(value)
        if (
            not is_valid_relpath(value)
            or path.parent.name != "src"
            or path.name == "diff.patch"
        ):
            raise ValueError(f"Invalid source entry path: {value}")
        return value


class RunMeta(BaseModel):
    """Schema for run.yaml."""

    model_config = ConfigDict(extra="forbid", strict=True)

    id: RunId
    version: str = Field(min_length=1)
    project: str = Field(min_length=1)
    name: str
    description: str | None = None
    tags: list[str]
    extras: dict[str, Any]
    time: RunTime
    source: SourceMeta
    params: dict[str, Any]
    artifacts: Artifacts

    @field_validator("description")
    @classmethod
    def _non_null_description(cls, value: str | None) -> str:
        if value is None:
            raise ValueError("description must be a string or omitted")
        return value

    @field_validator("params", "extras")
    @classmethod
    def _json_compatible(cls, value: dict[str, Any]) -> dict[str, Any]:
        try:
            json.dumps(value, allow_nan=False)
        except (TypeError, ValueError) as error:
            raise ValueError(
                f"Expected finite JSON-compatible mapping: {error}"
            ) from error
        return value


_RUN_META_KEYS = tuple(RunMeta.model_fields)


def ordered_metadata(data: Mapping[str, Any]) -> dict[str, Any]:
    """Return run.yaml fields in canonical RunMeta key order."""
    ordered = {key: data[key] for key in _RUN_META_KEYS if key in data}
    ordered.update({key: value for key, value in data.items() if key not in ordered})
    return ordered


def now() -> str:
    """Return local wall time at second precision, including its UTC offset."""
    return datetime.now().astimezone().isoformat(timespec="seconds")


def run_directory(
    runs_dir: Path, run_id: str, start_time: str, *, unfinished: bool = False
) -> Path:
    """Partition a run by its recorded local start date, without conversion."""
    _check_timestamp(start_time)
    validate_run_id(run_id)
    day = runs_dir / start_time[:4] / start_time[5:7] / start_time[8:10]
    if day.resolve() != day:
        raise ValueError(f"Run partition contains a symlink: {day}")
    return day / (f"{run_id}.tmp" if unfinished else run_id)


@contextmanager
def _lock_directory(directory: Path, flags: int) -> Generator[None]:
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, flags)
        except BlockingIOError as error:
            raise BlockingIOError(f"Run is in use: {directory}") from error
        yield
    finally:
        os.close(fd)


def lock_run(directory: Path, *, shared: bool = False) -> AbstractContextManager[None]:
    """Probe or claim a single run without waiting for its writer."""
    mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
    return _lock_directory(directory, mode | fcntl.LOCK_NB)


def lock_store(root: Path, *, shared: bool = False) -> AbstractContextManager[None]:
    """Serialize pruning with input registration and publication across worktrees."""
    return _lock_directory(root, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)


@contextmanager
def _atomic_write(path: Path) -> Generator[BinaryIO]:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(dir=path.parent, prefix=".cherries-")
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            yield stream
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def files_to_copy(source: Path, destination: Path) -> Iterator[tuple[Path, Path]]:
    """Resolve links and omit empty directories while walking a source tree."""
    ancestors: set[tuple[int, int]] = set()

    def visit(src: Path, dst: Path) -> Iterator[tuple[Path, Path]]:
        if dst.is_symlink():
            raise ValueError(f"Cannot copy into a symlink: {dst}")
        info = src.lstat()
        if stat.S_ISLNK(info.st_mode):
            src = src.resolve(strict=True)
            info = src.stat()
        if stat.S_ISREG(info.st_mode):
            yield src, dst
            return
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"Expected a regular file or directory: {src}")
        key = (info.st_dev, info.st_ino)
        if key in ancestors or dst.is_relative_to(src):
            raise ValueError(f"Cannot copy directory into itself: {src}")
        ancestors.add(key)
        for child in src.iterdir():
            yield from visit(child, dst / child.name)
        ancestors.remove(key)

    yield from visit(source.resolve(), destination)


def copy(source: Path, destination: Path) -> Path:
    """Copy a script or report, preferring reflinks where available."""
    files = list(files_to_copy(source, destination))
    if not files:
        raise ValueError(f"Source directory contains no files: {source}")
    for src, dst in files:
        _copy_file(src, dst)
    return destination


def _copy_file(source: Path, destination: Path) -> None:
    with source.open("rb") as original, _atomic_write(destination) as output:
        try:
            fcntl.ioctl(output.fileno(), fcntl.FICLONE, original.fileno())
        except OSError as error:
            if error.errno not in _REFLINK_FALLBACK_ERRNOS:
                raise
            shutil.copyfileobj(original, output)


class _RunLoader(SafeLoader):
    """Reject duplicate keys before one artifact or tag can mask another."""

    @override
    def construct_mapping(
        self, node: yaml.MappingNode, deep: bool = False
    ) -> dict[Any, Any]:
        mapping = super().construct_mapping(node, deep=deep)
        if len(mapping) != len(node.value):
            raise ConstructorError(
                None, None, "Duplicate YAML key in mapping", node.start_mark
            )
        return mapping


def load_yaml(text: str, source: str | Path = "<yaml>") -> dict[str, Any]:
    loader = _RunLoader(text)
    try:
        data = loader.get_single_data()
    except yaml.YAMLError as error:
        raise ValueError(f"Invalid YAML in {source}: {error}") from error
    finally:
        loader.dispose()
    if not isinstance(data, dict):
        raise TypeError(f"Expected a YAML mapping in {source}")
    if "run-id" in data and "id" not in data:
        raise ValueError(
            f"Unsupported legacy run.yaml in {source}. "
            "Use the Cherries version that recorded this run."
        )
    return data


def read_yaml(path: Path) -> dict[str, Any]:
    return load_yaml(path.read_text(encoding="utf-8"), path)


def dump_yaml(data: Mapping[str, Any]) -> str:
    text: str = yaml.dump(
        dict(data), Dumper=SafeDumper, allow_unicode=True, sort_keys=False
    )
    return text


def write_yaml(path: Path, data: Mapping[str, Any]) -> None:
    atomic_bytes(path, dump_yaml(data).encode("utf-8"))


def atomic_bytes(path: Path, data: bytes) -> None:
    with _atomic_write(path) as stream:
        stream.write(data)


def identity(path: Path) -> tuple[str, int]:
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        size = os.fstat(stream.fileno()).st_size
    return digest, size


def empty_artifacts() -> dict[str, dict[str, dict[str, Any]]]:
    return {role: {} for role in ARTIFACT_ROLES}


def artifact_paths(path: Path) -> Iterator[Path]:
    """Walk an artifact file or tree without following links."""
    info = path.lstat()
    if stat.S_ISDIR(info.st_mode):
        for child in path.iterdir():
            yield from artifact_paths(child)
    elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
        yield path
    elif stat.S_ISLNK(info.st_mode):
        raise ValueError(f"Symlink in local artifacts: {path}")
    else:
        raise ValueError(f"Expected an independent artifact file: {path}")


def artifact_files(directory: Path) -> dict[str, Path]:
    """Index independent regular files, surfacing traversal errors and links."""
    try:
        mode = directory.lstat().st_mode
    except FileNotFoundError:
        return {}
    if not stat.S_ISDIR(mode):
        raise ValueError(f"Local artifact roles must be directories: {directory}")
    return {
        path.relative_to(directory).as_posix(): path
        for path in artifact_paths(directory)
    }


def copy_input(
    files: Mapping[str, Path],
    directory: Path,
    entries: dict[str, dict[str, Any]],
    sources: dict[str, Path],
    *,
    upstream: RunMeta | None = None,
) -> None:
    """Capture one selection. A rejected file rolls back only this selection."""
    producer = upstream.id if upstream else None
    prefix = f"{producer}/" if producer else ""
    _check_artifact_names(entries.keys() | {prefix + key for key in files})
    added: dict[str, dict[str, Any]] = {}
    origins: dict[str, Path] = {}
    with ExitStack() as rollback:
        for logical, src in files.items():
            name = prefix + logical
            if name in entries:
                if sources[name] != src or entries[name].get("from_run") != producer:
                    raise ValueError(
                        f"Input artifact conflict for {name!r}: "
                        f"{sources[name]} vs {src} (specify a distinct name=)"
                    )
                continue
            dst = directory / name
            _copy_file(src, dst)
            rollback.callback(prune_empty_parents, dst.parent, directory)
            rollback.callback(dst.unlink, missing_ok=True)
            if upstream is None:
                digest, size = identity(dst)
                added[name] = {"sha256": digest, "size": size}
            else:
                output = upstream.artifacts.outputs[logical]
                output.check(dst)
                added[name] = {**output.model_dump(), "from_run": producer}
            origins[name] = src
        rollback.pop_all()
    entries.update(added)
    sources.update(origins)


def prune_empty_children(directory: Path) -> None:
    """Remove empty subdirectories bottom-up, and directory itself if empty."""
    if not directory.is_dir(follow_symlinks=False):
        return
    for child in list(directory.iterdir()):
        if child.is_dir(follow_symlinks=False):
            prune_empty_children(child)
    try:
        directory.rmdir()
    except OSError as error:
        if error.errno not in {errno.ENOTEMPTY, errno.EEXIST}:
            raise


def prune_empty_parents(directory: Path, boundary: Path) -> None:
    """Remove empty ancestor directories inside boundary, leaving boundary intact."""
    while directory != boundary and directory.is_relative_to(boundary):
        try:
            directory.rmdir()
        except FileNotFoundError:
            pass
        except OSError as error:
            if error.errno in {errno.ENOTEMPTY, errno.EEXIST}:
                break
            raise
        directory = directory.parent


def index_outputs(
    outputs_dir: Path,
    targets: set[Path],
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Hash registered files and list missing outputs by their declared names."""
    files = artifact_files(outputs_dir)
    unregistered = sorted(
        name
        for name, path in files.items()
        if path not in targets and targets.isdisjoint(path.parents)
    )
    if unregistered:
        raise ValueError("Unregistered files in outputs: " + ", ".join(unregistered))
    missing = sorted(
        target.relative_to(outputs_dir).as_posix()
        for target in targets
        if not target.exists()
    )
    entries = {}
    for name, path in sorted(files.items()):
        digest, size = identity(path)
        entries[name] = {"sha256": digest, "size": size}
    prune_empty_children(outputs_dir)
    return entries, missing


def _check_sync_target(data_dir: Path, name: str) -> Path:
    current = data_dir
    for part in PurePosixPath(name).parts:
        current = current / part
        if current.is_symlink():
            raise ValueError(f"Cannot sync output through symlink: {current}")
    return current


def sync_outputs(
    outputs_dir: Path,
    data_dir: Path,
    entries: Mapping[str, Any],
) -> None:
    """Copy recorded outputs back into `<study>/data/` using reflinks where available."""
    resolved_data = data_dir.resolve()
    targets = [
        (name, _check_sync_target(resolved_data, name)) for name in sorted(entries)
    ]
    for name, dest in targets:
        _copy_file(outputs_dir / name, dest)


def validate_metadata(
    data: Mapping[str, Any],
    *,
    expected_run_id: str | None = None,
    unfinished: bool = False,
) -> RunMeta:
    """Validate the schema, identity and lifecycle state of run.yaml."""
    if not isinstance(data, Mapping):
        raise TypeError("run.yaml must be a YAML mapping")
    meta = RunMeta.model_validate(data)
    if expected_run_id is not None and meta.id != expected_run_id:
        raise ValueError(f"Run ID mismatch: expected {expected_run_id}")
    if not unfinished and meta.time.end is None:
        raise ValueError("Completed run has no time.end")
    return meta
