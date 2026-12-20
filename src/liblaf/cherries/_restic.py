# Copyright (c) 2026 liblaf
"""Thin Restic archive adapter: one tagged snapshot per archived run."""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from ._io import (
    RunMeta,
    atomic_bytes,
    is_safe_name,
    load_yaml,
    lock_run,
    prune_empty_parents,
    run_directory,
    validate_metadata,
)
from ._storage import (
    LocalStore,
    Run,
    RunStatus,
    StatusFilter,
    lineage_records,
    matches_filters,
    plan_prune,
    read_run_metadata,
    require_finished,
    resolve_lineage,
    select_ids,
    verify_run,
)

_HOST = "cherries"
_NAMESPACE_TAG = "cherries"
_INCOMPLETE_TAG = "cherries-incomplete"
_PROJECT_PREFIX = "project:"
_RUN_PREFIX = "run:"
_PASSWORD_ENV = (
    "RESTIC_PASSWORD",
    "RESTIC_PASSWORD_FILE",
    "RESTIC_PASSWORD_COMMAND",
)
_REPO_MISSING_EXIT = 10
_AT_FDCWD = -100
_RENAME_NOREPLACE = 1
_RENAME_EXCHANGE = 2
_DUMP_WORKERS = 8
_LIBC = ctypes.CDLL(None, use_errno=True)
_RENAMEAT2 = _LIBC.renameat2
_RENAMEAT2.argtypes = [
    ctypes.c_int,
    ctypes.c_char_p,
    ctypes.c_int,
    ctypes.c_char_p,
    ctypes.c_uint,
]
_RENAMEAT2.restype = ctypes.c_int


def _install_restore(staged: Path, destination: Path, *, replace: bool) -> None:
    """Publish on Linux in one step, leaving the old copy in the staging area."""
    flags = _RENAME_EXCHANGE if replace else _RENAME_NOREPLACE
    if _RENAMEAT2(
        _AT_FDCWD, os.fsencode(staged), _AT_FDCWD, os.fsencode(destination), flags
    ):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), destination)


def _validate_tag(kind: str, value: str) -> str:
    if not value or "," in value or any(ch.isspace() for ch in value):
        raise ValueError(f"Invalid Restic {kind} tag value: {value!r}")
    return value


def _extract_tag(tags: Sequence[str], prefix: str) -> str:
    values = [tag.removeprefix(prefix) for tag in tags if tag.startswith(prefix)]
    if len(values) != 1:
        raise ValueError(f"Expected exactly one {prefix} tag in {tags!r}")
    return _validate_tag(prefix.removesuffix(":"), values[0])


def _backup_id(output: bytes) -> str | None:
    """A successful unchanged backup has a summary but no new snapshot ID."""
    for line in reversed(output.splitlines()):
        if line.strip():
            event = json.loads(line)
            if event["message_type"] == "summary":
                snapshot_id: str | None = event.get("snapshot_id")
                return snapshot_id
    raise RuntimeError("Restic backup did not return a summary")


def _summary_int(summary: object, key: str) -> int | None:
    if not isinstance(summary, dict):
        return None
    value = summary.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


@dataclass(frozen=True)
class Snapshot:
    """One Restic snapshot corresponding to a Cherries run."""

    snapshot_id: str
    time: datetime
    project: str
    run_id: str
    original: str | None
    short_id: str = ""
    files: int | None = None
    size: int | None = None

    def __post_init__(self) -> None:
        if not self.short_id:
            object.__setattr__(self, "short_id", self.snapshot_id[:8])

    @property
    def order(self) -> tuple[datetime, str]:
        return (self.time, self.snapshot_id)


def _parse_snapshot(item: Mapping[str, Any]) -> Snapshot:
    summary = item.get("summary")
    snapshot_id: str = item["id"]
    short_id = item.get("short_id")
    return Snapshot(
        snapshot_id=snapshot_id,
        short_id=short_id
        if isinstance(short_id, str) and short_id
        else snapshot_id[:8],
        time=datetime.fromisoformat(item["time"]),
        project=_extract_tag(item["tags"], _PROJECT_PREFIX),
        run_id=_extract_tag(item["tags"], _RUN_PREFIX),
        original=item.get("original"),
        files=_summary_int(summary, "total_files_processed"),
        size=_summary_int(summary, "total_bytes_processed"),
    )


def _check_result(
    result: subprocess.CompletedProcess[bytes], command: str
) -> subprocess.CompletedProcess[bytes]:
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).decode(errors="replace").strip()
        raise RuntimeError(f"restic {command} failed: {detail}")
    return result


def is_local_repository(raw: str) -> bool:
    """Return whether a Restic repository string refers to a local filesystem path."""
    return ":" not in raw or raw.startswith(("/", "./", "../", "~"))


class ResticStore:
    """Restic repository storing each archived run as one tagged snapshot."""

    def __init__(
        self,
        repository: str | Path,
        project: str | None = None,
        *,
        password_file: Path | None = None,
    ) -> None:
        raw = str(repository).strip()
        if not raw:
            raise ValueError("Restic repository must not be empty")
        self.repository = (
            str(Path(raw).expanduser().resolve()) if is_local_repository(raw) else raw
        )
        self.project = (
            _validate_tag("project", project) if project is not None else None
        )
        self.password_file = password_file

    def _command(self, *args: str) -> list[str]:
        cmd = ["restic", "-r", self.repository]
        if self.password_file is not None and not any(
            os.environ.get(name) for name in _PASSWORD_ENV
        ):
            cmd.extend(("--password-file", str(self.password_file)))
        return [*cmd, *args]

    def _run(
        self, *args: str, cwd: Path | None = None, check: bool = True
    ) -> subprocess.CompletedProcess[bytes]:
        result = subprocess.run(
            self._command(*args),
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=False,
        )
        return _check_result(result, args[0]) if check else result

    def _cache_dir(self) -> Path:
        xdg = os.environ.get("XDG_CACHE_HOME")
        base = Path(xdg) if xdg else Path.home() / ".cache"
        repo_key = hashlib.sha256(self.repository.encode("utf-8")).hexdigest()[:16]
        return base / "liblaf" / "cherries" / "restic" / repo_key

    def _cache_path(self, snapshot_id: str) -> Path | None:
        if not is_safe_name(snapshot_id):
            return None
        return self._cache_dir() / f"{snapshot_id}.yaml"

    def _parse_yaml(
        self, text: str, snap: Snapshot, source: str | Path
    ) -> dict[str, Any]:
        data = load_yaml(text, source)
        meta = validate_metadata(data, expected_run_id=snap.run_id)
        if meta.project != snap.project:
            raise ValueError(
                f"Snapshot project {meta.project!r} does not match tag {snap.project!r}"
            )
        return data

    def _load_cached_yaml(self, snap: Snapshot) -> dict[str, Any] | None:
        path = self._cache_path(snap.snapshot_id)
        if path is None:
            return None
        try:
            if not path.is_file(follow_symlinks=False):
                return None
            text = path.read_text(encoding="utf-8")
            return self._parse_yaml(text, snap, path)
        except OSError, TypeError, ValueError:
            return None

    def _cache_yaml(self, snapshot_id: str, raw: bytes) -> None:
        path = self._cache_path(snapshot_id)
        if path is None:
            return
        try:
            atomic_bytes(path, raw)
        except OSError:
            return

    def _evict_cache(self, snapshot_ids: Sequence[str]) -> None:
        for snapshot_id in snapshot_ids:
            path = self._cache_path(snapshot_id)
            if path is not None:
                path.unlink(missing_ok=True)

    def _raw_snapshots(
        self,
        *,
        project: str | None = None,
        run_id: str | None = None,
        initialize: bool = False,
    ) -> list[Snapshot]:
        tags = [_NAMESPACE_TAG]
        selected_project = project if project is not None else self.project
        if selected_project is not None:
            tags.append(f"{_PROJECT_PREFIX}{selected_project}")
        if run_id is not None:
            tags.append(f"{_RUN_PREFIX}{_validate_tag('run', run_id)}")
        result = self._run(
            "snapshots", "--host", _HOST, "--tag", ",".join(tags), "--json", check=False
        )
        if initialize and result.returncode == _REPO_MISSING_EXIT:
            self._run("init")
            return []
        _check_result(result, "snapshots")
        return [_parse_snapshot(item) for item in json.loads(result.stdout)]

    def latest_snapshots(self, *, run_id: str | None = None) -> list[Snapshot]:
        """Return the newest snapshot per (project, run_id), newest run ID first."""
        newest: dict[tuple[str, str], Snapshot] = {}
        for snap in self._raw_snapshots(run_id=run_id):
            key = (snap.project, snap.run_id)
            if key not in newest or snap.order > newest[key].order:
                newest[key] = snap
        return sorted(
            newest.values(),
            key=lambda s: (s.run_id, s.order),
            reverse=True,
        )

    def list_snapshots(self, *, limit: int = 20) -> list[Snapshot]:
        """Return the newest archived snapshots without dumping `run.yaml`."""
        if limit < 0:
            raise ValueError("limit must be non-negative")
        if limit == 0:
            return []
        return self.latest_snapshots()[:limit]

    def _resolve(self, run_id: str) -> Snapshot:
        matches = self.latest_snapshots(run_id=run_id)
        if not matches:
            raise FileNotFoundError(run_id)
        if len(matches) > 1:
            raise ValueError(f"Ambiguous run ID: {run_id}")
        return matches[0]

    def _dump_yaml(self, snap: Snapshot) -> dict[str, Any]:
        raw = self._run("dump", "--no-lock", snap.snapshot_id, "/run.yaml").stdout
        data = self._parse_yaml(
            raw.decode("utf-8"), snap, f"{snap.snapshot_id}:/run.yaml"
        )
        self._cache_yaml(snap.snapshot_id, raw)
        return data

    def _read_yaml(self, snap: Snapshot) -> dict[str, Any]:
        cached = self._load_cached_yaml(snap)
        if cached is not None:
            return cached
        return self._dump_yaml(snap)

    def _read_manifests(self, snaps: Sequence[Snapshot]) -> dict[str, dict[str, Any]]:
        results: dict[str, dict[str, Any]] = {}
        misses: list[Snapshot] = []
        for snap in snaps:
            if snap.snapshot_id in results:
                continue
            cached = self._load_cached_yaml(snap)
            if cached is not None:
                results[snap.snapshot_id] = cached
            else:
                misses.append(snap)
        if len(misses) == 1:
            results[misses[0].snapshot_id] = self._dump_yaml(misses[0])
        elif misses:
            workers = min(_DUMP_WORKERS, len(misses))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                for snap, data in zip(
                    misses, pool.map(self._dump_yaml, misses), strict=True
                ):
                    results[snap.snapshot_id] = data
        return results

    def show(self, run_id: str) -> dict[str, Any]:
        """Read run.yaml from the latest snapshot for a run ID."""
        return self._read_yaml(self._resolve(run_id))

    def push(self, run: Run) -> str:
        """Archive a completed local run as one tagged Restic snapshot."""
        require_finished(run.dir)
        if is_local_repository(self.repository) and Path(
            self.repository
        ).is_relative_to(run.dir):
            raise ValueError("Cannot archive a run inside its own directory")
        with lock_run(run.dir):
            run.verify()
            raw_yaml = (run.dir / "run.yaml").read_bytes()
            data = load_yaml(raw_yaml.decode("utf-8"), run.dir / "run.yaml")
            project = _validate_tag("project", data["project"])
            if self.project is not None and self.project != project:
                raise ValueError(
                    f"Run project {project!r} does not match {self.project!r}"
                )
            snapshot_id = self._backup(
                run.dir, project, _validate_tag("run", data["id"])
            )
            self._cache_yaml(snapshot_id, raw_yaml)
            return snapshot_id

    def _backup(self, directory: Path, project: str, run_id: str) -> str:
        # Restic can create a partial snapshot and still exit with an error.
        # Only a successful backup may be visible to pull, prune and gc.
        previous = self._raw_snapshots(project=project, run_id=run_id, initialize=True)
        parent = max(previous, key=lambda snap: snap.order, default=None)
        parent_args = ("--parent", parent.snapshot_id) if parent else ("--force",)
        tags = f"{_PROJECT_PREFIX}{project},{_RUN_PREFIX}{run_id}"
        result = self._run(
            "backup",
            "--host",
            _HOST,
            "--group-by",
            "tags",
            *parent_args,
            "--skip-if-unchanged",
            "--tag",
            f"{_INCOMPLETE_TAG},{tags}",
            "--json",
            ".",
            cwd=directory,
        )
        pending = _backup_id(result.stdout)
        if not pending:
            if parent is None:
                raise RuntimeError(f"Restic did not create a snapshot for {run_id}")
            return parent.snapshot_id
        self._run("tag", "--set", f"{_NAMESPACE_TAG},{tags}", pending)
        # Retagging changes the ID. The original field identifies our snapshot
        # even if someone else published a newer revision concurrently.
        for snap in self._raw_snapshots(project=project, run_id=run_id):
            if snap.original == pending:
                return snap.snapshot_id
        raise RuntimeError(f"Could not confirm publication of snapshot {pending}")

    def _pull_snapshot(
        self,
        snap: Snapshot,
        data: dict[str, Any],
        local: LocalStore,
        *,
        overwrite: bool = False,
    ) -> Path:
        existing = local.find(snap.run_id)
        destination = run_directory(local.runs_dir, snap.run_id, data["time"]["start"])
        if existing is not None:
            require_finished(existing)
            if not overwrite:
                raise FileExistsError(existing)
        dangling = destination.is_symlink() and not destination.exists()
        replace = overwrite and (existing == destination or dangling)
        if not replace and os.path.lexists(destination):
            raise FileExistsError(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        try:
            with (
                lock_run(existing) if existing is not None else nullcontext(),
                tempfile.TemporaryDirectory(
                    prefix=".cherries-pull-", dir=destination.parent
                ) as temp_dir,
            ):
                if existing is not None:
                    current = read_run_metadata(existing)
                    if (
                        current["id"] != snap.run_id
                        or current["project"] != snap.project
                    ):
                        raise ValueError(
                            f"Refusing to overwrite a different run: {existing}"
                        )
                staged = Path(temp_dir) / snap.run_id
                self._run("restore", snap.snapshot_id, "--target", str(staged))
                meta = verify_run(staged, local.runs_dir, check_path=False)
                if (
                    meta.project != snap.project
                    or meta.time.start != data["time"]["start"]
                ):
                    raise ValueError(f"Restored metadata differs for {snap.run_id}")
                _install_restore(staged, destination, replace=replace)
                if existing is not None and existing != destination:
                    shutil.rmtree(existing)
                    prune_empty_parents(existing.parent, local.root)
        finally:
            if not os.path.lexists(destination):
                prune_empty_parents(destination.parent, local.root)
        return destination

    def pull(self, run_id: str, local: LocalStore, *, overwrite: bool = False) -> Path:
        """Restore a remote run snapshot into the local repository's daily layout."""
        snap = self._resolve(run_id)
        return self._pull_snapshot(
            snap, self._read_yaml(snap), local, overwrite=overwrite
        )

    def pull_runs(
        self,
        runs: Sequence[str] = (),
        *,
        tags: Sequence[str] = (),
        lineage: bool = False,
        local: LocalStore,
        overwrite: bool = False,
    ) -> Iterator[Path]:
        """Yield each installed run immediately, including before a later failure."""
        if not runs and not tags:
            raise ValueError("Specify at least one run or --tag")
        if not tags and not lineage:
            for run_id in dict.fromkeys(runs):
                yield self.pull(run_id, local, overwrite=overwrite)
            return
        metadata, latest, _ = self._all_metadata()
        seeds = select_ids(metadata, runs, tags)
        selected = resolve_lineage(metadata, seeds) if lineage else seeds
        if not overwrite:
            for run_id in sorted(selected):
                existing = local.find(run_id)
                if existing is None:
                    continue
                if not lineage:
                    raise FileExistsError(existing)
                require_finished(existing)
                meta = verify_run(existing, local.runs_dir)
                expected = RunMeta.model_validate(metadata[run_id])
                if (
                    meta.project != latest[run_id].project
                    or meta.artifacts != expected.artifacts
                ):
                    raise ValueError(f"Local run differs from archive: {run_id}")
                selected.remove(run_id)
        for run_id in sorted(selected):
            yield self._pull_snapshot(
                latest[run_id], metadata[run_id], local, overwrite=overwrite
            )

    def list_metadata(
        self,
        *,
        tags: Sequence[str] = (),
        params: Sequence[tuple[str, Any]] = (),
        search: str | None = None,
        limit: int = 20,
        status: StatusFilter = RunStatus.FINISHED,
    ) -> list[dict[str, Any]]:
        if status not in (*RunStatus, "ALL"):
            raise ValueError(f"Invalid status filter: {status!r}")
        if status in (RunStatus.RUNNING, RunStatus.FAILED):
            raise ValueError(f"--status {status} is only available for local runs")
        if limit < 0:
            raise ValueError("limit must be non-negative")
        if limit == 0:
            return []
        snaps = self.latest_snapshots()
        matches: list[dict[str, Any]] = []
        batch_size = max(limit, _DUMP_WORKERS)
        for offset in range(0, len(snaps), batch_size):
            chunk = snaps[offset : offset + batch_size]
            by_id = self._read_manifests(chunk)
            for snap in chunk:
                data = by_id[snap.snapshot_id]
                if matches_filters(data, tags=tags, params=params, search=search):
                    matches.append({**data, "status": RunStatus.FINISHED})
                    if len(matches) >= limit:
                        return matches
        return matches

    def _all_metadata(
        self,
    ) -> tuple[
        dict[str, dict[str, Any]], dict[str, Snapshot], dict[str, list[Snapshot]]
    ]:
        all_snaps: dict[str, list[Snapshot]] = {}
        latest: dict[str, Snapshot] = {}
        for snap in self._raw_snapshots():
            if snap.run_id in latest and latest[snap.run_id].project != snap.project:
                raise ValueError(f"Ambiguous run ID: {snap.run_id}")
            all_snaps.setdefault(snap.run_id, []).append(snap)
            if snap.run_id not in latest or snap.order > latest[snap.run_id].order:
                latest[snap.run_id] = snap
        by_id = self._read_manifests(list(latest.values()))
        metadata = {rid: by_id[snap.snapshot_id] for rid, snap in latest.items()}
        return metadata, latest, all_snaps

    def lineage(
        self, runs: Sequence[str] = (), *, tags: Sequence[str] = ()
    ) -> list[dict[str, Any]]:
        metadata, _, _ = self._all_metadata()
        return lineage_records(metadata, runs, tags)

    def prune(
        self,
        runs: Sequence[str] = (),
        *,
        tags: Sequence[str] = (),
        dry_run: bool = False,
    ) -> dict[str, list[str]]:
        metadata, _, all_snaps = self._all_metadata()
        keep, drop = plan_prune(metadata, runs, tags)
        drop_snaps = [s.snapshot_id for rid in drop for s in all_snaps[rid]]
        if not dry_run and drop_snaps:
            self._run("forget", "--prune", *drop_snaps)
            self._evict_cache(drop_snaps)
        return {"keep": keep, "remove": drop}

    def remove(self, run_id: str) -> None:
        snaps = self._raw_snapshots(run_id=run_id)
        if not snaps:
            raise FileNotFoundError(run_id)
        if len({snap.project for snap in snaps}) > 1:
            raise ValueError(f"Ambiguous run ID: {run_id}")
        snapshot_ids = [snap.snapshot_id for snap in snaps]
        self._run("forget", *snapshot_ids)
        self._evict_cache(snapshot_ids)

    def gc(self, *, dry_run: bool = False) -> str:
        """Keep the latest snapshot per run and prune unreferenced Restic packs."""
        tag_filter = (
            f"{_NAMESPACE_TAG},{_PROJECT_PREFIX}{self.project}"
            if self.project is not None
            else _NAMESPACE_TAG
        )
        forget_args = [
            "forget",
            "--host",
            _HOST,
            "--tag",
            tag_filter,
            "--group-by",
            "tags",
            "--keep-last",
            "1",
        ]
        extra = ("--dry-run",) if dry_run else ()
        forgotten = self._run(*forget_args, *extra).stdout.decode(
            "utf-8", errors="replace"
        )
        pruned = self._run("prune", *extra).stdout.decode("utf-8", errors="replace")
        return forgotten + pruned
