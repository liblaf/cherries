# Copyright (c) 2026 liblaf
# ruff: noqa: EM101, EM102, TRY003
"""Ordinary files, safe YAML, reflinks, and Pydantic-validated run metadata."""

from __future__ import annotations

import errno
import fcntl
import hashlib
import os
import shutil
import tempfile
import time
import uuid
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO, Self

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

ARTIFACT_ROLES = ("inputs", "outputs")
_COMMIT_PATTERN = r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$"
_FICLONE = 0x40049409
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
_last_ms = 0
_last_rand = 0


def is_valid_relpath(value: str) -> bool:
    """Return whether value is a canonical relative POSIX path without traversal."""
    path = PurePosixPath(value)
    return bool(
        value
        and value != "."
        and "\\" not in value
        and not path.is_absolute()
        and ".." not in path.parts
        and path.as_posix() == value
    )


def _check_timestamp(value: str) -> str:
    parsed = datetime.strptime(value, "%Y-%m-%d %H:%M:%S%z")
    if parsed.isoformat(sep=" ", timespec="seconds") != value:
        raise ValueError("Invalid timestamp: expected YYYY-mm-dd HH:MM:SS±HH:MM")
    return value


class ArtifactEntry(BaseModel):
    """One recorded artifact entry inside run.yaml.artifacts."""

    model_config = ConfigDict(extra="forbid", strict=True)

    name: str
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size: int = Field(ge=0)

    @field_validator("name")
    @classmethod
    def _valid_name(cls, value: str) -> str:
        if not is_valid_relpath(value):
            raise ValueError(f"Invalid artifact name: {value}")
        return value


class Artifacts(BaseModel):
    """Input and output artifact manifests for a run."""

    model_config = ConfigDict(extra="forbid", strict=True)

    inputs: list[ArtifactEntry]
    outputs: list[ArtifactEntry]

    @field_validator("inputs", "outputs")
    @classmethod
    def _unique_non_conflicting(
        cls, entries: list[ArtifactEntry]
    ) -> list[ArtifactEntry]:
        names = [entry.name for entry in entries]
        name_set = set(names)
        if len(names) != len(name_set):
            raise ValueError("Duplicate artifact name")
        for name in names:
            if any(
                parent.as_posix() in name_set for parent in PurePosixPath(name).parents
            ):
                raise ValueError(f"Artifact file/directory conflict: {name}")
        return entries


class RunMeta(BaseModel):
    """Schema for run.yaml."""

    model_config = ConfigDict(extra="forbid")

    project_id: str = Field(alias="project-id", min_length=1)
    run_id: str = Field(alias="run-id", min_length=1)
    run_name: str = Field(alias="run-name")
    description: str | None = None
    start_time: str = Field(alias="start-time")
    end_time: str | None = Field(alias="end-time")
    tags: list[str]
    params: dict[str, Any]
    base_commit: str | None = Field(alias="base-commit", pattern=_COMMIT_PATTERN)
    head_commit: str | None = Field(alias="head-commit", pattern=_COMMIT_PATTERN)
    metadata: dict[str, Any]
    artifacts: Artifacts

    @field_validator("description")
    @classmethod
    def _non_null_description(cls, value: str | None) -> str:
        if value is None:
            raise ValueError("description must be a string or omitted")
        return value

    @field_validator("start_time", "end_time")
    @classmethod
    def _valid_timestamp(cls, value: str | None) -> str | None:
        return None if value is None else _check_timestamp(value)

    @model_validator(mode="after")
    def _valid_commit_pair(self) -> Self:
        if (self.base_commit is None) != (self.head_commit is None):
            raise ValueError(
                "Git base-commit and head-commit must both be set or both be null"
            )
        return self


_RUN_META_KEYS = tuple(
    field.alias or name for name, field in RunMeta.model_fields.items()
)


def ordered_metadata(data: Mapping[str, Any]) -> dict[str, Any]:
    """Return run.yaml fields in canonical RunMeta key order."""
    ordered = {key: data[key] for key in _RUN_META_KEYS if key in data}
    ordered.update({key: value for key, value in data.items() if key not in ordered})
    return ordered


def now() -> str:
    """Return local wall time at second precision, including its UTC offset."""
    return datetime.now().astimezone().isoformat(sep=" ", timespec="seconds")


def run_relative_path(run_id: str, start_time: str) -> Path:
    """Partition a run by its recorded local start date, without conversion."""
    _check_timestamp(start_time)
    if not run_id or Path(run_id).name != run_id or run_id in {".", ".."}:
        raise ValueError(f"Invalid run ID: {run_id}")
    return Path(start_time[:4], start_time[5:7], start_time[8:10], run_id)


def uuid7() -> str:
    """Create a time-ordered UUIDv7, including calls in the same millisecond."""
    global _last_ms, _last_rand  # noqa: PLW0603
    ms = time.time_ns() // 1_000_000
    if ms > _last_ms:
        _last_ms = ms
        _last_rand = uuid.uuid4().int & ((1 << 74) - 1)
    else:
        _last_rand += 1
        if _last_rand >= (1 << 74):
            _last_ms += 1
            _last_rand = 0
    rand_a = _last_rand >> 62
    rand_b = _last_rand & ((1 << 62) - 1)
    value = (_last_ms << 80) | (7 << 76) | (rand_a << 64) | (2 << 62) | rand_b
    return str(uuid.UUID(int=value))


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


def copy(source: Path, destination: Path) -> Path:
    """Copy files independently, omitting empty directories and preferring reflinks."""
    if source.is_dir():
        for child in source.iterdir():
            copy(child, destination / child.name)
        return destination
    with source.open("rb") as original, _atomic_write(destination) as output:
        try:
            fcntl.ioctl(output.fileno(), _FICLONE, original.fileno())
        except OSError as error:
            if error.errno not in _REFLINK_FALLBACK_ERRNOS:
                raise
            shutil.copyfileobj(original, output)
    return destination


def load_yaml(text: str, source: str | Path = "<yaml>") -> dict[str, Any]:
    data = yaml.safe_load(text)
    if not isinstance(data, dict):
        raise TypeError(f"Expected a YAML mapping in {source}")
    return data


def read_yaml(path: Path) -> dict[str, Any]:
    return load_yaml(path.read_text(encoding="utf-8"), path)


def dump_yaml(data: Mapping[str, Any]) -> bytes:
    return yaml.safe_dump(
        dict(data), allow_unicode=True, sort_keys=False, indent=2
    ).encode("utf-8")


def write_yaml(path: Path, data: Mapping[str, Any]) -> None:
    atomic_bytes(path, dump_yaml(data))


def atomic_bytes(path: Path, data: bytes) -> None:
    with _atomic_write(path) as stream:
        stream.write(data)


def identity(path: Path) -> tuple[str, int]:
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        size = os.fstat(stream.fileno()).st_size
    return digest, size


def empty_artifacts() -> dict[str, list[dict[str, Any]]]:
    return {role: [] for role in ARTIFACT_ROLES}


def collect_artifacts(source: Path, name: str | Path) -> list[dict[str, Any]]:
    """Describe saved files under a declaration, flattening directories."""
    if not source.exists():
        return []
    files = (
        [
            (Path(name) / f.relative_to(source), f)
            for f in sorted(source.rglob("*"))
            if f.is_file()
        ]
        if source.is_dir()
        else [(Path(name), source)]
    )
    return [
        {"name": rel.as_posix(), "sha256": digest, "size": size}
        for rel, file in files
        for digest, size in (identity(file),)
    ]


def validate_metadata(
    data: Mapping[str, Any],
    *,
    expected_run_id: str | None = None,
    unfinished: bool = False,
) -> dict[Path, ArtifactEntry]:
    """Validate run.yaml with Pydantic and return {role/name: ArtifactEntry}."""
    if not isinstance(data, Mapping):
        raise TypeError("run.yaml must be a YAML mapping")
    meta = RunMeta.model_validate(data)
    if expected_run_id is not None and meta.run_id != expected_run_id:
        raise ValueError(f"Run ID mismatch: expected {expected_run_id}")
    if not unfinished and meta.end_time is None:
        raise ValueError("Completed run has no end-time")
    if not unfinished and meta.head_commit is None:
        raise ValueError("Completed run has no Git commit")
    return {
        Path(role) / entry.name: entry
        for role in ARTIFACT_ROLES
        for entry in getattr(meta.artifacts, role)
    }
