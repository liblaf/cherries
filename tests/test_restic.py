# Copyright (c) 2026 liblaf
"""Restic remote archive round-trip, tagging, query, lineage, prune, and gc."""

from __future__ import annotations

import json
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from liblaf.cherries._io import read_yaml, write_yaml
from liblaf.cherries._restic import ResticStore
from liblaf.cherries._storage import LocalStore, RunStatus

from .conftest import make_run, needs_restic


@needs_restic
def test_restic_push_show_repush_and_gc(
    repo: Path, saved: Path, tmp_path: Path
) -> None:
    local = LocalStore(repo)
    run = local.get(saved.name)
    remote = ResticStore(tmp_path / "restic-archive", local.project)

    first_snap = remote.push(run)
    assert first_snap
    snapshots = remote.latest_snapshots()
    assert len(snapshots) == 1
    assert snapshots[0].run_id == saved.name
    assert snapshots[0].project == local.project

    # Unchanged re-push skips creating a duplicate snapshot.
    assert remote.push(run) == first_snap
    assert len(remote._raw_snapshots(run_id=saved.name)) == 1  # noqa: SLF001

    report = tmp_path / "README.md"
    report.write_text("# Run summary\n")
    run.add(report, "README.md")
    run.edit(description="updated report", add_tags=["checked"])
    second_snap = remote.push(run)
    assert second_snap != first_snap
    assert len(remote._raw_snapshots(run_id=saved.name)) == 2  # noqa: SLF001

    assert remote.show(saved.name)["description"] == "updated report"
    assert [m["id"] for m in remote.list_metadata(tags=["checked"])] == [saved.name]
    assert [m["status"] for m in remote.list_metadata(status="ALL")] == [
        RunStatus.FINISHED
    ]

    # Dry-run GC keeps both snapshots; real GC collapses to the latest snapshot.
    remote.gc(dry_run=True)
    assert len(remote._raw_snapshots(run_id=saved.name)) == 2  # noqa: SLF001
    remote.gc()
    assert len(remote._raw_snapshots(run_id=saved.name)) == 1  # noqa: SLF001
    assert remote.latest_snapshots(run_id=saved.name)[0].snapshot_id == second_snap


@needs_restic
def test_restic_pull_preserves_timezone_and_overwrite_semantics(
    repo: Path, saved: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    local = LocalStore(repo)
    run = local.get(saved.name)
    report = tmp_path / "README.md"
    report.write_text("# Run summary\n")
    run.add(report, "README.md")
    remote = ResticStore(tmp_path / "restic-archive", repo.name)
    remote.push(run)
    original_data = run.metadata
    run.remove()
    try:
        with monkeypatch.context() as changed:
            changed.setenv("TZ", "Pacific/Honolulu")
            time.tzset()
            restored = remote.pull(saved.name, local)
            assert restored == saved
            assert read_yaml(restored / "run.yaml") == original_data
            assert (restored / "README.md").read_text() == "# Run summary\n"
            assert (restored / "outputs/result.txt").read_text() == "shared contents"
            assert (restored / "src/diff.patch").is_file()
            local.get(saved.name).verify()
            with pytest.raises(FileExistsError):
                remote.pull(saved.name, local)
            assert remote.pull(saved.name, local, overwrite=True) == saved
    finally:
        time.tzset()


@needs_restic
def test_restic_lineage_prune_and_remove(repo: Path, tmp_path: Path) -> None:
    local = LocalStore(repo)
    remote = ResticStore(tmp_path / "restic-archive", repo.name)
    mesh = b"mesh data"
    result = b"result data"

    r1 = "00000000-0000-7000-8000-000000000001"
    r2 = "00000000-0000-7000-8000-000000000002"
    r3 = "00000000-0000-7000-8000-000000000003"
    make_run(local, r1, outputs={"mesh.vtu": mesh})
    make_run(
        local,
        r2,
        tags=["selected"],
        inputs={"mesh.vtu": mesh},
        outputs={"res.vtu": result},
    )
    make_run(local, r3, outputs={"trash.vtu": b"unused"})
    for run_id in (r1, r2, r3):
        remote.push(local.get(run_id))

    lineage = [item["id"] for item in remote.lineage(tags=["selected"])]
    assert lineage == [
        "00000000-0000-7000-8000-000000000002",
        "00000000-0000-7000-8000-000000000001",
    ]

    dry = remote.prune(tags=["selected"], dry_run=True)
    assert dry == {
        "keep": lineage,
        "remove": ["00000000-0000-7000-8000-000000000003"],
    }
    assert len(remote.latest_snapshots()) == 3

    assert remote.prune(tags=["selected"]) == dry
    assert [snap.run_id for snap in remote.latest_snapshots()] == lineage

    remote.remove("00000000-0000-7000-8000-000000000001")
    assert [snap.run_id for snap in remote.latest_snapshots()] == [
        "00000000-0000-7000-8000-000000000002"
    ]


@needs_restic
def test_restic_pull_runs_supports_lineage_and_tags(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    local = LocalStore(repo)
    remote = ResticStore(tmp_path / "restic-archive", local.project)
    mesh = b"mesh data"

    r1 = "00000000-0000-7000-8000-000000000001"
    r2 = "00000000-0000-7000-8000-000000000002"
    r3 = "00000000-0000-7000-8000-000000000003"
    make_run(local, r1, inputs={"external": b"raw"}, outputs={"mesh.vtu": mesh})
    source = f"{r1}/mesh.vtu"
    consumer = make_run(
        local, r2, tags=["selected"], inputs={source: mesh}, outputs={"out": b"ok"}
    )
    data = local.show(consumer)
    data["artifacts"]["inputs"][source]["from_run"] = r1
    write_yaml(consumer / "run.yaml", data)
    make_run(local, r3, outputs={"mesh.vtu": mesh})
    for run_id in (r1, r2, r3):
        remote.push(local.get(run_id))
        local.get(run_id).remove()

    # Pull r2 with --lineage uses push-warmed cache (0 dumps) without redundant snapshots calls.
    calls: list[tuple[str, ...]] = []
    original_run = remote._run  # noqa: SLF001

    def traced(*args: str, **kwargs: Any) -> Any:
        calls.append(args)
        return original_run(*args, **kwargs)

    monkeypatch.setattr(remote, "_run", traced)
    pulled = remote.pull_runs([r2], lineage=True, local=local)
    assert [p.name for p in pulled] == [r1, r2]
    assert local.show(r2)["artifacts"]["inputs"][source]["from_run"] == r1
    assert local.find(r3) is None
    assert sum(1 for c in calls if c[0] == "snapshots") == 1
    assert sum(1 for c in calls if c[0] == "dump") == 0
    assert sum(1 for c in calls if c[0] == "restore") == 2

    # Remove only r2; re-pulling with --lineage skips already-present ancestor r1.
    local.get(r2).remove()
    pulled_again = remote.pull_runs(tags=["selected"], lineage=True, local=local)
    assert [p.name for p in pulled_again] == [r2]

    # A corrupt local ancestor must not count as a successful lineage restore.
    local.remove(r2)
    (local.get(r1).dir / "outputs/mesh.vtu").write_bytes(b"corrupt")
    with pytest.raises(ValueError, match="Artifact content mismatch"):
        list(remote.pull_runs([r2], lineage=True, local=local))
    assert local.find(r2) is None

    # With overwrite=True, both r1 and r2 are restored.
    overwritten = remote.pull_runs([r2], lineage=True, local=local, overwrite=True)
    assert [p.name for p in overwritten] == [r1, r2]
    local.get(r1).verify()

    with pytest.raises(ValueError, match="Specify at least one"):
        list(remote.pull_runs(local=local))
    with pytest.raises(ValueError, match="No runs matched"):
        list(remote.pull_runs(tags=["missing"], local=local))
    with pytest.raises(FileNotFoundError, match="missing"):
        list(remote.pull_runs(["missing"], lineage=True, local=local))


@needs_restic
def test_unfinished_local_run_cannot_be_reused_or_replaced(
    repo: Path, tmp_path: Path
) -> None:
    local = LocalStore(repo)
    remote = ResticStore(tmp_path / "archive", local.project)
    producer = make_run(local, "producer", outputs={"mesh": b"data"})
    child = make_run(local, "child", inputs={"mesh": b"data"})
    remote.push(local.get(producer))
    remote.push(local.get(child))
    local.remove(child)

    pending = producer.rename(producer.with_suffix(".tmp"))
    with pytest.raises(ValueError, match="Unfinished"):
        remote.push(local.get("producer"))
    with pytest.raises(ValueError, match="Unfinished"):
        list(remote.pull_runs(["child"], lineage=True, local=local))
    with pytest.raises(ValueError, match="Unfinished"):
        remote.pull("producer", local, overwrite=True)
    assert pending.exists()
    assert not producer.exists()
    assert not child.exists()


def test_push_rejects_mismatched_project(
    repo: Path, saved: Path, tmp_path: Path
) -> None:
    remote = ResticStore(tmp_path / "restic-archive", "other-project")
    with pytest.raises(ValueError, match="does not match"):
        remote.push(LocalStore(repo).get(saved.name))


def test_push_checks_saved_artifacts_before_accessing_restic(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    local = LocalStore(repo)
    saved = make_run(local, "saved", outputs={"result": b"good"})
    (saved / "outputs/result").write_bytes(b"oops")
    remote = ResticStore(tmp_path / "archive", local.project)

    def unexpected_command(*_args: Any, **_kwargs: Any) -> None:
        pytest.fail("Invalid local records must never reach Restic")

    monkeypatch.setattr(remote, "_run", unexpected_command)
    with pytest.raises(ValueError, match="Artifact content mismatch"):
        remote.push(local.get(saved))


@needs_restic
def test_interrupted_push_cannot_replace_the_last_complete_snapshot(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    local = LocalStore(repo)
    record = local.get(make_run(local, "saved"))
    remote = ResticStore(tmp_path / "archive", local.project)
    first = remote.push(record)
    record.edit(name="new name")
    run = remote._run  # noqa: SLF001

    def interrupt(*args: str, **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        result = run(*args, **kwargs)
        if args[0] == "backup":
            message = "stopped after backup"
            raise InterruptedError(message)
        return result

    with monkeypatch.context() as patch:
        patch.setattr(remote, "_run", interrupt)
        with pytest.raises(InterruptedError, match="stopped after backup"):
            remote.push(record)

    remote.gc()
    assert remote.latest_snapshots()[0].snapshot_id == first
    assert remote.show(record.id)["name"] == "saved"
    assert remote.push(record) != first
    assert remote.show(record.id)["name"] == "new name"


@needs_restic
def test_restore_preserves_unrelated_concurrent_and_damaged_records(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    local = LocalStore(repo)
    directory = make_run(local, "saved", outputs={"result": b"archived"})
    remote = ResticStore(tmp_path / "archive", local.project)
    remote.push(local.get(directory))
    metadata = local.show(directory)
    write_yaml(directory / "run.yaml", {**metadata, "project": "unrelated"})
    with pytest.raises(ValueError, match="different run"):
        remote.pull("saved", local, overwrite=True)
    assert local.show(directory)["project"] == "unrelated"

    write_yaml(directory / "run.yaml", metadata)
    local.remove("saved")
    run = remote._run  # noqa: SLF001

    def interfere(*args: str, **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        result = run(*args, **kwargs)
        if args[0] == "restore":
            if not directory.exists():
                make_run(local, "saved", outputs={"result": b"concurrent"})
            else:
                staged = Path(args[args.index("--target") + 1])
                (staged / "outputs/result").write_bytes(b"damaged")
        return result

    monkeypatch.setattr(remote, "_run", interfere)
    with pytest.raises(FileExistsError):
        remote.pull("saved", local)
    with pytest.raises(ValueError, match="Artifact content mismatch"):
        remote.pull("saved", local, overwrite=True)
    assert (directory / "outputs/result").read_bytes() == b"concurrent"
    local.get("saved").verify()
    assert not list(directory.parent.glob(".cherries-pull-*"))


@needs_restic
@pytest.mark.parametrize(
    ("start_time", "date"),
    [
        ("2026-01-01T00:15:00+14:00", Path("2026/01/01")),
        ("2025-12-31T23:45:00-12:00", Path("2025/12/31")),
    ],
)
def test_round_trip_keeps_recorded_local_date_after_timezone_changes(
    repo: Path,
    saved: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    start_time: str,
    date: Path,
) -> None:
    local = LocalStore(repo)
    data = read_yaml(saved / "run.yaml")
    data["time"] = {"start": start_time, "end": start_time}
    write_yaml(saved / "run.yaml", data)
    original = local.runs_dir / date / saved.name
    original.parent.mkdir(parents=True, exist_ok=True)
    saved.rename(original)
    remote = ResticStore(tmp_path / "restic", local.project)
    try:
        with monkeypatch.context() as changed:
            changed.setenv("TZ", "Pacific/Honolulu")
            time.tzset()
            remote.push(local.get(saved.name))
            changed.setenv("TZ", "Pacific/Kiritimati")
            time.tzset()
            local.get(saved.name).remove()
            restored = remote.pull(saved.name, local)
            assert restored == original
            assert local.get(saved.name).metadata == data
            local.get(saved.name).verify()
    finally:
        time.tzset()


@needs_restic
def test_pull_rejects_ambiguous_local_id_before_restore(
    repo: Path, saved: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    local = LocalStore(repo)
    remote = ResticStore(tmp_path / "restic", local.project)
    remote.push(local.get(saved.name))

    duplicate = local.runs_dir / "2020/02/29" / saved.name
    shutil.copytree(saved, duplicate)
    data = read_yaml(duplicate / "run.yaml")
    data["time"] = {
        "start": "2020-02-29T00:00:00+00:00",
        "end": "2020-02-29T00:00:00+00:00",
    }
    write_yaml(duplicate / "run.yaml", data)

    original_run = remote._run  # noqa: SLF001

    def guarded(*args: str, **kwargs: Any) -> Any:
        if args and args[0] == "restore":
            pytest.fail("Ambiguous local ID must be rejected before restore")
        return original_run(*args, **kwargs)

    monkeypatch.setattr(remote, "_run", guarded)
    with pytest.raises(ValueError, match="Ambiguous run ID"):
        remote.pull(saved.name, local, overwrite=True)


def test_restic_store_command_builder_respects_password_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sources = ("RESTIC_PASSWORD", "RESTIC_PASSWORD_FILE", "RESTIC_PASSWORD_COMMAND")
    for var in sources:
        monkeypatch.delenv(var, raising=False)
    store = ResticStore(tmp_path / "archive", "study")
    base = ["restic", "-r", store.repository]
    assert store._command("snapshots") == [*base, "snapshots"]  # noqa: SLF001
    assert "--insecure-no-password" not in store._command("snapshots")  # noqa: SLF001

    key = tmp_path / "password file"
    protected = ResticStore(tmp_path / "archive", "study", password_file=key)
    assert protected._command("snapshots") == [  # noqa: SLF001
        *base,
        "--password-file",
        str(key),
        "snapshots",
    ]
    for var in sources:
        with monkeypatch.context() as patch:
            patch.setenv(var, "override")
            for remote in (store, protected):
                assert remote._command("snapshots") == [*base, "snapshots"]  # noqa: SLF001

    url_store = ResticStore("sftp:nas:/archive/cherries", "study")
    assert url_store.repository == "sftp:nas:/archive/cherries"

    colon_path = ResticStore(tmp_path / "2026:11" / "archive", "study")
    assert colon_path.repository == str((tmp_path / "2026:11" / "archive").resolve())
    monkeypatch.setenv("HOME", str(tmp_path))
    tilde_path = ResticStore("~/archive", "study")
    assert tilde_path.repository == str((tmp_path / "archive").resolve())
    assert colon_path.list_metadata(limit=0) == []
    assert colon_path.list_snapshots(limit=0) == []
    with pytest.raises(ValueError, match="non-negative"):
        colon_path.list_metadata(limit=-1)
    with pytest.raises(ValueError, match="non-negative"):
        colon_path.list_snapshots(limit=-1)

    with pytest.raises(ValueError, match="Invalid Restic project tag"):
        ResticStore(tmp_path / "archive", "bad,name")
    with pytest.raises(ValueError, match="must not be empty"):
        ResticStore("")


@needs_restic
def test_restic_fails_fast_without_password_and_list_snapshots_avoids_dump(
    repo: Path, saved: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    local = LocalStore(repo)
    remote = ResticStore(tmp_path / "archive", local.project)
    for var in ("RESTIC_PASSWORD", "RESTIC_PASSWORD_FILE", "RESTIC_PASSWORD_COMMAND"):
        monkeypatch.delenv(var, raising=False)
    with pytest.raises(RuntimeError, match="password"):
        remote.push(local.get(saved.name))
    assert not (tmp_path / "archive").exists()

    monkeypatch.setenv("RESTIC_PASSWORD", "secret")
    snap_id = remote.push(local.get(saved.name))
    calls: list[str] = []
    original_run = remote._run  # noqa: SLF001

    def traced(*args: str, **kwargs: Any) -> Any:
        calls.append(args[0])
        return original_run(*args, **kwargs)

    monkeypatch.setattr(remote, "_run", traced)
    (snap,) = remote.list_snapshots(limit=5)
    assert snap.snapshot_id == snap_id
    assert snap.short_id == snap_id[:8]
    assert snap.run_id == saved.name
    assert snap.project == local.project
    assert snap.files is not None
    assert snap.files > 0
    assert snap.size is not None
    assert snap.size > 0
    assert calls == ["snapshots"]


@needs_restic
def test_restic_yaml_cache_and_concurrent_no_lock_dump(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    local = LocalStore(repo)
    remote = ResticStore(tmp_path / "archive", local.project)
    mesh = b"mesh data"
    r1 = "00000000-0000-7000-8000-000000000001"
    r2 = "00000000-0000-7000-8000-000000000002"
    r3 = "00000000-0000-7000-8000-000000000003"
    make_run(local, r1, outputs={"mesh.vtu": mesh})
    make_run(local, r2, inputs={"mesh.vtu": mesh}, outputs={"out": b"ok"})
    make_run(local, r3, outputs={"unused": b"x"})
    for run_id in (r1, r2, r3):
        remote.push(local.get(run_id))

    calls: list[tuple[str, ...]] = []
    original_run = remote._run  # noqa: SLF001

    def traced(*args: str, **kwargs: Any) -> Any:
        calls.append(args)
        return original_run(*args, **kwargs)

    monkeypatch.setattr(remote, "_run", traced)
    # Warm cache from push uses zero dump calls.
    assert [m["id"] for m in remote.lineage([r2])] == [r2, r1]
    assert not [c for c in calls if c[0] == "dump"]

    # Cold cache fetches concurrently with dump --no-lock and repopulates cache.
    calls.clear()
    cache_dir = remote._cache_dir()  # noqa: SLF001
    assert cache_dir.parent.parts[-3:] == ("liblaf", "cherries", "restic")
    shutil.rmtree(cache_dir)
    assert [m["id"] for m in remote.lineage([r2])] == [r2, r1]
    dump_calls = [c for c in calls if c[0] == "dump"]
    assert len(dump_calls) == 3
    assert all("--no-lock" in c for c in dump_calls)

    # Corrupt cache entry falls back cleanly to a single dump.
    calls.clear()
    cache_files = sorted(remote._cache_dir().glob("*.yaml"))  # noqa: SLF001
    assert len(cache_files) == 3
    cache_files[0].write_text("not: [valid", encoding="utf-8")
    assert [m["id"] for m in remote.lineage([r2])] == [r2, r1]
    assert len([c for c in calls if c[0] == "dump"]) == 1

    # Removing a run evicts its cached YAML.
    remote.remove(r3)
    assert len(list(remote._cache_dir().glob("*.yaml"))) == 2  # noqa: SLF001


def test_latest_snapshots_orders_rfc3339_timestamps_across_offsets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = ResticStore(tmp_path / "archive", "study")
    payload = [
        {
            "id": "older-offset",
            "time": "2026-11-22T10:00:00+02:00",  # 08:00:00Z
            "tags": ["cherries", "project:study", "run:r1"],
        },
        {
            "id": "newer-z",
            "time": "2026-11-22T09:00:00Z",  # 09:00:00Z
            "tags": ["cherries", "project:study", "run:r1"],
        },
        {
            "id": "exact-second",
            "time": "2026-11-22T09:00:00Z",
            "tags": ["cherries", "project:study", "run:r2"],
        },
        {
            "id": "half-second-later",
            "time": "2026-11-22T09:00:00.5Z",
            "tags": ["cherries", "project:study", "run:r2"],
        },
    ]
    monkeypatch.setattr(
        store,
        "_run",
        lambda *_args, **_kwargs: subprocess.CompletedProcess(
            ["restic"], 0, stdout=json.dumps(payload).encode("utf-8"), stderr=b""
        ),
    )
    by_run = {snap.run_id: snap.snapshot_id for snap in store.latest_snapshots()}
    assert by_run == {"r1": "newer-z", "r2": "half-second-later"}


def test_remote_rejects_unfinished_and_breaks_timestamp_ties_deterministically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = ResticStore(tmp_path / "archive", "study")
    for status in (RunStatus.RUNNING, RunStatus.FAILED):
        with pytest.raises(ValueError, match="only available for local"):
            store.list_metadata(status=status)
    bad_status: Any = "INVALID"
    with pytest.raises(ValueError, match="Invalid status filter"):
        store.list_metadata(status=bad_status)

    tied = [
        {
            "id": "bbbb",
            "time": "2026-11-22T09:00:00Z",
            "tags": ["cherries", "project:study", "run:r1"],
        },
        {
            "id": "aaaa",
            "time": "2026-11-22T09:00:00Z",
            "tags": ["cherries", "project:study", "run:r1"],
        },
    ]
    for order in (tied, list(reversed(tied))):
        monkeypatch.setattr(
            store,
            "_run",
            lambda *_args, payload=order, **_kwargs: subprocess.CompletedProcess(
                ["restic"], 0, stdout=json.dumps(payload).encode("utf-8"), stderr=b""
            ),
        )
        assert store.latest_snapshots()[0].snapshot_id == "bbbb"


@needs_restic
def test_pull_rejects_broken_symlink_conflict_without_overwrite(
    repo: Path, saved: Path, tmp_path: Path
) -> None:
    local = LocalStore(repo)
    remote = ResticStore(tmp_path / "restic", repo.name)
    remote.push(local.get(saved.name))
    local.get(saved.name).remove()

    saved.parent.mkdir(parents=True, exist_ok=True)
    saved.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(FileExistsError):
        remote.pull(saved.name, local, overwrite=True)
    assert saved.is_symlink()
    saved.unlink()
    saved.symlink_to(tmp_path / "dangling-target")
    with pytest.raises(FileExistsError):
        remote.pull(saved.name, local)
    restored = remote.pull(saved.name, local, overwrite=True)
    assert restored == saved
    assert not restored.is_symlink()
    local.get(saved.name).verify()


@needs_restic
def test_pull_runs_lineage_reuses_verified_seed_and_preserves_local_reports(
    repo: Path, tmp_path: Path
) -> None:
    local = LocalStore(repo)
    remote = ResticStore(tmp_path / "restic-preflight", local.project)
    shared = b"shared-mesh"
    r1 = "00000000-0000-7000-8000-000000000101"
    r2 = "00000000-0000-7000-8000-000000000102"
    make_run(local, r1, outputs={"mesh.vtu": shared})
    make_run(
        local,
        r2,
        tags=["reviewed"],
        inputs={"mesh.vtu": shared},
        outputs={"out.txt": b"done"},
    )
    remote.push(local.get(r1))
    remote.push(local.get(r2))

    # Delete ancestor r1 locally while adding a local-only report to r2.
    local.get(r1).remove()
    report = tmp_path / "README.md"
    report.write_text("# Local notes\n")
    local.get(r2).add(report, "README.md")

    # Non-lineage pull still treats an existing target as a conflict.
    with pytest.raises(FileExistsError):
        list(remote.pull_runs(tags=["reviewed"], local=local, lineage=False))
    with pytest.raises(ValueError, match="No runs matched"):
        list(remote.pull_runs([r2], tags=["missing"], local=local, lineage=True))

    # Lineage pull reuses verified r2 (preserving its report) and restores only r1.
    restored = list(remote.pull_runs([r2], local=local, lineage=True, overwrite=False))
    assert [path.name for path in restored] == [r1]
    assert (local.get(r2).dir / "README.md").read_text() == "# Local notes\n"
    assert sorted(r.id for r in local.runs()) == [r1, r2]

    # A second lineage pull with everything present is a verified no-op.
    assert list(remote.pull_runs([r2], local=local, lineage=True)) == []

    # A damaged local seed stops before restoring missing ancestors.
    local.get(r1).remove()
    (local.get(r2).dir / "outputs/out.txt").write_bytes(b"corrupt")
    with pytest.raises(ValueError, match="Artifact content mismatch"):
        list(remote.pull_runs([r2], local=local, lineage=True, overwrite=False))
    assert local.find(r1) is None
