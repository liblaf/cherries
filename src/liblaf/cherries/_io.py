# Copyright (c) 2026 liblaf
# ruff: noqa: EM101, EM102, TRY003
"""Ordinary files, safe YAML, reflinks, and Pydantic-validated run metadata."""

from __future__ import annotations

import errno
import fcntl
import hashlib
import os
import shutil
import stat
import tempfile
from collections.abc import Generator, Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO, override

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator
from yaml.constructor import ConstructorError

ARTIFACT_ROLES = ("inputs", "outputs")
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


def is_valid_run_id(value: str) -> bool:
    """Return whether value is a single safe directory name."""
    return is_valid_relpath(value) and "/" not in value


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


class Artifacts(BaseModel):
    """Input and output artifact manifests for a run."""

    model_config = ConfigDict(extra="forbid", strict=True)

    inputs: dict[str, ArtifactEntry]
    outputs: dict[str, ArtifactEntry]

    @field_validator("inputs", "outputs")
    @classmethod
    def _valid_non_conflicting(
        cls, entries: dict[str, ArtifactEntry]
    ) -> dict[str, ArtifactEntry]:
        for name in entries:
            if not is_valid_relpath(name):
                raise ValueError(f"Invalid artifact name: {name}")
            if any(
                parent.as_posix() in entries for parent in PurePosixPath(name).parents
            ):
                raise ValueError(f"Artifact file/directory conflict: {name}")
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

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    version: str = Field(min_length=1)
    project: str = Field(min_length=1)
    name: str
    description: str | None = None
    tags: list[str]
    extras: dict[str, Any]
    time: RunTime
    source: SourceMeta | None
    params: dict[str, Any]
    artifacts: Artifacts

    @field_validator("id")
    @classmethod
    def _valid_id(cls, value: str) -> str:
        if not is_valid_run_id(value) or value.endswith(".tmp"):
            raise ValueError(f"Invalid run ID: {value}")
        return value

    @field_validator("description")
    @classmethod
    def _non_null_description(cls, value: str | None) -> str:
        if value is None:
            raise ValueError("description must be a string or omitted")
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
    if not is_valid_run_id(run_id):
        raise ValueError(f"Invalid run ID: {run_id}")
    day = runs_dir / start_time[:4] / start_time[5:7] / start_time[8:10]
    if day.resolve() != day:
        raise ValueError(f"Run partition contains a symlink: {day}")
    return day / (f"{run_id}.tmp" if unfinished else run_id)


@contextmanager
def lock_run(directory: Path) -> Generator[None]:
    """Keep cleanup from removing a live run. The lock dies with the process."""
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise BlockingIOError(f"Run is in use: {directory}") from error
        yield
    finally:
        os.close(fd)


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


def _files_to_copy(
    source: Path, destination: Path, *, source_root: Path | None = None
) -> Iterator[tuple[Path, Path]]:
    """Resolve links and omit empty directories while walking a source tree."""
    ancestors: set[tuple[int, int]] = set()

    def visit(src: Path, dst: Path) -> Iterator[tuple[Path, Path]]:
        if dst.is_symlink():
            raise ValueError(f"Cannot copy into a symlink: {dst}")
        info = src.lstat()
        if stat.S_ISLNK(info.st_mode):
            src = src.resolve(strict=True)
            info = src.stat()
        if source_root is not None and not src.is_relative_to(source_root):
            raise ValueError(f"Artifact outside {source_root}: {src}")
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

    yield from visit(source.resolve(strict=True), destination)


def copy(source: Path, destination: Path) -> Path:
    """Copy a script or report, preferring reflinks where available."""
    for src, dst in _files_to_copy(source, destination):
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


class _RunLoader(yaml.SafeLoader):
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
    text: str = yaml.safe_dump(
        dict(data), allow_unicode=True, sort_keys=False, indent=2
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


def artifact_files(directory: Path) -> dict[str, Path]:
    """Index independent regular files, surfacing traversal errors and links."""

    def visit(parent: Path) -> Iterator[Path]:
        for path in parent.iterdir():
            info = path.lstat()
            if stat.S_ISDIR(info.st_mode):
                yield from visit(path)
            elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                yield path
            elif stat.S_ISLNK(info.st_mode):
                raise ValueError(f"Symlink in local artifacts: {path}")
            else:
                raise ValueError(f"Expected an independent artifact file: {path}")

    try:
        mode = directory.lstat().st_mode
    except FileNotFoundError:
        return {}
    if not stat.S_ISDIR(mode):
        raise ValueError(f"Local artifact roles must be directories: {directory}")
    return {path.relative_to(directory).as_posix(): path for path in visit(directory)}


def copy_artifact(
    source: Path,
    source_root: Path,
    directory: Path,
    entries: dict[str, dict[str, Any]],
) -> None:
    """Keep the first snapshot of each file across overlapping registrations."""
    destination = directory / source.relative_to(source_root)
    for src, dst in _files_to_copy(source, destination, source_root=source_root):
        name = dst.relative_to(directory).as_posix()
        if name in entries:
            continue
        _copy_file(src, dst)
        digest, size = identity(dst)
        entries[name] = {"sha256": digest, "size": size}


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
    if not unfinished and meta.source is None:
        raise ValueError("Completed run has no source metadata")
    return meta
