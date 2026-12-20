# Copyright (c) 2026 liblaf
# ruff: noqa: EM101, EM102, TRY003
"""Local run records, integrity verification, and artifact-lineage pruning."""

from __future__ import annotations

import errno
import os
import shutil
import stat
import sys
from collections import defaultdict, deque
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import polars as pl

from . import _git
from ._io import (
    ARTIFACT_ROLES,
    METRIC_SCHEMA,
    ArtifactEntry,
    Artifacts,
    Pathish,
    RunMeta,
    artifact_files,
    copy,
    identity,
    is_valid_relpath,
    is_valid_run_id,
    lock_run,
    ordered_metadata,
    read_yaml,
    run_directory,
    validate_metadata,
    write_yaml,
)

_DATE_PATTERN = "????/??/??"
_RUN_PATTERN = _DATE_PATTERN + "/*"


def _has_record(directory: Path) -> bool:
    try:
        (directory / "run.yaml").lstat()
    except FileNotFoundError, NotADirectoryError:
        return False
    return True


def _json_equal(left: Any, right: Any) -> bool:
    if isinstance(left, bool) or isinstance(right, bool):
        return left is right
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            _json_equal(a, b) for a, b in zip(left, right, strict=True)
        )
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(
            _json_equal(left[k], right[k]) for k in left
        )
    return bool(left == right)


def matches_filters(
    metadata: Mapping[str, Any],
    *,
    tags: Sequence[str] = (),
    params: Sequence[tuple[str, Any]] = (),
    search: str | None = None,
) -> bool:
    """Return whether a run.yaml mapping satisfies all CLI list filters."""
    return (
        all(tag in metadata["tags"] for tag in tags)
        and all(
            key in metadata["params"] and _json_equal(metadata["params"][key], value)
            for key, value in params
        )
        and (
            search is None
            or any(search in metadata.get(key, "") for key in ("name", "description"))
        )
    )


def _producers(records: Mapping[str, Mapping[str, Any]]) -> dict[str, set[str]]:
    producers: dict[str, set[str]] = defaultdict(set)
    for run_id, metadata in records.items():
        for entry in metadata["artifacts"]["outputs"].values():
            if entry["size"] > 0:
                producers[entry["sha256"]].add(run_id)
    return producers


def resolve_lineage(
    records: Mapping[str, Mapping[str, Any]],
    seed_ids: Iterable[str],
) -> set[str]:
    """Compute the transitive ancestor closure of runs by non-empty artifact SHA-256."""
    producers = _producers(records)
    keep: set[str] = set()
    queue: deque[str] = deque()
    for seed in seed_ids:
        if seed not in records:
            raise FileNotFoundError(seed)
        if seed not in keep:
            keep.add(seed)
            queue.append(seed)
    while queue:
        current = queue.popleft()
        digests = (
            e["sha256"]
            for e in records[current]["artifacts"]["inputs"].values()
            if e["size"] > 0
        )
        for digest in digests:
            # Once expanded, a shared input cannot reveal any new producers.
            for producer in producers.pop(digest, set()):
                if producer not in keep:
                    keep.add(producer)
                    queue.append(producer)
    return keep


def select_ids(
    records: Mapping[str, Mapping[str, Any]],
    explicit_ids: Sequence[str],
    tags: Sequence[str],
    *,
    lineage: bool = False,
    require_seeds: bool = True,
) -> tuple[set[str], set[str]]:
    """Resolve (selected_ids, seed_ids) from explicit IDs, --tag, and --lineage."""
    if not explicit_ids and not tags:
        raise ValueError("Specify at least one run ID or --tag")
    seeds: set[str] = set()
    for run_id in explicit_ids:
        if run_id not in records:
            raise FileNotFoundError(run_id)
        seeds.add(run_id)
    if tags:
        seeds.update(
            run_id
            for run_id, data in records.items()
            if all(tag in data["tags"] for tag in tags)
        )
    if require_seeds and not seeds:
        raise ValueError("No runs matched the given selection")
    selected = resolve_lineage(records, seeds) if lineage else set(seeds)
    return selected, seeds


def plan_prune(
    records: Mapping[str, Mapping[str, Any]],
    explicit_ids: Sequence[str],
    tags: Sequence[str],
    *,
    require_seeds: bool = True,
) -> tuple[list[str], list[str]]:
    """Return (keep_ids, drop_ids) sorted newest-first from lineage seeds."""
    keep_set, _ = select_ids(
        records,
        explicit_ids,
        tags,
        lineage=True,
        require_seeds=require_seeds,
    )
    keep = sorted(keep_set, reverse=True)
    drop = sorted((rid for rid in records if rid not in keep_set), reverse=True)
    return keep, drop


def prune_empty(directory: Path, boundary: Path) -> None:
    """Remove only empty ancestors inside a store, leaving its root intact."""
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


class LocalStore:
    """Records in a repository's shared cherries/runs directory."""

    def __init__(self, repo: Path, project: str | None = None) -> None:
        self.repo = _git.root(repo)
        self.root = _git.main_root(self.repo) / "cherries"
        self._project = project

    @property
    def project(self) -> str:
        return self._project if self._project is not None else _git.project(self.repo)

    @property
    def runs_dir(self) -> Path:
        return self.root / "runs"

    def _checked_directory(self, directory: Path) -> Path:
        if not directory.is_relative_to(self.runs_dir) or not directory.relative_to(
            self.runs_dir
        ).full_match(_RUN_PATTERN):
            raise ValueError(f"Run directory is outside {self.runs_dir}: {directory}")
        if directory.resolve() != directory:
            raise ValueError(f"Run directory contains a symlink: {directory}")
        return directory

    def _days(self) -> list[Path]:
        # Path.glob suppresses scan errors. A missing day can break the dependency
        # chain and turn a required run into a deletion candidate.
        root = self.runs_dir
        if root.resolve() != root:
            raise ValueError(f"Run store contains a symlink: {root}")
        try:
            root.stat()
        except FileNotFoundError:
            return []
        parents = [root]
        for pattern in _DATE_PATTERN.split("/"):
            children: list[Path] = []
            for parent in parents:
                for path in parent.iterdir():
                    if not path.match(pattern):
                        continue
                    mode = path.lstat().st_mode
                    if stat.S_ISLNK(mode):
                        raise ValueError(f"Run partition contains a symlink: {path}")
                    if stat.S_ISDIR(mode):
                        children.append(path)
            parents = children
        return parents

    def _resolve_store_path(self, candidate: Path) -> Path:
        normalized = Path(os.path.normpath(candidate.absolute()))
        if normalized.is_relative_to(self.runs_dir):
            return self._checked_directory(normalized)
        resolved = candidate.resolve()
        if resolved.is_relative_to(self.runs_dir):
            if normalized.is_symlink():
                raise ValueError(f"Run directory contains a symlink: {candidate}")
            current = self.runs_dir
            for part in resolved.relative_to(self.runs_dir).parts:
                current = current / part
                if current.is_symlink():
                    raise ValueError(f"Run directory contains a symlink: {candidate}")
            return self._checked_directory(resolved)
        raise ValueError(f"Run directory is outside {self.runs_dir}: {candidate}")

    def _records(
        self, *, unfinished: bool = False
    ) -> Iterator[tuple[Run, dict[str, Any]]]:
        directories = (
            path
            for day in self._days()
            for path in day.iterdir()
            if path.name.endswith(".tmp") == unfinished and _has_record(path)
        )
        for directory in sorted(directories, key=lambda path: path.name, reverse=True):
            record = Run(self._checked_directory(directory), self)
            try:
                data = record.metadata
            except FileNotFoundError:
                if unfinished:
                    continue
                raise
            except ValueError:
                if unfinished and not directory.exists():
                    continue
                raise
            if self._project is None or data["project"] == self._project:
                yield record, data

    def runs(self, *, unfinished: bool = False) -> list[Run]:
        return [record for record, _ in self._records(unfinished=unfinished)]

    def find(self, name: str) -> Path | None:
        if not is_valid_run_id(name):
            raise FileNotFoundError(name)
        matches = [day / name for day in self._days() if _has_record(day / name)]
        if len(matches) > 1:
            raise ValueError(f"Ambiguous run ID: {name}")
        return self._checked_directory(matches[0]) if matches else None

    def get(self, run: str | Path) -> Run:
        if isinstance(run, str) and is_valid_run_id(run):
            directory = self.find(run)
            if directory is None:
                raise FileNotFoundError(run)
        else:
            candidate = Path(run)
            if not _has_record(candidate):
                raise FileNotFoundError(run)
            directory = self._resolve_store_path(candidate)
        record = Run(directory, self)
        if self._project is not None and record.metadata["project"] != self._project:
            raise ValueError(f"Run {record.id} is outside project {self._project!r}")
        return record

    def show(self, run: str | Path) -> dict[str, Any]:
        record = self.get(run)
        data = record.metadata
        record.verify_metadata(data, check_path=False)
        return data

    def remove(self, run: str | Path) -> None:
        self.get(run).remove()

    def list_metadata(
        self,
        *,
        tags: Sequence[str] = (),
        params: Sequence[tuple[str, Any]] = (),
        search: str | None = None,
        limit: int = 20,
        unfinished: bool = False,
    ) -> list[dict[str, Any]]:
        if limit < 0:
            raise ValueError("limit must be non-negative")
        if limit == 0:
            return []
        matches: list[dict[str, Any]] = []
        for record, data in self._records(unfinished=unfinished):
            record.verify_metadata(data, check_path=False)
            if matches_filters(data, tags=tags, params=params, search=search):
                matches.append(data)
                if len(matches) >= limit:
                    break
        return matches

    def _completed(self) -> tuple[dict[str, Run], dict[str, dict[str, Any]]]:
        completed: dict[str, Run] = {}
        metadata: dict[str, dict[str, Any]] = {}
        for record, data in self._records():
            record.verify_metadata(data)
            run_id = record.id
            if run_id in completed:
                raise ValueError(f"Ambiguous run ID: {run_id}")
            completed[run_id] = record
            metadata[run_id] = data
        return completed, metadata

    def _completed_records(self, runs: Sequence[str | Path]) -> list[Run]:
        by_dir: dict[Path, Run] = {}
        for item in runs:
            record = self.get(item)
            if record.directory.suffix == ".tmp":
                raise ValueError(f"Unfinished run is not allowed: {record.directory}")
            by_dir.setdefault(record.directory, record)
        return list(by_dir.values())

    def _completed_ids(
        self,
        runs: Sequence[str | Path],
        completed: Mapping[str, Run] | None = None,
    ) -> list[str]:
        if completed is None:
            return [record.id for record in self._completed_records(runs)]
        ids: list[str] = []
        seen: set[str] = set()
        for item in runs:
            if isinstance(item, str) and item in completed:
                run_id = item
            else:
                record = self.get(item)
                if record.directory.suffix == ".tmp":
                    raise ValueError(
                        f"Unfinished run is not allowed: {record.directory}"
                    )
                run_id = record.id
            if run_id not in seen:
                seen.add(run_id)
                ids.append(run_id)
        return ids

    def select_runs(
        self,
        runs: Sequence[str | Path] = (),
        *,
        tags: Sequence[str] = (),
        lineage: bool = False,
        all_runs: bool = False,
    ) -> list[Run]:
        """Select completed local runs for archiving, sorted oldest-first."""
        if all_runs and (runs or tags or lineage):
            raise ValueError("Cannot combine --all with run IDs, --tag, or --lineage")
        if not runs and not tags and not all_runs:
            raise ValueError("Specify at least one run, --tag, or --all")
        if not tags and not lineage and not all_runs:
            return self._completed_records(runs)
        completed, metadata = self._completed()
        if all_runs:
            return [completed[run_id] for run_id in sorted(completed)]
        selected, _ = select_ids(
            metadata, self._completed_ids(runs, completed), tags, lineage=lineage
        )
        return [completed[run_id] for run_id in sorted(selected)]

    def lineage(
        self,
        runs: Sequence[str | Path] = (),
        *,
        tags: Sequence[str] = (),
    ) -> list[dict[str, Any]]:
        completed, metadata = self._completed()
        keep, _ = plan_prune(
            metadata,
            self._completed_ids(runs, completed),
            tags,
            require_seeds=False,
        )
        return [metadata[run_id] for run_id in keep]

    def prune(
        self,
        runs: Sequence[str | Path] = (),
        *,
        tags: Sequence[str] = (),
        dry_run: bool = False,
    ) -> dict[str, list[str]]:
        completed, metadata = self._completed()
        keep, drop = plan_prune(metadata, self._completed_ids(runs, completed), tags)
        drop_records = [completed[run_id] for run_id in drop]
        removed = [record.directory.name for record in drop_records]
        if not dry_run:
            for record in drop_records:
                record.remove()
        return {"keep": keep, "remove": removed}

    def gc(self, *, dry_run: bool = False) -> list[str]:
        """Remove inactive (unlocked) `.tmp` runs in scope, leaving completed runs intact."""
        candidates = sorted(
            (
                path
                for day in self._days()
                for path in day.iterdir()
                if path.name.endswith(".tmp")
            ),
            key=lambda path: path.name,
            reverse=True,
        )
        removed: list[str] = []
        for path in candidates:
            try:
                mode = path.lstat().st_mode
            except FileNotFoundError:
                continue
            if not stat.S_ISDIR(mode):
                continue
            checked = self._checked_directory(path)
            try:
                with lock_run(checked):
                    if self._project is not None:
                        try:
                            data = Run(checked, self).metadata
                        except OSError, TypeError, ValueError:
                            continue
                        if data.get("project") != self._project:
                            continue
                    removed.append(checked.name)
                    if not dry_run:
                        shutil.rmtree(checked)
            except BlockingIOError, FileNotFoundError, NotADirectoryError:
                continue
            if not dry_run:
                prune_empty(checked.parent, self.root)
        return removed


@dataclass
class Run:
    """One local run record with its directory, manifest, and integrity helpers."""

    directory: Path
    store: LocalStore

    @property
    def dir(self) -> Path:
        """Absolute path to this run's directory."""
        return self.directory

    @property
    def metadata(self) -> dict[str, Any]:
        """Return the parsed `run.yaml` manifest mapping."""
        path = self.directory / "run.yaml"
        if not path.is_file(follow_symlinks=False):
            raise ValueError(f"Expected a regular file: {path}")
        return read_yaml(path)

    @property
    def id(self) -> str:
        """Return the run ID (without any `.tmp` suffix)."""
        return self.directory.name.removesuffix(".tmp")

    def _require_completed(self) -> None:
        if self.directory.suffix == ".tmp":
            raise ValueError(f"Cannot modify unfinished run: {self.directory}")

    def edit(
        self,
        *,
        name: str | None = None,
        description: str | None = None,
        clear_description: bool = False,
        add_tags: Sequence[str] = (),
        remove_tags: Sequence[str] = (),
        extras: Mapping[str, Any] | None = None,
        unset_extras: Sequence[str] = (),
    ) -> Path:
        """Update mutable annotations (`name`, `description`, `tags`, `extras`) on a completed run."""
        self._require_completed()
        if description is not None and clear_description:
            raise ValueError("Cannot pass both description and clear_description")
        for field_name, values in (
            ("add_tags", add_tags),
            ("remove_tags", remove_tags),
            ("unset_extras", unset_extras),
        ):
            if isinstance(values, str):
                raise TypeError(f"{field_name} must be a sequence of strings, not str")
        with lock_run(self.directory):
            data = self.metadata
            if name is not None:
                data["name"] = name
            if description is not None:
                data["description"] = description
            if clear_description:
                data.pop("description", None)
            data["tags"] = list(
                dict.fromkeys(
                    [*(t for t in data["tags"] if t not in remove_tags), *add_tags]
                )
            )
            data["extras"].update(extras or {})
            for key in unset_extras:
                data["extras"].pop(key, None)
            data = ordered_metadata(data)
            self.verify_metadata(data)
            write_yaml(self.directory / "run.yaml", data)
        return self.directory

    def add(self, source: Pathish, target: str) -> Path:
        """Copy a report or asset file/directory into `assets/`, `reports/`, `README.md`, or `README.html`."""
        self._require_completed()
        logical = Path(target)
        is_mutable = (
            len(logical.parts) >= 2 and logical.parts[0] in {"assets", "reports"}
        ) or target in {"README.md", "README.html"}
        if not is_valid_relpath(target) or not is_mutable:
            raise ValueError(
                f"Execution files are fixed or target is invalid: {target}"
            )
        source_path = Path(source).resolve()
        if not source_path.exists():
            raise FileNotFoundError(source_path)
        if target in {"README.md", "README.html"} and source_path.is_dir():
            raise ValueError(f"Report target must be a file, not a directory: {target}")
        destination = self.directory / logical
        with lock_run(self.directory):
            if destination.parent.resolve() != destination.parent:
                raise ValueError(f"Report destination contains a symlink: {target}")
            if source_path.is_dir() and (
                destination.is_file() or destination.is_symlink()
            ):
                raise ValueError(
                    f"Cannot replace existing file with directory: {target}"
                )
            if not source_path.is_dir() and destination.is_dir():
                raise ValueError(
                    f"Cannot replace existing directory with file: {target}"
                )
            return copy(source_path, destination)

    def remove(self) -> None:
        """Delete this local run directory and prune empty date partitions."""
        with lock_run(self.directory):
            self.verify_metadata()
            shutil.rmtree(self.directory)
        prune_empty(self.directory.parent, self.store.root)

    def verify_metadata(
        self, data: Mapping[str, Any] | None = None, *, check_path: bool = True
    ) -> RunMeta:
        """Check metadata schema and daily partition without reading payloads."""
        loaded = self.metadata if data is None else data
        unfinished = self.directory.suffix == ".tmp"
        meta = validate_metadata(
            loaded,
            expected_run_id=self.id,
            unfinished=unfinished,
        )
        if check_path:
            expected = run_directory(
                self.store.runs_dir, meta.id, meta.time.start, unfinished=unfinished
            )
            if self.directory != expected:
                raise ValueError(
                    f"Run directory does not match time.start: {self.directory}"
                )
        return meta

    def _verify_artifacts(self, artifacts: Artifacts) -> None:
        for role in ARTIFACT_ROLES:
            expected: dict[str, ArtifactEntry] = getattr(artifacts, role)
            actual = artifact_files(self.directory / role)
            if actual.keys() != expected.keys():
                missing = sorted(expected.keys() - actual.keys())
                unlisted = sorted(actual.keys() - expected.keys())
                raise ValueError(
                    f"Local artifacts differ in {role}: {missing=}, {unlisted=}"
                )
            for name, entry in expected.items():
                if identity(actual[name]) != (entry.sha256, entry.size):
                    raise ValueError(f"Artifact content mismatch: {role}/{name}")

    def _verify_source(self, entry: str) -> None:
        src_dir = self.directory / "src"
        if src_dir.is_symlink() or not src_dir.is_dir():
            raise ValueError(f"Expected entry script in {src_dir}")
        script_name = Path(entry).name
        script = src_dir / script_name
        if script.is_symlink() or not script.is_file():
            raise ValueError(f"Missing entry script in {src_dir}: {script_name}")
        patch = src_dir / "diff.patch"
        if patch.is_symlink() or (patch.exists() and not patch.is_file()):
            raise ValueError(f"Invalid diff.patch: {patch}")
        extra = sorted(
            p.name
            for p in src_dir.iterdir()
            if p.name not in {script_name, "diff.patch"}
        )
        if extra:
            raise ValueError(f"Unexpected files in {src_dir}: {extra}")

    def _verify_logs(self) -> None:
        logs_dir = self.directory / "logs"
        if logs_dir.is_symlink() or not logs_dir.is_dir():
            raise ValueError(f"Missing logs directory: {self.directory}")
        for name in ("stdout.log", "stderr.log", "root.log"):
            log_file = logs_dir / name
            if log_file.is_symlink() or not log_file.is_file():
                raise ValueError(f"Missing logs/{name}: {self.directory}")

    def verify(self, *, check_path: bool = True) -> RunMeta:
        """Verify metadata, execution logs, metrics schema, src, and artifact hashes."""
        meta = self.verify_metadata(check_path=check_path)
        self._verify_logs()
        metrics = self.directory / "metrics.parquet"
        if metrics.is_symlink() or (metrics.exists() and not metrics.is_file()):
            raise ValueError(f"Unexpected metric file: {metrics}")
        if metrics.exists() and dict(pl.read_parquet_schema(metrics)) != METRIC_SCHEMA:
            raise ValueError(f"Unexpected metric schema: {metrics}")
        if meta.source is not None:
            self._verify_source(meta.source.entry)
        self._verify_artifacts(meta.artifacts)
        return meta


def _default_repo() -> Path:
    main_file = getattr(sys.modules.get("__main__"), "__file__", None)
    if main_file:
        entry = Path(main_file).resolve()
        if entry.parent.name == "src":
            return _git.root(entry.parent)
    cwd = Path.cwd()
    try:
        return _git.root(cwd)
    except RuntimeError:
        if main_file:
            return _git.root(Path(main_file).resolve().parent)
        raise


def get_run(
    run_id: Pathish,
    *,
    repo: Pathish | None = None,
    project: str | None = None,
) -> Run:
    """Load an existing local [`Run`][liblaf.cherries.Run] by ID or directory path.

    Args:
        run_id: Run ID (with `.tmp` suffix for an unfinished run) or path to a
            run directory in the local store.
        repo: Optional Git checkout path. Defaults to the current working
            directory's Git repository (falling back to the entry script's
            repository when launched from outside the repo).
        project: Optional project name restriction.

    Returns:
        Matching local [`Run`][liblaf.cherries.Run] with `.id`, `.dir`,
        `.metadata`, and verification/annotation methods.

    Raises:
        FileNotFoundError: If no matching run exists.
        ValueError: If the run ID is ambiguous or outside `project`.
    """
    root = Path(repo) if repo is not None else _default_repo()
    target: str | Path = run_id if isinstance(run_id, str) else Path(run_id)
    return LocalStore(root, project).get(target)
