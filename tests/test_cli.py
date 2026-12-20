# Copyright (c) 2026 liblaf
"""Command boundary behavior for the record-management CLI."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from liblaf import cherries
from liblaf.cherries import _cli, _git, _restic, _storage
from liblaf.cherries._io import lock_run

from .conftest import execute, git, make_run, needs_restic


def _record(number: int, **changes: object) -> SimpleNamespace:
    metadata = {
        "id": f"00000000-0000-7000-8000-{number:012d}",
        "version": "9.0.0",
        "project": "study",
        "name": "mesh check",
        "description": "completed mesh roundtrip",
        "tags": ["checked", "mesh"],
        "extras": {},
        "time": {
            "start": "2026-11-15T08:00:00+08:00",
            "end": "2026-11-15T08:03:12+08:00",
        },
        "source": {
            "entry": "exp/2026/11/15/example/src/10-run.py",
            "base": "a" * 40,
            "head": "a" * 40,
        },
        "params": {"mesh": {"count": 42}, "optional": None},
        "artifacts": {"inputs": {}, "outputs": {}},
        **changes,
    }
    return SimpleNamespace(id=metadata["id"], metadata=metadata)


@pytest.fixture
def stores(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> SimpleNamespace:
    monkeypatch.delenv("CHERRIES_REMOTE", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.chdir(tmp_path)
    local = Mock(project="study")
    remote = Mock(project="study")
    local_class = Mock(return_value=local)
    remote_class = Mock(return_value=remote)
    monkeypatch.setattr(_storage, "LocalStore", local_class)
    monkeypatch.setattr(_restic, "ResticStore", remote_class)
    monkeypatch.setattr(_git, "project", Mock(return_value="study"))
    return SimpleNamespace(
        local=local, remote=remote, local_class=local_class, remote_class=remote_class
    )


@pytest.fixture
def user_config(tmp_path: Path) -> Path:
    path = tmp_path / "config/liblaf/cherries/config.toml"
    path.parent.mkdir(parents=True)
    return path


@pytest.fixture
def project_config(repo: Path) -> Path:
    path = repo / ".config/cherries.toml"
    path.parent.mkdir()
    return path


def test_log_and_show_cli_routing(
    stores: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    newer = _record(3)
    row = {**newer.metadata, "status": "FINISHED"}
    stores.local.list_metadata.return_value = [row]
    assert (
        _cli.main(
            [
                "log",
                "--tag",
                "checked",
                "--param",
                'mesh={"count":42}',
                "--param",
                "optional=null",
                "--search",
                "roundtrip",
                "--limit",
                "1",
                "--json",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out) == [row]
    stores.local.list_metadata.assert_called_once_with(
        tags=["checked"],
        params=[("mesh", {"count": 42}), ("optional", None)],
        search="roundtrip",
        limit=1,
        status="FINISHED",
    )

    stores.local.show.return_value = newer.metadata
    assert _cli.main(["log"]) == 0
    assert newer.id in capsys.readouterr().out
    assert _cli.main(["show", newer.id]) == 0
    assert f"id: {newer.id}" in capsys.readouterr().out
    assert _cli.main(["show", newer.id, "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == newer.metadata


def test_log_traces_before_filtering_and_limits_only_recent_runs_by_default(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = _storage.LocalStore(repo)
    runs = [f"step-{i:02}" for i in range(21)]
    inputs = {}
    for run_id in runs:
        outputs = {"result": run_id.encode()}
        make_run(
            store,
            run_id,
            inputs=inputs,
            outputs=outputs,
            tags=["baseline"] if run_id == runs[0] else [],
        )
        inputs = outputs
    make_run(store, "unrelated", tags=["baseline"])

    def log(*args: str) -> list[str]:
        assert _cli.main(["-C", str(repo), "log", "--json", *args]) == 0
        rows = json.loads(capsys.readouterr().out)
        assert all(row["status"] == "FINISHED" for row in rows)
        return [row["id"] for row in rows]

    assert len(log()) == 20
    assert log("--tag", "baseline") == ["unrelated", runs[0]]
    assert log(runs[-1]) == runs[::-1]
    assert log(runs[-1], "--tag", "baseline") == [runs[0]]
    assert (
        log("--search", "example/src/10-run.py", "--limit", "2", runs[-1])
        == runs[:-3:-1]
    )
    assert log(runs[-1], "--limit", "0") == []


def test_change_directory_applies_to_relative_paths_and_restores_cwd(
    repo: Path, saved: Path
) -> None:
    original = Path.cwd()
    (repo / "report.md").write_text("Measured result")
    args = ["-C", str(repo), "add", str(saved.relative_to(repo))]
    assert _cli.main([*args, "report.md", "--as", "README.md"]) == 0
    assert (saved / "README.md").read_text() == "Measured result"
    assert Path.cwd() == original
    assert _cli.main([*args, "missing.md", "--as", "README.md"]) != 0
    assert Path.cwd() == original


def test_log_separates_successful_runs_from_active_and_failed_runs(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = _storage.LocalStore(repo)
    make_run(store, "success")
    running = make_run(store, "running", unfinished=True)
    # A caught exception leaves a .tmp record even when time.end is set.
    failed = make_run(store, "failed")
    failed = failed.rename(failed.with_suffix(".tmp"))

    local = ["-C", str(repo)]
    with lock_run(running):
        for flags in ([], ["--status", "FINISHED"]):
            assert _cli.main([*local, "log", *flags]) == 0
            assert capsys.readouterr().out == "success\tFINISHED\tsuccess\t\n"
            assert _cli.main([*local, "log", *flags, "--json"]) == 0
            assert json.loads(capsys.readouterr().out) == [
                {**store.show("success"), "status": "FINISHED"}
            ]

        assert _cli.main([*local, "log", "--status", "RUNNING"]) == 0
        assert capsys.readouterr().out == "running\tRUNNING\trunning\t\n"
        assert _cli.main([*local, "log", "--status", "failed", "--limit", "1"]) == 0
        assert capsys.readouterr().out == "failed\tFAILED\tfailed\t\n"
        assert _cli.main([*local, "log", "--status", "ALL"]) == 0
        rows = capsys.readouterr().out.splitlines()
        assert [row.split("\t")[:2] for row in rows] == [
            ["success", "FINISHED"],
            ["running", "RUNNING"],
            ["failed", "FAILED"],
        ]
        assert _cli.main([*local, "log", "--status", "ALL", "--json"]) == 0
        records = json.loads(capsys.readouterr().out)
        assert {row["id"]: row["status"] for row in records} == {
            "running": "RUNNING",
            "success": "FINISHED",
            "failed": "FAILED",
        }

        for row in records:
            run_id = row["id"]
            assert _cli.main([*local, "path", run_id]) == 0
            assert Path(capsys.readouterr().out.strip()) == store.get(run_id).dir
            assert _cli.main([*local, "show", run_id, "--json"]) == 0
            assert json.loads(capsys.readouterr().out)["id"] == run_id

    assert _cli.main([*local, "log", "--status", "FAILED", "--json"]) == 0
    records = json.loads(capsys.readouterr().out)
    assert [record["id"] for record in records] == ["running", "failed"]
    assert all(record["status"] == "FAILED" for record in records)
    assert "status" not in store.show(failed)
    with pytest.raises(SystemExit):
        _cli.main([*local, "log", "--unfinished"])


def test_remote_show_outside_repo(
    stores: SimpleNamespace,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CHERRIES_REMOTE", "sftp:nas:/archive/cherries")
    record = _record(1)
    stores.remote.show.return_value = record.metadata
    assert (
        _cli.main(
            [
                "--project",
                "study",
                "show",
                "--remote",
                record.id,
                "--json",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out) == record.metadata
    stores.local_class.assert_not_called()
    stores.remote_class.assert_called_once_with(
        "sftp:nas:/archive/cherries", "study", password_file=None
    )


def test_path_and_verify_are_local_only(
    stores: SimpleNamespace, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    stores.local.get.return_value = SimpleNamespace(dir=tmp_path / "run", verify=Mock())
    assert _cli.main(["path", "run-id"]) == 0
    assert capsys.readouterr().out.strip() == str(tmp_path / "run")

    assert _cli.main(["verify", "run-id"]) == 0
    stores.local.get.return_value.verify.assert_called_once_with()


def test_push_and_pull_route_through_restic_store(
    stores: SimpleNamespace,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    local_record = SimpleNamespace(id="run-1")
    second_record = SimpleNamespace(id="run-2")
    stores.local.select_runs.return_value = [local_record]
    stores.remote.push.return_value = "abcdef01"
    stores.remote.pull_runs.return_value = [tmp_path / "local-run"]
    monkeypatch.setenv("CHERRIES_REMOTE", str(tmp_path / "remote"))
    assert _cli.main(["push", "run-1"]) == 0
    stores.local.select_runs.assert_called_once_with(["run-1"], tags=[], all_runs=False)
    stores.remote.push.assert_called_once_with(local_record)
    assert capsys.readouterr().out.strip() == "abcdef01"

    stores.local.select_runs.reset_mock()
    stores.remote.push.reset_mock()
    stores.local.select_runs.return_value = [local_record, second_record]
    stores.remote.push.side_effect = ["snap-1", "snap-2"]
    assert _cli.main(["push", "--all"]) == 0
    stores.local.select_runs.assert_called_once_with([], tags=[], all_runs=True)
    assert capsys.readouterr().out == "run-1\tsnap-1\nrun-2\tsnap-2\n"

    assert _cli.main(["pull", "run-1", "--lineage", "--overwrite"]) == 0
    stores.remote.pull_runs.assert_called_once_with(
        ["run-1"], tags=[], lineage=True, local=stores.local, overwrite=True
    )
    assert capsys.readouterr().out.strip() == str(tmp_path / "local-run")

    # Missing push/pull selection fails before opening the remote store.
    stores.remote_class.reset_mock()
    monkeypatch.delenv("CHERRIES_REMOTE")
    for bad in (["push"], ["push", "--all", "run-1"], ["pull"]):
        assert _cli.main(bad) != 0
        assert capsys.readouterr().err
    stores.remote_class.assert_not_called()


def test_edit_and_add_are_local_only(
    stores: SimpleNamespace, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    record = stores.local.get.return_value
    record.edit.return_value = tmp_path / "run"
    assert (
        _cli.main(
            [
                "edit",
                "run-id",
                "--name",
                "result",
                "--clear-description",
                "--add-tag",
                "checked",
                "--remove-tag",
                "pending",
                "--extra",
                'report={"ok":true}',
                "--unset-extra",
                "old",
            ]
        )
        == 0
    )
    record.edit.assert_called_once_with(
        name="result",
        description=None,
        clear_description=True,
        add_tags=["checked"],
        remove_tags=["pending"],
        extras={"report": {"ok": True}},
        unset_extras=["old"],
    )
    assert capsys.readouterr().out.strip() == str(tmp_path / "run")

    source = tmp_path / "plot.png"
    record.add.return_value = tmp_path / "run/assets/plot.png"
    assert _cli.main(["add", "run-id", str(source), "--as", "assets/plot.png"]) == 0
    record.add.assert_called_once_with(source.resolve(), "assets/plot.png")
    assert capsys.readouterr().out.strip() == str(tmp_path / "run/assets/plot.png")


@pytest.mark.parametrize(
    "args",
    [
        ["list"],
        ["lineage", "run"],
        ["remove", "run"],
        ["--repo", ".", "log"],
        ["--remote", "log"],
        ["log", "--remote=archive"],
        ["push", "--lineage", "run"],
        ["prune", "run"],
        ["verify", "--remote", "run"],
        ["path", "--remote", "run"],
        ["edit", "--remote", "run"],
        ["add", "--remote", "run", "file", "--as", "README.md"],
    ],
)
def test_reject_invalid_syntax_before_opening_a_store(
    args: list[str],
    stores: SimpleNamespace,
) -> None:
    with pytest.raises(SystemExit) as error:
        _cli.main(args)
    assert error.value.code == 2
    stores.local_class.assert_not_called()
    stores.remote_class.assert_not_called()


def test_prune_requires_an_explicit_selection(
    stores: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _cli.main(["prune"]) != 0
    assert "--keep" in capsys.readouterr().err
    stores.local.prune.assert_not_called()

    plan = {"keep": ["a", "b", "c"], "remove": ["old"]}
    stores.local.prune.return_value = plan
    assert (
        _cli.main(["prune", "--keep", "a", "b", "--keep", "c", "--dry-run", "--json"])
        == 0
    )
    assert json.loads(capsys.readouterr().out) == plan
    stores.local.prune.assert_called_once_with(["a", "b", "c"], tags=[], dry_run=True)
    assert _cli.main(["prune", "--tag", "selected", "--dry-run", "--json"]) == 0
    stores.local.prune.assert_called_with([], tags=["selected"], dry_run=True)


def test_gc_defaults_to_local_and_uses_remote_flag_for_restic(
    stores: SimpleNamespace,
    tmp_path: Path,
    user_config: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stores.local.gc.return_value = ["abandoned"]
    assert _cli.main(["gc", "--dry-run"]) == 0
    stores.local.gc.assert_called_once_with(dry_run=True)
    stores.remote_class.assert_not_called()
    assert capsys.readouterr().out == "abandoned\n"

    assert _cli.main(["gc", "--remote"]) != 0
    err = capsys.readouterr().err
    assert "No remote configured" in err
    assert "<worktree>/.config/cherries.toml" in err
    assert str(user_config) in err

    stores.local_class.reset_mock()
    stores.remote.gc.return_value = "pruned\n"
    monkeypatch.setenv("CHERRIES_REMOTE", str(tmp_path))
    assert _cli.main(["gc", "--remote", "--dry-run"]) == 0
    stores.local_class.assert_not_called()
    stores.remote_class.assert_called_once_with(str(tmp_path), None, password_file=None)
    stores.remote.gc.assert_called_once_with(dry_run=True)
    assert capsys.readouterr().out == "pruned\n"


def test_remote_log_uses_minimal_snapshot_query_without_filters(
    stores: SimpleNamespace,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CHERRIES_REMOTE", "sftp:nas:/archive")
    snap = _restic.Snapshot(
        snapshot_id="abcdef0123456789",
        short_id="abcdef01",
        time=datetime(2026, 12, 20, 8, 0, 0, tzinfo=UTC),
        project="study",
        run_id="01a287f1-db39-76d1-9db7-c05b5255e46c",
        original=None,
        files=12,
        size=4096,
    )
    stores.remote.list_snapshots.return_value = [snap]
    args = ["--project", "study", "log", "--remote"]
    assert _cli.main(args) == 0
    summary = capsys.readouterr().out
    for status in ("FINISHED", "ALL"):
        assert _cli.main([*args, "--status", status]) == 0
        assert capsys.readouterr().out == summary
    stores.remote.list_snapshots.assert_called_with(limit=20)
    stores.remote.list_metadata.assert_not_called()
    fields = summary.rstrip("\n").split("\t")
    assert fields[0] == snap.run_id
    assert fields[1].startswith("2026-")
    assert fields[2:] == [
        "study",
        "abcdef01",
        "2026-12-20T08:00:00+00:00",
        "12",
        "4096",
    ]


def test_user_config_outside_git_without_xdg_config_home(
    stores: SimpleNamespace,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("XDG_CONFIG_HOME")
    monkeypatch.setenv("HOME", str(tmp_path))
    config = tmp_path / ".config/liblaf/cherries/config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(
        '[restic]\nremote = "sftp:nas:/archive"\npassword-file = "~/keys/archive"\n'
    )
    stores.remote.list_snapshots.return_value = []
    args = ["--project", "study", "log", "--remote"]
    assert _cli.main(args) == 0
    stores.remote_class.assert_called_with(
        "sftp:nas:/archive", "study", password_file=tmp_path / "keys/archive"
    )

    config.write_text('[restic]\nremote = "sftp:user:/archive"\n')
    assert _cli.main(args) == 0
    stores.remote_class.assert_called_with(
        "sftp:user:/archive", "study", password_file=None
    )


@pytest.mark.parametrize(
    ("config_text", "error"),
    [
        ('remote = "sftp:user:/archive"', "[restic]"),
        ('restic = "wrong"', "[restic]"),
        ('remote = "one"\n[restic]\nremote = "two"', "[restic]"),
        ('[restic]\npassword-file = "key"', "remote"),
        ('[restic]\nremote = "  "', "remote"),
        ('[restic]\nremote = "repo"\npassword-file = "  "', "password-file"),
        ('[restic]\nremote = "repo"\npassword-file = 123', "password-file"),
        ('[restic]\nremote = "repo"\npassword = "secret-value"', "Unknown config keys"),
        ("[restic\nremote = 'broken'", "Invalid TOML"),
    ],
)
def test_invalid_user_restic_config_only_affects_remote_commands(
    stores: SimpleNamespace,
    user_config: Path,
    capsys: pytest.CaptureFixture[str],
    config_text: str,
    error: str,
) -> None:
    user_config.write_text(config_text)
    stores.local.list_metadata.return_value = []
    assert _cli.main(["log"]) == 0
    assert _cli.main(["log", "--remote"]) != 0
    err = capsys.readouterr().err
    assert str(user_config) in err
    assert error in err
    assert "secret-value" not in err
    stores.remote_class.assert_not_called()


def test_remote_config_precedence_and_local_default_safety(
    repo: Path,
    stores: SimpleNamespace,
    user_config: Path,
    project_config: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    user_config.write_text(
        '[restic]\nremote = "sftp:user:/archive"\npassword-file = "archive.key"\n'
    )
    stores.local.list_metadata.return_value = []
    stores.remote.list_snapshots.return_value = []
    stores.remote.list_metadata.return_value = []
    stores.remote.gc.return_value = ""

    # log stays local even when a user archive is configured.
    assert _cli.main(["-C", str(repo), "log"]) == 0
    stores.local.list_metadata.assert_called_once()
    stores.remote.list_snapshots.assert_not_called()

    # Bare --remote uses user config, including when project config is empty.
    project_config.write_text("# comment only\n")
    assert _cli.main(["-C", str(repo), "log", "--remote"]) == 0
    stores.remote_class.assert_called_with(
        "sftp:user:/archive", "study", password_file=user_config.parent / "archive.key"
    )

    # A remote override must not forward the user's password file to another archive.
    project_config.write_text('[restic]\nremote = "sftp:repo:/archive"\n')
    stores.local.select_runs.return_value = []
    assert _cli.main(["-C", str(repo), "push", "--all"]) == 0
    stores.remote_class.assert_called_with(
        "sftp:repo:/archive", "study", password_file=None
    )

    # CHERRIES_REMOTE overrides the selected worktree's project file.
    monkeypatch.setenv("CHERRIES_REMOTE", "sftp:env:/archive")
    assert _cli.main(["-C", str(repo), "gc", "--remote"]) == 0
    stores.remote_class.assert_called_with(
        "sftp:env:/archive", None, password_file=None
    )

    # Relative local paths resolve from the project's .config directory.
    monkeypatch.delenv("CHERRIES_REMOTE")
    project_config.write_text('[restic]\nremote = "../../shared-archive"\n')
    subdir = repo / "exp/2026/11/15/example"
    subdir.mkdir(parents=True)
    monkeypatch.chdir(subdir)
    assert _cli.main(["gc", "--remote"]) == 0
    stores.remote_class.assert_called_with(
        str((repo.parent / "shared-archive").resolve()), None, password_file=None
    )

    # Unknown config keys, invalid remote values, and empty CHERRIES_REMOTE fail fast.
    monkeypatch.setenv("CHERRIES_REMOTE", "   ")
    assert _cli.main(["gc", "--remote"]) != 0
    assert "CHERRIES_REMOTE" in capsys.readouterr().err
    monkeypatch.delenv("CHERRIES_REMOTE")
    project_config.write_text('remote = "sftp:repo:/archive"\n')
    assert _cli.main(["-C", str(repo), "log", "--remote"]) != 0
    assert "[restic]" in capsys.readouterr().err
    project_config.write_text("[restic]\nremote = 123\n")
    assert _cli.main(["-C", str(repo), "log", "--remote"]) != 0
    assert "Invalid 'remote' value" in capsys.readouterr().err
    project_config.write_text('[restic]\nremotes = "typo"\n')
    assert _cli.main(["-C", str(repo), "log", "--remote"]) != 0
    assert "Unknown config keys" in capsys.readouterr().err
    project_config.write_text(
        '[restic]\nremote = "repo"\npassword-file = "local.key"\n'
    )
    assert _cli.main(["-C", str(repo), "log", "--remote"]) != 0
    assert "Unknown config keys" in capsys.readouterr().err


def test_linked_worktree_config_overrides_main_checkout(
    repo: Path, project_config: Path, stores: SimpleNamespace, tmp_path: Path
) -> None:
    linked = tmp_path / "linked"
    git(repo, "worktree", "add", "--detach", str(linked))
    project_config.write_text('[restic]\nremote = "../archive"\n')
    stores.remote.list_snapshots.return_value = []
    args = ["-C", str(linked), "log", "--remote"]
    assert _cli.main(args) == 0
    stores.remote_class.assert_called_with(
        str(repo / "archive"), "study", password_file=None
    )

    config = linked / ".config/cherries.toml"
    config.parent.mkdir()
    config.write_text('[restic]\nremote = "../archive"\n')
    assert _cli.main(args) == 0
    stores.remote_class.assert_called_with(
        str(linked / "archive"), "study", password_file=None
    )


def test_operational_failure_is_nonzero_and_only_on_stderr(
    stores: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    stores.local.get.side_effect = FileNotFoundError("run is missing")
    assert _cli.main(["verify", "missing"]) != 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "run is missing" in captured.err


def test_version_bad_pairs_and_tsv_sanitization(
    stores: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exc:
        _cli.main(["--version"])
    assert exc.value.code == 0
    assert cherries.__version__ in capsys.readouterr().out

    for bad in ("no-equals", "=1", "k=invalid", "k=NaN", "k=[1e999]"):
        assert _cli.main(["log", "--param", bad]) != 0
        assert capsys.readouterr().err

    record = _record(
        1,
        name="a\tb",
        description="line 1\nline 2",
    )
    stores.local.list_metadata.return_value = [
        {**record.metadata, "status": "FINISHED"}
    ]
    assert _cli.main(["log"]) == 0
    assert capsys.readouterr().out == f"{record.id}\tFINISHED\ta b\tline 1 line 2\n"


@needs_restic
def test_user_password_file_protects_restic_archive(
    repo: Path, user_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for var in ("RESTIC_PASSWORD", "RESTIC_PASSWORD_FILE", "RESTIC_PASSWORD_COMMAND"):
        monkeypatch.delenv(var, raising=False)
    user_config.write_text(
        '[restic]\nremote = "archive"\npassword-file = "archive key"\n'
    )
    key = user_config.parent / "archive key"
    saved = make_run(_storage.LocalStore(repo), "saved", outputs={"result": b"ok"})
    args = ["-C", str(repo)]
    assert _cli.main([*args, "push", saved.name]) != 0
    assert not (user_config.parent / "archive").exists()

    key.write_text("test password\n")
    assert _cli.main([*args, "push", saved.name]) == 0
    assert (user_config.parent / "archive/config").is_file()
    with monkeypatch.context() as patch:
        patch.setenv("RESTIC_PASSWORD", "wrong password")
        assert _cli.main([*args, "log", "--remote"]) != 0

    assert _cli.main([*args, "rm", saved.name]) == 0
    assert _cli.main([*args, "pull", saved.name]) == 0
    assert (saved / "outputs/result").read_bytes() == b"ok"


@needs_restic
def test_push_only_selected_run_and_trace_partial_archive(
    repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("CHERRIES_REMOTE", str(tmp_path / "archive"))
    store = _storage.LocalStore(repo)
    make_run(store, "parent", outputs={"pack/a": b"a", "pack/b": b"b"})
    execute(
        repo,
        """from liblaf import cherries
with cherries.start(name="fit", tags=["reviewed"]):
    cherries.input_from("parent", "pack")
""",
    )
    [child] = store.list_metadata(tags=["reviewed"])
    run_id = child["id"]
    local = ["-C", str(repo)]
    assert _cli.main([*local, "push", "--tag", "reviewed"]) == 0
    assert capsys.readouterr().out.split()[0] == run_id

    log = [*local, "log", "--remote", "--json"]
    assert _cli.main([*log, "--search", "example/src"]) == 0
    assert json.loads(capsys.readouterr().out) == [child]
    assert _cli.main([*log, run_id]) == 0
    assert json.loads(capsys.readouterr().out) == [child]
    assert caplog.text.count("Missing upstream run parent") == 1

    assert _cli.main([*local, "prune", "--remote", "--keep", run_id, "--dry-run"]) != 0
    assert "Missing upstream run parent" in capsys.readouterr().err
    assert _cli.main([*local, "rm", run_id]) == 0
    assert _cli.main([*local, "pull", "--lineage", run_id]) != 0
    assert "Missing upstream run parent" in capsys.readouterr().err
    assert store.find(run_id) is None
    assert _cli.main([*local, "pull", run_id]) == 0
    store.get(run_id).verify()

    assert _cli.main([*local, "push", "parent"]) == 0
    capsys.readouterr()
    assert _cli.main([*log, run_id]) == 0
    assert {row["id"] for row in json.loads(capsys.readouterr().out)} == {
        run_id,
        "parent",
    }
    assert _cli.main([*local, "rm", "--remote", run_id]) == 0
    assert store.get(run_id).dir.exists()


@needs_restic
def test_real_cli_local_to_restic_flow(
    repo: Path,
    saved: Path,
    tmp_path: Path,
    project_config: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    run_id = saved.name
    local = ["-C", str(repo), "--project", "experiment"]
    assert _cli.main([*local, "path", run_id]) == 0
    assert capsys.readouterr().out.strip() == str(saved)

    assert (
        _cli.main(
            [
                *local,
                "edit",
                run_id,
                "--name",
                "checked mesh",
                "--description",
                "Mesh passed",
                "--add-tag",
                "selected",
                "--extra",
                'note="ok"',
            ]
        )
        == 0
    )
    assert capsys.readouterr().out.strip() == str(saved)

    remote = tmp_path / "restic-remote"
    project_config.write_text(f'[restic]\nremote = "{remote}"\n')
    make_run(_storage.LocalStore(repo, "other"), "other-project")
    assert _cli.main(["-C", str(repo), "push", "--all"]) == 0
    assert capsys.readouterr().out.strip().split("\t")[0] == run_id

    assert (
        _cli.main(["-C", str(repo), "--project", "other", "log", "--remote", "--json"])
        == 0
    )
    assert json.loads(capsys.readouterr().out) == []

    assert _cli.main([*local, "log", "--remote"]) == 0
    summary_cols = capsys.readouterr().out.rstrip("\n").split("\t")
    assert summary_cols[0] == run_id
    assert summary_cols[2] == "experiment"
    assert int(summary_cols[5]) > 0
    assert int(summary_cols[6]) > 0

    assert (
        _cli.main([*local, "log", "--remote", "--search", "Mesh passed", "--json"]) == 0
    )
    [listed] = json.loads(capsys.readouterr().out)
    assert listed["name"] == "checked mesh"
    assert listed["extras"] == {"note": "ok"}
    assert listed.pop("status") == "FINISHED"
    assert _cli.main([*local, "show", "--remote", run_id, "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == listed

    abandoned = make_run(_storage.LocalStore(repo), "abandoned", unfinished=True)
    assert _cli.main([*local, "gc", "--dry-run"]) == 0
    assert capsys.readouterr().out.strip() == "abandoned"
    assert abandoned.exists()
    assert _cli.main([*local, "gc"]) == 0
    assert capsys.readouterr().out.strip() == "abandoned"
    assert not abandoned.exists()

    assert _cli.main([*local, "rm", run_id]) == 0
    assert not saved.exists()
    assert _cli.main([*local, "pull", run_id, "missing"]) == 1
    captured = capsys.readouterr()
    assert captured.out.strip() == str(saved)
    assert "missing" in captured.err
    assert (saved / "outputs/result.txt").read_text() == "shared contents"
    assert _cli.main([*local, "pull", run_id, "--overwrite"]) == 0
    assert capsys.readouterr().out.strip() == str(saved)


def test_uuid7_timestamp_handles_overflow_and_non_uuid7() -> None:
    assert _cli._uuid7_timestamp("ffffffff-ffff-7fff-8fff-ffffffffffff") == ""  # noqa: SLF001
    assert _cli._uuid7_timestamp("not-a-uuid") == ""  # noqa: SLF001
    assert _cli._uuid7_timestamp("550e8400-e29b-41d4-a716-446655440000") == ""  # noqa: SLF001
