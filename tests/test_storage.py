# Copyright (c) 2026 liblaf
"""Local storage, manifest verification, daily layout, and artifact-lineage pruning."""

from __future__ import annotations

import errno
import fcntl
import hashlib
import shutil
import uuid
from pathlib import Path
from typing import Any

import pytest

from liblaf.cherries import _io
from liblaf.cherries._io import copy, run_relative_path, uuid7, write_yaml
from liblaf.cherries._storage import LocalStore, matches_filters, resolve_lineage


def _make_run(
    store: LocalStore,
    run_id: str,
    *,
    start_time: str = "2026-11-15 08:00:00+08:00",
    tags: list[str] | None = None,
    inputs: dict[str, bytes] | None = None,
    outputs: dict[str, bytes] | None = None,
    unfinished: bool = False,
) -> Path:
    suffix = ".tmp" if unfinished else ""
    directory = store.runs_dir / run_relative_path(run_id + suffix, start_time)
    (directory / "src").mkdir(parents=True)
    (directory / "src/10-run.py").write_text("pass\n")
    (directory / "run.log").write_text("ok\n")
    artifacts: dict[str, list[dict[str, Any]]] = {
        "inputs": [],
        "outputs": [],
    }
    for role, files in (
        ("inputs", inputs or {}),
        ("outputs", outputs or {}),
    ):
        for name, payload in sorted(files.items()):
            target = directory / role / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(payload)
            artifacts[role].append(
                {
                    "name": name,
                    "sha256": hashlib.sha256(payload).hexdigest(),
                    "size": len(payload),
                }
            )
    write_yaml(
        directory / "run.yaml",
        {
            "project-id": store.project_id,
            "run-id": run_id,
            "run-name": run_id,
            "start-time": start_time,
            "end-time": None if unfinished else start_time,
            "tags": list(tags or []),
            "params": {},
            "base-commit": None if unfinished else "a" * 40,
            "head-commit": None if unfinished else "a" * 40,
            "metadata": {},
            "artifacts": artifacts,
        },
    )
    return directory


def test_local_edit_add_and_verify(repo: Path, saved: Path, tmp_path: Path) -> None:
    local = LocalStore(repo)
    run = local.get(saved.name)
    times = {key: run.metadata[key] for key in ("start-time", "end-time")}
    run.edit(
        name="checked",
        description="verified",
        add_tags=["selected"],
        metadata={"n": 1},
    )
    assert {key: run.metadata[key] for key in times} == times
    assert run.metadata["run-name"] == "checked"
    assert run.metadata["description"] == "verified"
    assert "selected" in run.metadata["tags"]

    attachment = tmp_path / "attachment"
    (attachment / "nested/empty").mkdir(parents=True)
    (attachment / "nested/file.txt").write_text("attachment")
    (attachment / "nested/a.lfs").write_bytes(b"literal suffix")
    (attachment / "nested/zero").write_bytes(b"")
    run.add(attachment, "assets/attachment")
    assert (run.directory / "assets/attachment/nested/file.txt").read_text() == (
        "attachment"
    )
    assert (run.directory / "assets/attachment/nested/a.lfs").read_bytes() == (
        b"literal suffix"
    )
    assert (run.directory / "assets/attachment/nested/zero").read_bytes() == b""
    assert not (run.directory / "assets/attachment/nested/empty").exists()

    # Extra freeform notes in the run directory are allowed.
    (run.directory / "notes.txt").write_text("freeform note\n")

    for forbidden in ("outputs/result.txt", "figs/loss.png"):
        with pytest.raises(ValueError, match="fixed"):
            run.add(attachment / "nested/file.txt", forbidden)
    run.verify()


@pytest.mark.parametrize(
    "entry",
    [
        {"name": "../escape", "sha256": "a" * 64, "size": 1},
        {"name": "/absolute", "sha256": "a" * 64, "size": 1},
        {"name": "nested//file", "sha256": "a" * 64, "size": 1},
        {"name": "file", "sha256": "A" * 64, "size": 1},
        {"name": "file", "sha256": "a" * 64, "size": -1},
        {"name": "file", "sha256": "a" * 64, "size": True},
        {"name": "file", "sha256": "a" * 64, "size": 1, "extra": 2},
    ],
)
def test_corrupt_manifest_fails_verify(
    repo: Path, saved: Path, entry: dict[str, Any]
) -> None:
    record = LocalStore(repo).get(saved.name)
    data = record.metadata
    data["artifacts"]["outputs"] = [entry]
    write_yaml(record.directory / "run.yaml", data)
    with pytest.raises(ValueError):  # noqa: PT011 - Pydantic ValidationError
        record.verify()


@pytest.mark.parametrize("change", ["missing", "changed", "unlisted", "role-file"])
def test_verify_checks_local_manifest_against_real_files(
    repo: Path, saved: Path, change: str
) -> None:
    if change == "missing":
        (saved / "outputs/result.txt").unlink()
    elif change == "changed":
        (saved / "outputs/result.txt").write_text("changed")
    elif change == "unlisted":
        (saved / "outputs/unlisted").write_text("not registered")
    else:
        shutil.rmtree(saved / "outputs")
        (saved / "outputs").write_text("not a role directory")
    with pytest.raises(ValueError, match=r"artifact|Artifact"):
        LocalStore(repo).get(saved.name).verify()


def test_verify_checks_log_and_date_mismatch_before_payloads(
    repo: Path, saved: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = LocalStore(repo).get(saved.name)
    (saved / "run.log").unlink()
    with pytest.raises(ValueError, match=r"Missing run\.log"):
        record.verify()
    (saved / "run.log").write_text("ok\n")

    data = record.metadata
    data["start-time"] = "1999-12-31 23:59:59-12:00"
    write_yaml(saved / "run.yaml", data)
    original_open = Path.open

    def no_payload_open(path: Path, *args: Any, **kwargs: Any) -> Any:
        assert not any(saved / role in path.parents for role in ("inputs", "outputs"))
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", no_payload_open)
    with pytest.raises(ValueError, match="start-time"):
        record.verify()


def test_remove_prunes_only_empty_dates_and_stops_at_cherries_root(repo: Path) -> None:
    store = LocalStore(repo)
    first = _make_run(store, "first", start_time="2026-01-01 00:00:00+00:00")
    same_day = _make_run(store, "same-day", start_time="2026-01-01 01:00:00+00:00")
    next_day = _make_run(store, "next-day", start_time="2026-01-02 00:00:00+00:00")
    next_month = _make_run(store, "next-month", start_time="2026-02-01 00:00:00+00:00")
    unrelated = store.root / "notes.txt"
    unrelated.write_text("keep")

    store.get(first).remove()
    assert same_day.is_dir()
    store.get(same_day).remove()
    assert not first.parent.exists()
    assert next_day.is_dir()
    store.get(next_day).remove()
    assert not (store.runs_dir / "2026/01").exists()
    assert next_month.is_dir()
    unrelated.unlink()
    store.get(next_month).remove()
    assert not store.runs_dir.exists()
    assert store.root.is_dir()


def test_lineage_and_prune_follow_artifact_chain_and_ignore_empty_files(
    repo: Path,
) -> None:
    store = LocalStore(repo)
    mesh = b"mesh bytes v1"
    sim = b"simulation bytes v1"
    report_data = b"final summary table"
    garbage = b"discarded branch bytes"

    _make_run(store, "run-a", outputs={"mesh.vtu": mesh})
    _make_run(store, "run-b", inputs={"mesh.vtu": mesh}, outputs={"sim.vtu": sim})
    _make_run(
        store,
        "run-c",
        tags=["selected"],
        inputs={"sim.vtu": sim, "empty.txt": b""},
        outputs={"summary.csv": report_data},
    )
    _make_run(store, "run-dead", outputs={"empty.txt": b"", "trash.vtu": garbage})
    pending = _make_run(store, "run-wip", unfinished=True)

    assert [m["run-id"] for m in store.lineage(tags=["selected"])] == [
        "run-c",
        "run-b",
        "run-a",
    ]
    assert store.lineage(tags=["nonexistent"]) == []
    with pytest.raises(ValueError, match="No runs matched"):
        store.prune(tags=["nonexistent"])
    assert store.find("run-dead") is not None

    dry = store.prune(tags=["selected"], dry_run=True)
    assert dry == {"keep": ["run-c", "run-b", "run-a"], "remove": ["run-dead"]}
    assert store.find("run-dead") is not None
    assert pending.exists()

    assert store.prune(tags=["selected"]) == dry
    assert store.find("run-dead") is None
    assert sorted(r.id for r in store.runs()) == ["run-a", "run-b", "run-c"]
    assert pending.exists()

    assert store.prune(tags=["selected"], unfinished=True) == {
        "keep": ["run-c", "run-b", "run-a"],
        "remove": ["run-wip.tmp"],
    }
    assert not pending.exists()


def test_resolve_lineage_rejects_unknown_seed() -> None:
    with pytest.raises(FileNotFoundError, match="missing"):
        resolve_lineage({}, ["missing"])


def test_edit_and_add_reject_unfinished_runs_and_validate_before_copy(
    repo: Path, saved: Path, tmp_path: Path
) -> None:
    store = LocalStore(repo)
    pending = _make_run(store, "wip", unfinished=True)
    asset = tmp_path / "plot.png"
    asset.write_bytes(b"img")
    with pytest.raises(ValueError, match="unfinished"):
        store.get(pending).edit(description="nope")
    with pytest.raises(ValueError, match="unfinished"):
        store.get(pending).add(asset, "assets/plot.png")
    assert not (pending / "assets/plot.png").exists()

    # Bare directory targets and directory reports fail cleanly.
    run = store.get(saved.name)
    for bad_target in ("figs", "figs/plot.png", "assets", "reports"):
        with pytest.raises(ValueError, match="invalid"):
            run.add(asset, bad_target)
    with pytest.raises(ValueError, match="directory"):
        run.add(tmp_path, "README.md")


def test_local_get_supports_ids_unfinished_ids_paths_and_detects_ambiguity(
    repo: Path, saved: Path
) -> None:
    local = LocalStore(repo)
    assert local.get(saved.name).directory == saved
    assert local.get(saved).directory == saved
    pending = _make_run(
        local,
        "unfinished",
        start_time="2024-02-29 23:59:59+08:00",
        unfinished=True,
    )
    assert local.get("unfinished.tmp").directory == pending
    assert local.get(pending).directory == pending
    assert {run.directory for run in local.runs(unfinished=True)} == {pending}
    assert {run.directory for run in local.runs()} == {saved}

    duplicate = local.runs_dir / "2020/02/29" / saved.name
    shutil.copytree(saved, duplicate)
    data = local.show(duplicate)
    data.update(
        {
            "start-time": "2020-02-29 00:00:00+00:00",
            "end-time": "2020-02-29 00:00:00+00:00",
        }
    )
    write_yaml(duplicate / "run.yaml", data)
    with pytest.raises(ValueError, match="Ambiguous run ID"):
        local.get(saved.name)

    with pytest.raises(FileNotFoundError):
        local.get(repo)


def test_local_list_metadata_filters_limits_and_rejects_corrupt_yaml(
    repo: Path, saved: Path
) -> None:
    local = LocalStore(repo)
    assert [m["run-id"] for m in local.list_metadata(tags=["baseline"])] == [saved.name]
    assert [m["run-id"] for m in local.list_metadata(search="initial")] == [saved.name]
    assert local.list_metadata(limit=0) == []
    with pytest.raises(ValueError, match="non-negative"):
        local.list_metadata(limit=-1)

    (saved / "run.yaml").write_text("", encoding="utf-8")
    with pytest.raises(TypeError, match="YAML mapping"):
        local.get(saved).verify()

    # RunMeta requires canonical hyphenated keys and explicit base/head commit fields.
    bad = local.get(_make_run(local, "bad-meta", unfinished=True))
    data = bad.metadata
    del data["head-commit"]
    write_yaml(bad.directory / "run.yaml", data)
    with pytest.raises(ValueError):  # noqa: PT011 - Pydantic ValidationError
        bad.verify()

    half_set = local.get(_make_run(local, "half-commit", unfinished=True))
    half_data = half_set.metadata
    half_data["head-commit"] = "a" * 40
    write_yaml(half_set.directory / "run.yaml", half_data)
    with pytest.raises(ValueError, match="both be set or both be null"):
        half_set.verify()

    null_desc = local.get(_make_run(local, "null-desc", unfinished=True))
    null_desc_data = {**null_desc.metadata, "description": None}
    write_yaml(null_desc.directory / "run.yaml", null_desc_data)
    with pytest.raises(ValueError, match="description must be a string or omitted"):
        null_desc.verify()

    # Duplicate and file/directory conflicting artifact names fail validation.
    conflict = local.get(_make_run(local, "conflict-meta", unfinished=True))
    conflict_data = conflict.metadata
    conflict_data["artifacts"]["outputs"] = [
        {"name": "a", "sha256": "0" * 64, "size": 0},
        {"name": "a/b", "sha256": "0" * 64, "size": 0},
    ]
    write_yaml(conflict.directory / "run.yaml", conflict_data)
    with pytest.raises(ValueError, match="conflict"):
        conflict.verify()
    conflict_data["artifacts"]["outputs"] = [
        {"name": "a", "sha256": "0" * 64, "size": 0},
        {"name": "a", "sha256": "0" * 64, "size": 0},
    ]
    write_yaml(conflict.directory / "run.yaml", conflict_data)
    with pytest.raises(ValueError, match="Duplicate"):
        conflict.verify()


def test_uuid7_is_monotonic_and_rfc9562_valid_across_carries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_io, "_last_ms", 1_700_000_000_000)
    monkeypatch.setattr(_io, "_last_rand", (1 << 74) - 2)
    monkeypatch.setattr(_io.time, "time_ns", lambda: 1_700_000_000_000 * 1_000_000)
    ids = [uuid7() for _ in range(4)]
    assert ids == sorted(ids)
    assert len(set(ids)) == 4
    for raw in ids:
        parsed = uuid.UUID(raw)
        assert parsed.version == 7
        assert parsed.variant == uuid.RFC_4122


def test_copy_falls_back_from_reflink_and_fails_fast_on_missing_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "src.bin"
    source.write_bytes(b"payload")
    destination = tmp_path / "nested/dst.bin"

    def unsupported(*_args: Any, **_kwargs: Any) -> int:
        raise OSError(errno.EOPNOTSUPP, "reflink unsupported")

    monkeypatch.setattr(fcntl, "ioctl", unsupported)
    copy(source, destination)
    assert destination.read_bytes() == b"payload"

    missing_dst = tmp_path / "never-created/file.bin"
    with pytest.raises(FileNotFoundError):
        copy(tmp_path / "missing.bin", missing_dst)
    assert not missing_dst.parent.exists()


def test_matches_filters_uses_strict_json_equality_for_booleans() -> None:
    metadata = {
        "run-name": "run",
        "tags": ["a"],
        "params": {
            "flag": True,
            "off": False,
            "count": 1,
            "zero": 0,
            "nested": {"flag": True, "items": [1, False]},
        },
    }
    assert matches_filters(metadata, params=[("flag", True), ("count", 1.0)])
    assert not matches_filters(metadata, params=[("flag", 1)])
    assert not matches_filters(metadata, params=[("off", 0)])
    assert not matches_filters(metadata, params=[("count", True)])
    assert not matches_filters(metadata, params=[("zero", False)])
    assert matches_filters(
        metadata, params=[("nested", {"flag": True, "items": [1.0, False]})]
    )
    assert not matches_filters(
        metadata, params=[("nested", {"flag": 1, "items": [1, 0]})]
    )


def test_edit_order_add_edge_cases_and_verify_symlink_rejection(
    repo: Path, saved: Path, tmp_path: Path
) -> None:
    local = LocalStore(repo)
    run = local.get(saved.name)

    run.edit(clear_description=True)
    assert "description" not in run.metadata
    run.edit(description="restored")
    keys = list(run.metadata)
    assert keys.index("description") == keys.index("run-name") + 1
    assert keys[-1] == "artifacts"

    with pytest.raises(ValueError, match="both description and clear_description"):
        run.edit(description="x", clear_description=True)
    with pytest.raises(TypeError, match="add_tags"):
        run.edit(add_tags="selected")

    # Missing source, file/dir replacement, self-nesting, and symlinked subdir copy.
    with pytest.raises(FileNotFoundError):
        run.add(tmp_path / "missing.png", "assets/sub/missing.png")
    assert not (saved / "assets/sub").exists()
    plot = tmp_path / "plot.png"
    plot.write_bytes(b"img")
    run.add(plot, "assets/loss.png")
    other_dir = tmp_path / "other-dir"
    other_dir.mkdir()
    with pytest.raises(ValueError, match="replace existing file"):
        run.add(other_dir, "assets/loss.png")
    with pytest.raises(ValueError, match="invalid"):
        run.add(tmp_path / "missing.png", "assets/a\\b.png")

    linked_target = tmp_path / "linked-assets"
    linked_target.mkdir()
    (linked_target / "plot.png").write_bytes(b"linked")
    wrapper = tmp_path / "wrapper"
    wrapper.mkdir()
    (wrapper / "sub").symlink_to(linked_target, target_is_directory=True)
    run.add(wrapper, "assets/from-link")
    assert (saved / "assets/from-link/sub/plot.png").read_bytes() == b"linked"
    assert not (saved / "assets/from-link/sub").is_symlink()
    run.verify()

    with pytest.raises(ValueError, match="into itself"):
        run.add(saved / "assets", "assets/nested")

    # Symlinks inside local artifacts and invalid diff.patch fail verify.
    (saved / "outputs/link.txt").symlink_to(saved / "outputs/result.txt")
    with pytest.raises(ValueError, match="Symlink"):
        run.verify()
    (saved / "outputs/link.txt").unlink()

    (saved / "src/diff.patch").unlink(missing_ok=True)
    (saved / "src/diff.patch").mkdir()
    with pytest.raises(ValueError, match=r"diff\.patch"):
        run.verify()
