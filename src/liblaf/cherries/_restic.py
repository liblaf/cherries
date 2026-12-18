# Copyright (c) 2026 liblaf
# ruff: noqa: EM101, EM102, TRY003
"""Thin Restic archive adapter: one tagged snapshot per archived run."""

from __future__ import annotations

import ctypes
import json
import os
import shutil
import subprocess
import tempfile
from collections.abc import Sequence
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from ._io import load_yaml, lock_run, run_directory, validate_metadata
from ._storage import (
    LocalStore,
    RunRecord,
    matches_filters,
    plan_prune,
    prune_empty,
    select_ids,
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


def _install_restore(staged: Path, destination: Path, *, replace: bool) -> None:
    """Publish on Linux in one step, leaving the old copy in the staging area."""
    flags = _RENAME_EXCHANGE if replace else _RENAME_NOREPLACE
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.renameat2(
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


@dataclass(frozen=True)
class Snapshot:
    """One Restic snapshot corresponding to a Cherries run."""

    snapshot_id: str
    time: datetime
    project: str
    run_id: str
    original: str | None

    @property
    def order(self) -> tuple[datetime, str]:
        return (self.time, self.snapshot_id)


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
        raw = str(repository)
        if not raw.strip():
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
        if not any(os.environ.get(name) for name in _PASSWORD_ENV):
            if self.password_file is None:
                cmd.append("--insecure-no-password")
            else:
                cmd.extend(("--password-file", str(self.password_file)))
        return [*cmd, *args]

    def _run(
        self, *args: str, cwd: Path | None = None, check: bool = True
    ) -> subprocess.CompletedProcess[bytes]:
        result = subprocess.run(
            self._command(*args), cwd=cwd, capture_output=True, check=False
        )
        return _check_result(result, args[0]) if check else result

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
        return [
            Snapshot(
                item["id"],
                datetime.fromisoformat(item["time"]),
                _extract_tag(item["tags"], _PROJECT_PREFIX),
                _extract_tag(item["tags"], _RUN_PREFIX),
                item.get("original"),
            )
            for item in json.loads(result.stdout)
        ]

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

    def _resolve(self, run_id: str) -> Snapshot:
        matches = self.latest_snapshots(run_id=run_id)
        if not matches:
            raise FileNotFoundError(run_id)
        if len(matches) > 1:
            raise ValueError(f"Ambiguous run ID: {run_id}")
        return matches[0]

    def _read_yaml(self, snap: Snapshot) -> dict[str, Any]:
        data = load_yaml(
            self._run("dump", snap.snapshot_id, "/run.yaml").stdout.decode("utf-8"),
            f"{snap.snapshot_id}:/run.yaml",
        )
        meta = validate_metadata(data, expected_run_id=snap.run_id)
        if meta.project != snap.project:
            raise ValueError(
                f"Snapshot project {meta.project!r} does not match tag {snap.project!r}"
            )
        return data

    def show(self, run_id: str) -> dict[str, Any]:
        """Read run.yaml from the latest snapshot for a run ID."""
        return self._read_yaml(self._resolve(run_id))

    def push(self, run: RunRecord) -> str:
        """Archive a completed local run as one tagged Restic snapshot."""
        if run.directory.suffix == ".tmp":
            raise ValueError(f"Cannot push unfinished run: {run.directory}")
        if Path(self.repository).is_relative_to(run.directory):
            raise ValueError("Cannot archive a run inside its own directory")
        with lock_run(run.directory):
            meta = run.verify()
            project = _validate_tag("project", meta.project)
            if self.project is not None and self.project != project:
                raise ValueError(
                    f"Run project {project!r} does not match {self.project!r}"
                )
            return self._backup(run.directory, project, _validate_tag("run", meta.id))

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
        if existing is not None and not overwrite:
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
                    current = RunRecord(existing, local).metadata
                    if (
                        current["id"] != snap.run_id
                        or current["project"] != snap.project
                    ):
                        raise ValueError(
                            f"Refusing to overwrite a different run: {existing}"
                        )
                staged = Path(temp_dir) / snap.run_id
                self._run("restore", snap.snapshot_id, "--target", str(staged))
                meta = RunRecord(staged, local).verify(check_path=False)
                if (
                    meta.project != snap.project
                    or meta.time.start != data["time"]["start"]
                ):
                    raise ValueError(f"Restored metadata differs for {snap.run_id}")
                _install_restore(staged, destination, replace=replace)
                if existing is not None and existing != destination:
                    shutil.rmtree(existing)
                    prune_empty(existing.parent, local.root)
        finally:
            if not os.path.lexists(destination):
                prune_empty(destination.parent, local.root)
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
    ) -> list[Path]:
        """Restore one or more remote runs, optionally with tags and upstream lineage."""
        if not runs and not tags:
            raise ValueError("Specify at least one run or --tag")
        if not tags and not lineage:
            return [
                self.pull(run_id, local, overwrite=overwrite)
                for run_id in dict.fromkeys(runs)
            ]
        metadata, latest, _ = self._all_metadata()
        selected, seeds = select_ids(metadata, list(runs), tags, lineage=lineage)
        if lineage and not overwrite:
            for run_id in selected - seeds:
                existing = local.find(run_id)
                if existing is not None:
                    meta = RunRecord(existing, local).verify()
                    if (
                        meta.project != latest[run_id].project
                        or meta.artifacts.model_dump() != metadata[run_id]["artifacts"]
                    ):
                        raise ValueError(
                            f"Local dependency differs from archive: {run_id}"
                        )
                    selected.remove(run_id)
        return [
            self._pull_snapshot(
                latest[run_id], metadata[run_id], local, overwrite=overwrite
            )
            for run_id in sorted(selected)
        ]

    def list_metadata(
        self,
        *,
        tags: Sequence[str] = (),
        params: Sequence[tuple[str, Any]] = (),
        search: str | None = None,
        limit: int = 20,
        unfinished: bool = False,
    ) -> list[dict[str, Any]]:
        if unfinished:
            raise ValueError("--unfinished is only available for local runs")
        if limit < 0:
            raise ValueError("limit must be non-negative")
        if limit == 0:
            return []
        matches: list[dict[str, Any]] = []
        for snap in self.latest_snapshots():
            data = self._read_yaml(snap)
            if matches_filters(data, tags=tags, params=params, search=search):
                matches.append(data)
                if len(matches) >= limit:
                    break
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
        metadata = {rid: self._read_yaml(snap) for rid, snap in latest.items()}
        return metadata, latest, all_snaps

    def lineage(
        self, runs: Sequence[str] = (), *, tags: Sequence[str] = ()
    ) -> list[dict[str, Any]]:
        metadata, _, _ = self._all_metadata()
        keep, _ = plan_prune(metadata, list(runs), tags, require_seeds=False)
        return [metadata[rid] for rid in keep]

    def prune(
        self,
        runs: Sequence[str] = (),
        *,
        tags: Sequence[str] = (),
        unfinished: bool = False,
        dry_run: bool = False,
    ) -> dict[str, list[str]]:
        if unfinished:
            raise ValueError("--unfinished is only available for local runs")
        metadata, _, all_snaps = self._all_metadata()
        keep, drop = plan_prune(metadata, list(runs), tags)
        drop_snaps = [s.snapshot_id for rid in drop for s in all_snaps[rid]]
        if not dry_run and drop_snaps:
            self._run("forget", "--prune", *drop_snaps)
        return {"keep": keep, "remove": drop}

    def remove(self, run_id: str) -> None:
        snaps = self._raw_snapshots(run_id=run_id)
        if not snaps:
            raise FileNotFoundError(run_id)
        if len({snap.project for snap in snaps}) > 1:
            raise ValueError(f"Ambiguous run ID: {run_id}")
        self._run("forget", *(snap.snapshot_id for snap in snaps))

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
