# Copyright (c) 2026 liblaf
"""Local run records, integrity verification, and artifact-lineage pruning."""

from __future__ import annotations

import logging
import os
import shutil
import stat
import sys
from collections import defaultdict, deque
from collections.abc import Iterable, Iterator, Mapping, Sequence
from enum import StrEnum
from functools import cached_property
from pathlib import Path
from typing import Any, Literal

import polars as pl

from . import _git
from ._io import (
    ARTIFACT_ROLES,
    METRIC_SCHEMA,
    ArtifactEntry,
    Artifacts,
    RunMeta,
    artifact_files,
    copy,
    is_safe_name,
    is_valid_relpath,
    lock_run,
    lock_store,
    ordered_metadata,
    prune_empty_parents,
    read_yaml,
    run_directory,
    validate_metadata,
    validate_run_id,
    write_yaml,
)

_logger = logging.getLogger(__name__)
_DATE_PATTERN = "????/??/??"
_RUN_PATTERN = _DATE_PATTERN + "/*"
RUN_LOG_PATTERN = f"**/cherries/runs/{_RUN_PATTERN}/logs/**"


class RunStatus(StrEnum):
    """State of an experiment, with publication marking completion."""

    RUNNING = "RUNNING"
    """The writer holds the lock on the temporary directory."""
    FINISHED = "FINISHED"
    """The run has been published and is available to other experiments."""
    FAILED = "FAILED"
    """The writer stopped before publishing the run."""


type StatusFilter = RunStatus | Literal["ALL"]


def _has_record(directory: Path) -> bool:
    try:
        (directory / "run.yaml").lstat()
    except FileNotFoundError, NotADirectoryError:
        return False
    return True


def require_finished(directory: Path) -> None:
    """Only a published directory can supply a completed result."""
    if directory.suffix == ".tmp":
        raise ValueError(f"Unfinished run is not allowed: {directory}")


def read_run_metadata(directory: Path) -> dict[str, Any]:
    """Read `run.yaml` from a run directory, rejecting symlinks and non-files."""
    path = directory / "run.yaml"
    if not path.is_file(follow_symlinks=False):
        raise ValueError(f"Expected a regular file: {path}")
    return read_yaml(path)


def verify_run_metadata(
    directory: Path,
    runs_dir: Path,
    data: Mapping[str, Any] | None = None,
    *,
    check_path: bool = True,
) -> RunMeta:
    """Check metadata schema and daily partition without reading payloads."""
    loaded = read_run_metadata(directory) if data is None else data
    unfinished = directory.suffix == ".tmp"
    run_id = directory.name.removesuffix(".tmp")
    meta = validate_metadata(
        loaded,
        expected_run_id=run_id,
        unfinished=unfinished,
    )
    if check_path:
        expected = run_directory(
            runs_dir, meta.id, meta.time.start, unfinished=unfinished
        )
        if directory != expected:
            raise ValueError(f"Run directory does not match time.start: {directory}")
    return meta


def _verify_artifacts(directory: Path, artifacts: Artifacts) -> None:
    for role in ARTIFACT_ROLES:
        expected: dict[str, ArtifactEntry] = getattr(artifacts, role)
        actual = artifact_files(directory / role)
        if actual.keys() != expected.keys():
            missing = sorted(expected.keys() - actual.keys())
            unlisted = sorted(actual.keys() - expected.keys())
            raise ValueError(
                f"Local artifacts differ in {role}: {missing=}, {unlisted=}"
            )
        for name, entry in expected.items():
            entry.check(actual[name])


def _verify_source(directory: Path, entry: str) -> None:
    src_dir = directory / "src"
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
        p.name for p in src_dir.iterdir() if p.name not in {script_name, "diff.patch"}
    )
    if extra:
        raise ValueError(f"Unexpected files in {src_dir}: {extra}")


def _verify_logs(directory: Path) -> None:
    logs_dir = directory / "logs"
    if logs_dir.is_symlink() or not logs_dir.is_dir():
        raise ValueError(f"Missing logs directory: {directory}")
    for name in ("stdout.log", "stderr.log", "root.log"):
        log_file = logs_dir / name
        if log_file.is_symlink() or not log_file.is_file():
            raise ValueError(f"Missing logs/{name}: {directory}")


def verify_run(
    directory: Path,
    runs_dir: Path,
    *,
    check_path: bool = True,
) -> RunMeta:
    """Verify metadata, execution logs, metrics schema, source, and artifacts."""
    meta = verify_run_metadata(directory, runs_dir, check_path=check_path)
    _verify_logs(directory)
    metrics = directory / "metrics.parquet"
    if metrics.is_symlink() or (metrics.exists() and not metrics.is_file()):
        raise ValueError(f"Unexpected metric file: {metrics}")
    if metrics.exists() and dict(pl.read_parquet_schema(metrics)) != METRIC_SCHEMA:
        raise ValueError(f"Unexpected metric schema: {metrics}")
    _verify_source(directory, meta.source.entry)
    _verify_artifacts(directory, meta.artifacts)
    return meta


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
    """Match log filters against a run's recorded metadata."""
    return (
        all(tag in metadata["tags"] for tag in tags)
        and all(
            key in metadata["params"] and _json_equal(metadata["params"][key], value)
            for key, value in params
        )
        and (
            search is None
            or search in metadata["name"]
            or search in metadata.get("description", "")
            or search in metadata["source"]["entry"]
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
    *,
    running: Iterable[Mapping[str, Any]] = (),
    missing: set[str] | None = None,
) -> set[str]:
    """Trace inputs to producers. Fail on gaps unless the caller collects missing IDs."""
    producers = _producers(records)
    # Active jobs consume outputs but cannot supply them or be selected for removal.
    queue = deque((data["id"], data) for data in running)
    keep = set(seed_ids)
    for seed in keep:
        if seed not in records:
            raise FileNotFoundError(seed)
        queue.append((seed, records[seed]))
    while queue:
        current, data = queue.popleft()
        for name, entry in data["artifacts"]["inputs"].items():
            if parent := entry.get("from_run"):
                if parent not in records:
                    if missing is None:
                        raise FileNotFoundError(
                            f"Missing upstream run {parent} for {current}/inputs/{name}"
                        )
                    missing.add(parent)
                    continue
                prefix, _, output = name.partition("/")
                source = records[parent]["artifacts"]["outputs"].get(output)
                if prefix != parent or source != {
                    "sha256": entry["sha256"],
                    "size": entry["size"],
                }:
                    raise ValueError(
                        f"Input {current}/inputs/{name} does not match "
                        f"upstream run {parent}"
                    )
                parents = {parent}
            elif entry["size"] > 0:
                # Only inferred inputs consume the shared digest index.
                parents = producers.pop(entry["sha256"], set())
            else:
                continue
            for producer in parents:
                if producer not in keep:
                    keep.add(producer)
                    queue.append((producer, records[producer]))
    return keep


def select_ids(
    records: Mapping[str, Mapping[str, Any]],
    explicit_ids: Sequence[str],
    tags: Sequence[str],
    *,
    allow_empty: bool = False,
) -> set[str]:
    """Select explicit runs and runs matching every requested tag."""
    if not explicit_ids and not tags:
        raise ValueError("Specify at least one run ID or --tag")
    seeds: set[str] = set()
    for run_id in explicit_ids:
        if run_id not in records:
            raise FileNotFoundError(run_id)
        seeds.add(run_id)
    if tags:
        tagged = {
            run_id
            for run_id, data in records.items()
            if all(tag in data["tags"] for tag in tags)
        }
        if not tagged and not allow_empty:
            raise ValueError(f"No runs matched --tag: {', '.join(tags)}")
        seeds.update(tagged)
    return seeds


def lineage_records(
    records: Mapping[str, dict[str, Any]],
    explicit_ids: Sequence[str],
    tags: Sequence[str],
) -> list[dict[str, Any]]:
    """List the selected runs and their dependencies, newest first."""
    seeds = select_ids(records, explicit_ids, tags, allow_empty=True)
    missing: set[str] = set()
    selected = resolve_lineage(records, seeds, missing=missing)
    for run_id in sorted(missing):
        _logger.warning("Missing upstream run %s", run_id)
    return [records[rid] for rid in sorted(selected, reverse=True)]


def plan_prune(
    records: Mapping[str, Mapping[str, Any]],
    explicit_ids: Sequence[str],
    tags: Sequence[str],
    *,
    running: Iterable[Mapping[str, Any]] = (),
) -> tuple[list[str], list[str]]:
    """Return (keep_ids, drop_ids) sorted newest-first from lineage seeds."""
    seeds = select_ids(records, explicit_ids, tags)
    keep = resolve_lineage(records, seeds, running=running)
    return sorted(keep, reverse=True), sorted(records.keys() - keep, reverse=True)


class LocalStore:
    """Records in a repository's shared cherries/runs directory."""

    def __init__(self, repo: Path, project: str | None = None) -> None:
        self.repo, main = _git.roots(repo)
        self.root = main / "cherries"
        self._project = project

    @cached_property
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
        if not normalized.is_relative_to(self.runs_dir):
            # A checkout may be reached through a symlink above the store.
            if normalized.is_symlink():
                raise ValueError(f"Run directory contains a symlink: {candidate}")
            normalized = candidate.resolve()
        return self._checked_directory(normalized)

    def _locate(self, run: str | Path) -> Path:
        if isinstance(run, str) and is_safe_name(run):
            directory = self.find(run)
            if directory is None:
                raise FileNotFoundError(run)
            return directory
        candidate = Path(run)
        if not _has_record(candidate):
            raise FileNotFoundError(run)
        return self._resolve_store_path(candidate)

    def _records(
        self,
        *,
        status: StatusFilter = RunStatus.FINISHED,
        check_path: bool = False,
    ) -> Iterator[tuple[Run, dict[str, Any], RunStatus]]:
        if status not in (*RunStatus, "ALL"):
            raise ValueError(f"Invalid status filter: {status!r}")
        temporary = status in (RunStatus.RUNNING, RunStatus.FAILED)
        directories = (
            path
            for day in self._days()
            for path in day.iterdir()
            if (status == "ALL" or path.name.endswith(".tmp") == temporary)
            and _has_record(path)
        )
        ordered = sorted(
            directories,
            key=lambda path: (path.name.removesuffix(".tmp"), path.name),
            reverse=True,
        )
        for directory in ordered:
            record = Run(self._checked_directory(directory), self)
            try:
                actual = record.status
                if status not in ("ALL", actual):
                    continue
                data = record.metadata
                meta = verify_run_metadata(
                    record.dir, self.runs_dir, data, check_path=check_path
                )
            except FileNotFoundError, ValueError:
                # A run can be published or cleaned up while listing.
                if directory.suffix == ".tmp" and not directory.exists():
                    continue
                raise
            if self._project is None or meta.project == self._project:
                yield record, data, actual

    def runs(self, *, status: StatusFilter = RunStatus.FINISHED) -> list[Run]:
        return [record for record, _, _ in self._records(status=status)]

    def find(self, run_id: str) -> Path | None:
        """Resolve one ID across all dates and publication states."""
        validate_run_id(run_id)
        matches = [
            path
            for day in self._days()
            for path in (day / f"{run_id}.tmp", day / run_id)
            if _has_record(path)
        ]
        if len(matches) > 1:
            # Publication can move a run between the two probes on the same day.
            matches = [path for path in matches if _has_record(path)]
            if len(matches) > 1:
                raise ValueError(f"Ambiguous run ID: {run_id}")
        return self._checked_directory(matches[0]) if matches else None

    def get(self, run: str | Path) -> Run:
        record = Run(self._locate(run), self)
        if self._project is not None:
            meta = verify_run_metadata(record.dir, self.runs_dir, check_path=False)
            if meta.project != self._project:
                raise ValueError(
                    f"Run {record.id} is outside project {self._project!r}"
                )
        return record

    def show(self, run: str | Path) -> dict[str, Any]:
        directory = self._locate(run)
        data = read_run_metadata(directory)
        meta = verify_run_metadata(directory, self.runs_dir, data, check_path=False)
        if self._project is not None and meta.project != self._project:
            raise ValueError(f"Run {meta.id} is outside project {self._project!r}")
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
        status: StatusFilter = RunStatus.FINISHED,
    ) -> list[dict[str, Any]]:
        if limit < 0:
            raise ValueError("limit must be non-negative")
        if limit == 0:
            return []
        matches: list[dict[str, Any]] = []
        for _, data, actual in self._records(status=status):
            if matches_filters(data, tags=tags, params=params, search=search):
                matches.append({**data, "status": actual})
                if len(matches) >= limit:
                    break
        return matches

    def _completed(self) -> tuple[dict[str, Run], dict[str, dict[str, Any]]]:
        completed: dict[str, Run] = {}
        metadata: dict[str, dict[str, Any]] = {}
        for record, data, _ in self._records(check_path=True):
            run_id = record.id
            if run_id in completed:
                raise ValueError(f"Ambiguous run ID: {run_id}")
            completed[run_id] = record
            metadata[run_id] = data
        return completed, metadata

    def _finished_run(self, item: str | Path) -> Run:
        record = self.get(item)
        require_finished(record.dir)
        return record

    def _completed_ids(
        self,
        runs: Sequence[str | Path],
        completed: Mapping[str, Run],
    ) -> list[str]:
        return [
            item
            if isinstance(item, str) and item in completed
            else self._finished_run(item).id
            for item in runs
        ]

    def select_runs(
        self,
        runs: Sequence[str | Path] = (),
        *,
        tags: Sequence[str] = (),
        all_runs: bool = False,
    ) -> list[Run]:
        """Archive only the finished runs selected by ID, path, tag or --all."""
        if all_runs and (runs or tags):
            raise ValueError("Cannot combine --all with run IDs or --tag")
        if not runs and not tags and not all_runs:
            raise ValueError("Specify at least one run, --tag, or --all")
        if not tags and not all_runs:
            records = (self._finished_run(item) for item in runs)
            return list({record.dir: record for record in records}.values())
        completed, metadata = self._completed()
        if all_runs:
            return [completed[run_id] for run_id in sorted(completed)]
        selected = select_ids(metadata, self._completed_ids(runs, completed), tags)
        return [completed[run_id] for run_id in sorted(selected)]

    def lineage(
        self,
        runs: Sequence[str | Path] = (),
        *,
        tags: Sequence[str] = (),
    ) -> list[dict[str, Any]]:
        completed, metadata = self._completed()
        return lineage_records(metadata, self._completed_ids(runs, completed), tags)

    def prune(
        self,
        runs: Sequence[str | Path] = (),
        *,
        tags: Sequence[str] = (),
        dry_run: bool = False,
    ) -> dict[str, list[str]]:
        if not self.root.exists():
            keep, drop = plan_prune({}, self._completed_ids(runs, {}), tags)
            return {"keep": keep, "remove": drop}
        # Keep the dependency graph stable from selection through the last deletion.
        with lock_store(self.root):
            completed, metadata = self._completed()
            running = [
                data
                for _, data, _ in self._records(
                    status=RunStatus.RUNNING, check_path=True
                )
            ]
            keep, drop = plan_prune(
                metadata, self._completed_ids(runs, completed), tags, running=running
            )
            if not dry_run:
                for run_id in drop:
                    completed[run_id].remove()
        return {"keep": keep, "remove": drop}

    def gc(self, *, dry_run: bool = False) -> list[str]:
        """Remove only unlocked, identifiable failed runs in scope."""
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
                    try:
                        meta = verify_run_metadata(checked, self.runs_dir)
                    except (TypeError, ValueError) as error:
                        _logger.warning("Skipping %s: %s", checked, error)
                        continue
                    if self._project is not None and meta.project != self._project:
                        continue
                    removed.append(meta.id)
                    if not dry_run:
                        shutil.rmtree(checked)
            except BlockingIOError, FileNotFoundError, NotADirectoryError:
                continue
            if not dry_run:
                prune_empty_parents(checked.parent, self.root)
        return removed


class Run:
    """Handle to a local run record returned by [`get_run`][liblaf.cherries.get_run].

    Provides read access to the directory, manifest, and lifecycle status, plus
    verification and post-run annotation methods.
    """

    def __init__(self, directory: Path, store: LocalStore) -> None:
        self._dir = directory
        self._store = store

    @property
    def dir(self) -> Path:
        """Absolute path to this run's directory."""
        return self._dir

    @property
    def metadata(self) -> dict[str, Any]:
        """Return the parsed `run.yaml` manifest mapping."""
        return read_run_metadata(self._dir)

    @property
    def id(self) -> str:
        """Return the run ID (without any `.tmp` suffix)."""
        return self._dir.name.removesuffix(".tmp")

    @property
    def status(self) -> RunStatus:
        """Read the current state from publication and the live directory lock."""
        if self._dir.suffix != ".tmp":
            return RunStatus.FINISHED
        try:
            with lock_run(self._dir, shared=True):
                return RunStatus.FAILED
        except BlockingIOError:
            return RunStatus.RUNNING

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
        """Update mutable annotations on a completed local run.

        Applies tag removals before additions, and extra assignments before
        removals. Recorded `params` and artifacts remain fixed.

        Args:
            name: Optional replacement display name.
            description: Optional replacement description. Mutually exclusive
                with `clear_description`.
            clear_description: Remove `description` from `run.yaml`.
            add_tags: Tags to append (preserving existing order and uniqueness).
            remove_tags: Tags to remove before applying `add_tags`.
            extras: Key-value pairs to merge into `extras`.
            unset_extras: Keys to remove from `extras` after merging `extras`.

        Returns:
            Absolute path to this run's directory.

        Raises:
            ValueError: If the run is unfinished, both `description` and
                `clear_description` are passed, or the updated manifest is invalid.
            TypeError: If `add_tags`, `remove_tags`, or `unset_extras` is a bare `str`.
        """
        require_finished(self._dir)
        if description is not None and clear_description:
            raise ValueError("Cannot pass both description and clear_description")
        for field_name, values in (
            ("add_tags", add_tags),
            ("remove_tags", remove_tags),
            ("unset_extras", unset_extras),
        ):
            if isinstance(values, str):
                raise TypeError(f"{field_name} must be a sequence of strings, not str")
        with lock_run(self._dir):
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
            verify_run_metadata(self._dir, self._store.runs_dir, data)
            write_yaml(self._dir / "run.yaml", data)
        return self._dir

    def add(self, source: str | os.PathLike[str], target: str) -> Path:
        """Copy a report or asset file or directory into a completed local run.

        Existing files at matching paths are replaced. Recorded execution files
        (`inputs/`, `outputs/`, `logs/`, `src/`, `run.yaml`) are fixed.

        Args:
            source: Local file or directory to copy.
            target: Relative POSIX destination under `assets/` or `reports/`,
                or `README.md` / `README.html` at the run root.

        Returns:
            Absolute path to the copied destination inside this run.

        Raises:
            FileNotFoundError: If `source` does not exist.
            ValueError: If the run is unfinished, `target` is outside the
                editable locations, `source` is an empty directory, or the
                destination conflicts with a symlink or file/directory type.
        """
        require_finished(self._dir)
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
        destination = self._dir / logical
        with lock_run(self._dir):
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
        """Delete this local run directory and prune empty date partitions.

        Raises:
            BlockingIOError: If another process holds the run's lock.
            ValueError: If the manifest is invalid or misplaced.
        """
        with lock_run(self._dir):
            verify_run_metadata(self._dir, self._store.runs_dir)
            shutil.rmtree(self._dir)
        prune_empty_parents(self._dir.parent, self._store.root)

    def verify(self) -> None:
        """Verify metadata, execution logs, metrics schema, source, and artifact hashes.

        Raises:
            ValueError: If the manifest, directory partition, logs, metrics
                schema, entry script, or any input/output artifact fails checks.
        """
        verify_run(self._dir, self._store.runs_dir)


def default_store(
    repo: str | os.PathLike[str] | None = None,
    project: str | None = None,
) -> LocalStore:
    """Open the local store for `repo` or the default repository."""
    if repo is not None:
        return LocalStore(Path(repo), project)
    main_file = getattr(sys.modules.get("__main__"), "__file__", None)
    if main_file:
        entry = Path(main_file).resolve()
        if entry.parent.name == "src":
            return LocalStore(entry.parent, project)
    try:
        return LocalStore(Path.cwd(), project)
    except RuntimeError:
        if main_file:
            return LocalStore(Path(main_file).resolve().parent, project)
        raise


def get_run(
    run_id: str | os.PathLike[str],
    *,
    repo: str | os.PathLike[str] | None = None,
    project: str | None = None,
) -> Run:
    """Load an existing local [`Run`][liblaf.cherries.Run] by ID or directory path.

    Args:
        run_id: Run ID or path to a local run directory. The ID stays the same
            while the run is active and after it finishes or fails.
        repo: Git worktree to use. A study script in `src/` defaults to its
            own checkout, even when launched from another repository. Otherwise
            Cherries uses the working directory's repository, then the entry
            script's repository if outside Git. All worktrees share the store
            under `<main-worktree>/cherries/`.
        project: Optional project name restriction.

    Returns:
        Matching local [`Run`][liblaf.cherries.Run] with `.id`, `.dir`, `.status`,
        `.metadata`, and verification and annotation methods.

    Raises:
        FileNotFoundError: If no matching run exists.
        ValueError: If the run ID is ambiguous or outside `project`.
    """
    target: str | Path = run_id if isinstance(run_id, str) else Path(run_id)
    return default_store(repo, project).get(target)
