# Copyright (c) 2026 liblaf
"""Local storage, manifest verification, daily layout, and artifact-lineage pruning."""

from __future__ import annotations

import errno
import fcntl
import re
import shutil
from pathlib import Path
from typing import Any

import pytest

from liblaf.cherries import _io
from liblaf.cherries._io import copy, write_yaml
from liblaf.cherries._storage import LocalStore, matches_filters, resolve_lineage

from .conftest import execute, make_run


def test_local_edit_add_and_verify(repo: Path, saved: Path, tmp_path: Path) -> None:
    local = LocalStore(repo)
    run = local.get(saved.name)
    times = dict(run.metadata["time"])
    run.edit(
        name="checked",
        description="verified",
        add_tags=["selected"],
        extras={"n": 1},
    )
    assert run.metadata["time"] == times
    assert run.metadata["name"] == "checked"
    assert run.metadata["description"] == "verified"
    assert "selected" in run.metadata["tags"]
    assert run.metadata["extras"] == {"n": 1}

    run.edit(unset_extras=["n"])
    assert run.metadata["extras"] == {}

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
    ("name", "entry"),
    [
        ("../escape", {"sha256": "a" * 64, "size": 1}),
        ("/absolute", {"sha256": "a" * 64, "size": 1}),
        ("nested//file", {"sha256": "a" * 64, "size": 1}),
        ("file", {"sha256": "A" * 64, "size": 1}),
        ("file", {"sha256": "a" * 64, "size": -1}),
        ("file", {"sha256": "a" * 64, "size": True}),
        ("file", {"sha256": "a" * 64, "size": 1, "extra": 2}),
    ],
)
def test_corrupt_manifest_fails_verify(
    repo: Path, saved: Path, name: str, entry: dict[str, Any]
) -> None:
    record = LocalStore(repo).get(saved.name)
    data = record.metadata
    data["artifacts"]["outputs"] = {name: entry}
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
    for name in ("stdout.log", "stderr.log", "root.log"):
        log_path = saved / "logs" / name
        content = log_path.read_bytes()
        log_path.unlink()
        with pytest.raises(ValueError, match=rf"Missing logs/{re.escape(name)}"):
            record.verify()
        log_path.write_bytes(content)

    data = record.metadata
    data["time"]["start"] = "1999-12-31T23:59:59-12:00"
    write_yaml(saved / "run.yaml", data)
    original_open = Path.open

    def no_payload_open(path: Path, *args: Any, **kwargs: Any) -> Any:
        assert not any(saved / role in path.parents for role in ("inputs", "outputs"))
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", no_payload_open)
    with pytest.raises(ValueError, match=r"time\.start"):
        record.verify()


def test_remove_prunes_only_empty_dates_and_stops_at_cherries_root(repo: Path) -> None:
    store = LocalStore(repo)
    first = make_run(store, "first", start_time="2026-01-01T00:00:00+00:00")
    same_day = make_run(store, "same-day", start_time="2026-01-01T01:00:00+00:00")
    next_day = make_run(store, "next-day", start_time="2026-01-02T00:00:00+00:00")
    next_month = make_run(store, "next-month", start_time="2026-02-01T00:00:00+00:00")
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


def test_local_operations_stay_in_the_selected_store(
    repo: Path, tmp_path: Path
) -> None:
    local = LocalStore(repo)
    saved = make_run(local, "saved", outputs={"result": b"original"})
    other = tmp_path / "other-project"
    shutil.copytree(saved, other)
    with pytest.raises(ValueError, match="outside"):
        local.get(other)
    link = saved.parent / "linked"
    link.symlink_to(other, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        local.get("linked")
    link.unlink()

    # Even a nested destination in an existing report tree must stay editable.
    (saved / "assets").mkdir()
    (saved / "assets/plots").symlink_to("../outputs")
    attachment = tmp_path / "attachment"
    (attachment / "plots").mkdir(parents=True)
    (attachment / "plots/result").write_text("replacement")
    run = local.get(saved)
    with pytest.raises(ValueError, match="symlink"):
        run.add(attachment / "plots/result", "assets/plots/result")
    assert (saved / "outputs/result").read_bytes() == b"original"

    (saved / "assets/tree").mkdir()
    (saved / "assets/tree/plots").symlink_to("../../outputs")
    with pytest.raises(ValueError, match="symlink"):
        run.add(attachment, "assets/tree")
    assert (saved / "outputs/result").read_bytes() == b"original"


def test_prune_validates_all_records_before_deleting_any(repo: Path) -> None:
    local = LocalStore(repo)
    producer = make_run(local, "producer", outputs={"mesh": b"abc"})
    consumer = make_run(local, "consumer", inputs={"mesh": b"abc"}, tags=["keep"])
    unused = make_run(local, "unused")
    data = local.show(consumer)
    data["artifacts"]["inputs"]["mesh"]["size"] = -1
    write_yaml(consumer / "run.yaml", data)

    with pytest.raises(ValueError, match="size"):
        local.prune(tags=["keep"])
    assert producer.exists()
    assert unused.exists()

    data["artifacts"]["inputs"]["mesh"]["size"] = 3
    data["id"] = "different-id"
    write_yaml(consumer / "run.yaml", data)
    with pytest.raises(ValueError, match="Run ID mismatch"):
        local.prune(tags=["keep"])
    assert producer.exists()
    assert unused.exists()


def test_prune_rejects_incomplete_or_ambiguous_metadata(repo: Path) -> None:
    store = LocalStore(repo)
    producer = make_run(store, "producer", outputs={"mesh": b"abc"})
    consumer = make_run(store, "consumer", inputs={"mesh": b"abc"}, tags=["keep"])
    manifest = consumer / "run.yaml"
    # A last-key-wins parser would lose the input and prune its producer.
    original = manifest.read_text()
    manifest.write_text(original + "  inputs: {}\n")
    with pytest.raises(ValueError, match="Duplicate YAML key"):
        store.prune(tags=["keep"])
    assert producer.exists()

    manifest.write_text("run-id: consumer\nproject-id: experiment\n")
    with pytest.raises(ValueError, match=r"legacy run\.yaml"):
        store.prune(["producer"])
    assert manifest.exists()


def test_prune_stops_on_an_unreadable_partition(repo: Path) -> None:
    store = LocalStore(repo)
    make_run(store, "keep", tags=["keep"])
    producer = make_run(store, "producer", outputs={"mesh": b"abc"})
    hidden = make_run(
        store,
        "hidden",
        start_time="2026-01-01T00:00:00+00:00",
        inputs={"mesh": b"abc"},
        tags=["keep"],
    )
    hidden.parent.chmod(0)
    try:
        if hidden.exists():
            pytest.skip("Process can read a mode 000 directory")
        with pytest.raises(PermissionError):
            store.prune(tags=["keep"])
    finally:
        hidden.parent.chmod(0o755)
    assert producer.exists()


def test_explicit_project_limits_queries_archiving_and_cleanup(repo: Path) -> None:
    primary = LocalStore(repo, "primary")
    other = LocalStore(repo, "other")
    make_run(primary, "selected", tags=["keep"])
    make_run(primary, "unused")
    protected = make_run(other, "protected")
    pending = make_run(other, "active", unfinished=True)

    assert {data["id"] for data in primary.list_metadata()} == {"selected", "unused"}
    assert {r.id for r in primary.select_runs(all_runs=True)} == {"selected", "unused"}
    with pytest.raises(ValueError, match="project"):
        primary.remove(protected)
    assert primary.prune(tags=["keep"]) == {
        "keep": ["selected"],
        "remove": ["unused"],
    }
    assert primary.gc() == []
    assert protected.exists()
    assert pending.exists()
    assert other.gc(dry_run=True) == ["active.tmp"]
    assert pending.exists()
    assert other.gc() == ["active.tmp"]
    assert not pending.exists()
    assert {r.id for r in LocalStore(repo).runs()} == {"selected", "protected"}


def test_cleanup_skips_live_runs_but_gc_removes_abandoned_runs(repo: Path) -> None:
    local = LocalStore(repo)
    make_run(local, "keep")
    abandoned = make_run(local, "abandoned", unfinished=True)
    execute(
        repo,
        """from pathlib import Path
from liblaf import cherries
from liblaf.cherries._storage import LocalStore

store = LocalStore(Path(__file__).parent)
with cherries.start() as run:
    active = store.get(run.dir)
    try:
        active.remove()
    except BlockingIOError:
        pass
    else:
        raise AssertionError("Removed an active experiment")
    assert store.gc(dry_run=True) == ["abandoned.tmp"]
    assert store.gc(dry_run=False) == ["abandoned.tmp"]
    assert active.directory.exists()
""",
    )
    assert not abandoned.exists()
    assert not local.runs(unfinished=True)
    assert len(local.runs()) == 2


def test_lineage_and_prune_follow_artifact_chain_and_ignore_empty_files(
    repo: Path,
) -> None:
    store = LocalStore(repo)
    mesh = b"mesh bytes v1"
    sim = b"simulation bytes v1"
    report_data = b"final summary table"
    garbage = b"discarded branch bytes"

    make_run(store, "run-a", outputs={"mesh.vtu": mesh})
    make_run(store, "run-b", inputs={"mesh.vtu": mesh}, outputs={"sim.vtu": sim})
    make_run(
        store,
        "run-c",
        tags=["selected"],
        inputs={"sim.vtu": sim, "empty.txt": b""},
        outputs={"summary.csv": report_data},
    )
    make_run(store, "run-dead", outputs={"empty.txt": b"", "trash.vtu": garbage})
    pending = make_run(store, "run-wip", unfinished=True)

    assert [m["id"] for m in store.lineage(tags=["selected"])] == [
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

    assert store.gc(dry_run=True) == ["run-wip.tmp"]
    assert pending.exists()
    assert store.gc() == ["run-wip.tmp"]
    assert not pending.exists()
    assert sorted(r.id for r in store.runs()) == ["run-a", "run-b", "run-c"]


def test_select_runs_supports_all_tags_lineage_and_rejects_invalid_combos(
    repo: Path,
) -> None:
    store = LocalStore(repo)
    mesh = b"mesh"
    make_run(store, "run-a", outputs={"mesh.vtu": mesh})
    make_run(store, "run-b", tags=["selected"], inputs={"mesh.vtu": mesh})
    make_run(store, "run-c", outputs={"other.txt": b"other"})
    pending = make_run(store, "run-wip", unfinished=True)

    assert [r.id for r in store.select_runs(all_runs=True)] == [
        "run-a",
        "run-b",
        "run-c",
    ]
    assert [r.id for r in store.select_runs(tags=["selected"])] == ["run-b"]
    assert [r.id for r in store.select_runs(tags=["selected"], lineage=True)] == [
        "run-a",
        "run-b",
    ]
    assert [r.id for r in store.select_runs(["run-b"], lineage=True)] == [
        "run-a",
        "run-b",
    ]
    with pytest.raises(ValueError, match="Cannot combine --all"):
        store.select_runs(["run-a"], all_runs=True)
    with pytest.raises(ValueError, match="Specify at least one"):
        store.select_runs()
    with pytest.raises(ValueError, match="No runs matched"):
        store.select_runs(tags=["missing"])
    with pytest.raises(ValueError, match="Unfinished"):
        store.select_runs(["run-a", pending])
    with pytest.raises(ValueError, match="Unfinished"):
        store.select_runs([pending], lineage=True)
    with pytest.raises(ValueError, match="Unfinished"):
        store.lineage([pending])
    with pytest.raises(ValueError, match="Unfinished"):
        store.prune([pending])

    with pytest.raises(ValueError, match="Invalid run ID"):
        _io.validate_metadata({**store.get("run-a").metadata, "id": "../escape"})


def test_resolve_lineage_rejects_unknown_seed() -> None:
    with pytest.raises(FileNotFoundError, match="missing"):
        resolve_lineage({}, ["missing"])


def test_edit_and_add_reject_unfinished_runs_and_validate_before_copy(
    repo: Path, saved: Path, tmp_path: Path
) -> None:
    store = LocalStore(repo)
    pending = make_run(store, "wip", unfinished=True)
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
    run = local.get(saved.name)
    assert run.directory == saved
    assert run.dir == saved
    assert local.get(saved).directory == saved
    pending = make_run(
        local,
        "unfinished",
        start_time="2024-02-29T23:59:59+08:00",
        unfinished=True,
    )
    assert local.get("unfinished.tmp").directory == pending
    assert local.get(pending).directory == pending
    assert {run.directory for run in local.runs(unfinished=True)} == {pending}
    assert {run.directory for run in local.runs()} == {saved}

    duplicate = local.runs_dir / "2020/02/29" / saved.name
    shutil.copytree(saved, duplicate)
    data = local.show(duplicate)
    data["time"] = {
        "start": "2020-02-29T00:00:00+00:00",
        "end": "2020-02-29T00:00:00+00:00",
    }
    write_yaml(duplicate / "run.yaml", data)
    with pytest.raises(ValueError, match="Ambiguous run ID"):
        local.get(saved.name)

    with pytest.raises(FileNotFoundError):
        local.get(repo)


def test_local_list_metadata_filters_limits_and_rejects_corrupt_yaml(
    repo: Path, saved: Path
) -> None:
    local = LocalStore(repo)
    assert [m["id"] for m in local.list_metadata(tags=["baseline"])] == [saved.name]
    assert [m["id"] for m in local.list_metadata(search="initial")] == [saved.name]
    assert local.list_metadata(limit=0) == []
    with pytest.raises(ValueError, match="non-negative"):
        local.list_metadata(limit=-1)

    (saved / "run.yaml").write_text("", encoding="utf-8")
    with pytest.raises(TypeError, match="YAML mapping"):
        local.get(saved).verify()

    # RunMeta requires structured fields and rejects incomplete source objects.
    bad = local.get(make_run(local, "bad-meta", unfinished=True))
    data = bad.metadata
    del data["version"]
    write_yaml(bad.directory / "run.yaml", data)
    with pytest.raises(ValueError):  # noqa: PT011 - Pydantic ValidationError
        bad.verify()

    partial_source = local.get(make_run(local, "partial-source", unfinished=True))
    partial_data = partial_source.metadata
    partial_data["source"] = {"head": "a" * 40}
    write_yaml(partial_source.directory / "run.yaml", partial_data)
    with pytest.raises(ValueError):  # noqa: PT011 - Pydantic ValidationError
        partial_source.verify()

    bad_entry = local.get(make_run(local, "bad-entry", unfinished=True))
    for bad_path in (
        "../escape.py",
        "exp/2026/11/15/example/run.py",
        "exp/2026/11/15/example/src/diff.patch",
    ):
        bad_entry_data = bad_entry.metadata
        bad_entry_data["source"] = {
            "entry": bad_path,
            "base": "a" * 40,
            "head": "a" * 40,
        }
        write_yaml(bad_entry.directory / "run.yaml", bad_entry_data)
        with pytest.raises(ValueError, match="source entry"):
            bad_entry.verify()

    null_desc = local.get(make_run(local, "null-desc", unfinished=True))
    null_desc_data = {**null_desc.metadata, "description": None}
    write_yaml(null_desc.directory / "run.yaml", null_desc_data)
    with pytest.raises(ValueError, match="description must be a string or omitted"):
        null_desc.verify()

    # File/directory conflicting artifact names and list-shaped artifacts fail validation.
    conflict = local.get(make_run(local, "conflict-meta", unfinished=True))
    conflict_data = conflict.metadata
    conflict_data["artifacts"]["outputs"] = {
        "a": {"sha256": "0" * 64, "size": 0},
        "a/b": {"sha256": "0" * 64, "size": 0},
    }
    write_yaml(conflict.directory / "run.yaml", conflict_data)
    with pytest.raises(ValueError, match="conflict"):
        conflict.verify()
    conflict_data["artifacts"]["outputs"] = []
    write_yaml(conflict.directory / "run.yaml", conflict_data)
    with pytest.raises(ValueError):  # noqa: PT011 - Pydantic ValidationError
        conflict.verify()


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
        "name": "run",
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
    assert keys.index("description") == keys.index("name") + 1
    assert keys[-1] == "artifacts"

    with pytest.raises(ValueError, match="both description and clear_description"):
        run.edit(description="x", clear_description=True)
    with pytest.raises(TypeError, match="add_tags"):
        run.edit(add_tags="selected")
    with pytest.raises(TypeError, match="unset_extras"):
        run.edit(unset_extras="key")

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

    # Unexpected files in src/ and invalid diff.patch fail verify.
    (saved / "src/extra.py").write_text("extra\n")
    with pytest.raises(ValueError, match="Unexpected files"):
        run.verify()
    (saved / "src/extra.py").unlink()

    (saved / "src/diff.patch").unlink(missing_ok=True)
    (saved / "src/diff.patch").mkdir()
    with pytest.raises(ValueError, match=r"diff\.patch"):
        run.verify()


def test_store_gc_corrupt_tmp_get_normalization_show_validation_and_add_str(
    repo: Path, saved: Path, tmp_path: Path
) -> None:
    local = LocalStore(repo)

    # get() handles normalized '..' paths and symlinked ancestors above runs_dir.
    dotted = saved.parent / ".." / saved.parent.name / saved.name
    assert local.get(dotted).directory == saved
    alias_repo = tmp_path / "repo-link"
    alias_repo.symlink_to(repo, target_is_directory=True)
    linked_run = alias_repo / saved.relative_to(repo)
    assert local.get(linked_run).directory == saved

    # Run.add() accepts str paths and rejects empty source directories.
    note = tmp_path / "note.txt"
    note.write_text("hello")
    local.get(saved.name).add(str(note), "reports/note.txt")
    assert (saved / "reports/note.txt").read_text() == "hello"
    empty_dir = tmp_path / "empty-dir"
    (empty_dir / "nested").mkdir(parents=True)
    with pytest.raises(ValueError, match="contains no files"):
        local.get(saved.name).add(empty_dir, "assets/empty")

    # LocalStore.gc() removes corrupt/missing-run.yaml .tmp dirs when unfiltered.
    broken_tmp = local.runs_dir / "2026/11/15/broken-orphan.tmp"
    broken_tmp.mkdir(parents=True)
    (broken_tmp / "run.yaml").write_text("not: [valid", encoding="utf-8")
    assert local.gc(dry_run=True) == ["broken-orphan.tmp"]
    assert broken_tmp.exists()
    assert local.gc() == ["broken-orphan.tmp"]
    assert not broken_tmp.exists()

    # LocalStore.show() and list_metadata() validate run.yaml schema.
    bad = make_run(local, "schema-bad", outputs={"x": b"1"})
    data = local.get(bad.name).metadata
    del data["version"]
    write_yaml(bad / "run.yaml", data)
    with pytest.raises(ValueError):  # noqa: PT011 - Pydantic ValidationError
        local.show(bad.name)
    with pytest.raises(ValueError):  # noqa: PT011 - Pydantic ValidationError
        local.list_metadata()
