# Copyright (c) 2026 liblaf
"""Command boundary behavior for the record-management CLI."""

from __future__ import annotations

import json
import shutil
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from liblaf import cherries
from liblaf.cherries import _cli, _git, _restic, _storage
from liblaf.cherries._io import lock_run

from .conftest import make_run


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


def test_list_and_show_cli_routing(
    stores: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    newer = _record(3)
    stores.local.list_metadata.return_value = [newer.metadata]
    assert (
        _cli.main(
            [
                "list",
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
    assert json.loads(capsys.readouterr().out) == [newer.metadata]
    stores.local.list_metadata.assert_called_once_with(
        tags=["checked"],
        params=[("mesh", {"count": 42}), ("optional", None)],
        search="roundtrip",
        limit=1,
        unfinished=False,
    )

    stores.local.show.return_value = newer.metadata
    assert _cli.main(["list"]) == 0
    assert newer.id in capsys.readouterr().out
    assert _cli.main(["show", newer.id]) == 0
    assert f"id: {newer.id}" in capsys.readouterr().out
    assert _cli.main(["show", newer.id, "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == newer.metadata


def test_list_separates_successful_runs_from_active_and_failed_runs(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = _storage.LocalStore(repo)
    make_run(store, "success")
    running = make_run(store, "running", unfinished=True)
    # A caught exception leaves a .tmp record even when time.end is set.
    failed = make_run(store, "failed")
    failed = failed.rename(failed.with_suffix(".tmp"))

    local = ["--repo", str(repo)]
    with lock_run(running):
        assert _cli.main([*local, "list"]) == 0
        assert capsys.readouterr().out == "success\tsuccess\t\n"

        assert _cli.main([*local, "list", "--unfinished"]) == 0
        rows = capsys.readouterr().out.splitlines()
        references = [row.split("\t")[0] for row in rows]
        assert references == [running.name, failed.name]

    assert _cli.main([*local, "path", references[1]]) == 0
    assert capsys.readouterr().out.strip() == str(failed)

    assert _cli.main([*local, "list", "--unfinished", "--json"]) == 0
    records = json.loads(capsys.readouterr().out)
    assert [record["id"] for record in records] == ["running", "failed"]


def test_remote_show_outside_repo(
    stores: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    record = _record(1)
    stores.remote.show.return_value = record.metadata
    assert (
        _cli.main(
            [
                "--remote",
                "sftp:nas:/archive/cherries",
                "--project",
                "study",
                "show",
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
    stores.local.get.return_value = SimpleNamespace(
        directory=tmp_path / "run", verify=Mock()
    )
    assert _cli.main(["path", "run-id"]) == 0
    assert capsys.readouterr().out.strip() == str(tmp_path / "run")

    assert _cli.main(["verify", "run-id"]) == 0
    stores.local.get.return_value.verify.assert_called_once_with()

    assert _cli.main(["--remote", str(tmp_path), "path", "run-id"]) != 0
    assert "local" in capsys.readouterr().err

    assert _cli.main(["--remote", str(tmp_path), "verify", "run-id"]) != 0
    assert "restic check" in capsys.readouterr().err


def test_push_and_pull_route_through_restic_store(
    stores: SimpleNamespace, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    local_record = SimpleNamespace(id="run-1")
    second_record = SimpleNamespace(id="run-2")
    stores.local.select_runs.return_value = [local_record]
    stores.remote.push.return_value = "abcdef01"
    stores.remote.pull_runs.return_value = [tmp_path / "local-run"]
    prefix = ["--remote", str(tmp_path / "remote")]
    assert _cli.main([*prefix, "push", "run-1"]) == 0
    stores.local.select_runs.assert_called_once_with(
        ["run-1"], tags=[], lineage=False, all_runs=False
    )
    stores.remote.push.assert_called_once_with(local_record)
    assert capsys.readouterr().out.strip() == "abcdef01"

    stores.local.select_runs.reset_mock()
    stores.remote.push.reset_mock()
    stores.local.select_runs.return_value = [local_record, second_record]
    stores.remote.push.side_effect = ["snap-1", "snap-2"]
    assert _cli.main([*prefix, "push", "--all"]) == 0
    stores.local.select_runs.assert_called_once_with(
        [], tags=[], lineage=False, all_runs=True
    )
    assert capsys.readouterr().out == "run-1\tsnap-1\nrun-2\tsnap-2\n"

    assert _cli.main([*prefix, "pull", "run-1", "--lineage", "--overwrite"]) == 0
    stores.remote.pull_runs.assert_called_once_with(
        ["run-1"], tags=[], lineage=True, local=stores.local, overwrite=True
    )
    assert capsys.readouterr().out.strip() == str(tmp_path / "local-run")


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

    assert _cli.main(["--remote", str(tmp_path), "edit", "run-id", "--name", "x"]) != 0
    assert "immutable" in capsys.readouterr().err

    source = tmp_path / "plot.png"
    record.add.return_value = tmp_path / "run/assets/plot.png"
    assert _cli.main(["add", "run-id", str(source), "--as", "assets/plot.png"]) == 0
    record.add.assert_called_once_with(source.resolve(), "assets/plot.png")
    assert capsys.readouterr().out.strip() == str(tmp_path / "run/assets/plot.png")
    assert (
        _cli.main(
            [
                "--remote",
                str(tmp_path),
                "add",
                "run-id",
                str(source),
                "--as",
                "assets/plot.png",
            ]
        )
        != 0
    )
    assert "immutable" in capsys.readouterr().err


def test_lineage_and_prune_cli_routing(
    stores: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    kept = _record(2)
    stores.local.lineage.return_value = [kept.metadata]
    stores.local.prune.return_value = {"keep": [kept.id], "remove": ["old"]}
    assert _cli.main(["lineage", "--tag", "selected", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == [kept.metadata]
    stores.local.lineage.assert_called_once_with([], tags=["selected"])

    assert _cli.main(["prune", "--tag", "selected", "--dry-run", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"keep": [kept.id], "remove": ["old"]}
    stores.local.prune.assert_called_once_with([], tags=["selected"], dry_run=True)
    with pytest.raises(SystemExit):
        _cli.main(["prune", "--unfinished"])


def test_gc_defaults_to_local_and_uses_remote_flag_for_restic(
    stores: SimpleNamespace, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    stores.local.gc.return_value = ["abandoned.tmp"]
    assert _cli.main(["gc", "--dry-run"]) == 0
    stores.local.gc.assert_called_once_with(dry_run=True)
    stores.remote_class.assert_not_called()
    assert capsys.readouterr().out == "abandoned.tmp\n"

    assert _cli.main(["--remote", "gc"]) != 0
    assert "No remote configured" in capsys.readouterr().err

    stores.local_class.reset_mock()
    stores.remote.gc.return_value = "pruned\n"
    assert _cli.main(["--remote", str(tmp_path), "gc", "--dry-run"]) == 0
    stores.local_class.assert_not_called()
    stores.remote_class.assert_called_once_with(str(tmp_path), None, password_file=None)
    stores.remote.gc.assert_called_once_with(dry_run=True)
    assert capsys.readouterr().out == "pruned\n"


def test_remote_list_uses_minimal_snapshot_query_without_filters(
    stores: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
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
    assert (
        _cli.main(["--remote", "sftp:nas:/archive", "--project", "study", "list"]) == 0
    )
    stores.remote.list_snapshots.assert_called_once_with(limit=20)
    stores.remote.list_metadata.assert_not_called()
    fields = capsys.readouterr().out.rstrip("\n").split("\t")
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
    config = tmp_path / ".config/cherries/config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(
        '[restic]\nremote = "sftp:nas:/archive"\npassword-file = "~/keys/archive"\n'
    )
    stores.remote.list_snapshots.return_value = []
    args = ["--project", "study", "--remote", "list"]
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
    ],
)
def test_invalid_user_restic_config_only_affects_remote_commands(
    stores: SimpleNamespace,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    config_text: str,
    error: str,
) -> None:
    config = tmp_path / "config/cherries/config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(config_text)
    stores.local.list_metadata.return_value = []
    assert _cli.main(["list"]) == 0
    assert _cli.main(["--remote", "list"]) != 0
    err = capsys.readouterr().err
    assert str(config) in err
    assert error in err
    assert "secret-value" not in err
    stores.remote_class.assert_not_called()


def test_remote_config_precedence_and_local_default_safety(
    repo: Path,
    stores: SimpleNamespace,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    user_cfg = tmp_path / "config/cherries/config.toml"
    user_cfg.parent.mkdir(parents=True)
    user_cfg.write_text(
        '[restic]\nremote = "sftp:user:/archive"\npassword-file = "archive.key"\n'
    )
    stores.local.list_metadata.return_value = []
    stores.remote.list_snapshots.return_value = []
    stores.remote.list_metadata.return_value = []
    stores.remote.gc.return_value = ""

    # list still defaults to local even when user config sets remote.
    assert _cli.main(["--repo", str(repo), "list"]) == 0
    stores.local.list_metadata.assert_called_once()
    stores.remote.list_snapshots.assert_not_called()

    # Bare --remote uses user config.
    assert _cli.main(["--repo", str(repo), "--remote", "list"]) == 0
    stores.remote_class.assert_called_with(
        "sftp:user:/archive", "study", password_file=user_cfg.parent / "archive.key"
    )

    # A remote override must not forward the user's password file to another archive.
    (repo / "cherries.toml").write_text('[restic]\nremote = "sftp:repo:/archive"\n')
    stores.local.select_runs.return_value = []
    assert _cli.main(["--repo", str(repo), "push", "--all"]) == 0
    stores.remote_class.assert_called_with(
        "sftp:repo:/archive", "study", password_file=None
    )

    # CHERRIES_REMOTE overrides cherries.toml; --remote gc uses it automatically.
    monkeypatch.setenv("CHERRIES_REMOTE", "sftp:env:/archive")
    assert _cli.main(["--remote", "gc"]) == 0
    stores.remote_class.assert_called_with(
        "sftp:env:/archive", None, password_file=None
    )

    # Explicit --remote and --remote= override CHERRIES_REMOTE.
    assert _cli.main(["--remote", "sftp:cli:/archive", "gc"]) == 0
    stores.remote_class.assert_called_with(
        "sftp:cli:/archive", None, password_file=None
    )
    assert _cli.main(["--remote=sftp:eq:/archive", "gc"]) == 0
    stores.remote_class.assert_called_with("sftp:eq:/archive", None, password_file=None)

    # Relative local paths in cherries.toml resolve relative to the config file.
    monkeypatch.delenv("CHERRIES_REMOTE")
    (repo / "cherries.toml").write_text('[restic]\nremote = "../shared-archive"\n')
    subdir = repo / "exp/2026/11/15/example"
    subdir.mkdir(parents=True)
    monkeypatch.chdir(subdir)
    assert _cli.main(["--remote", "gc"]) == 0
    stores.remote_class.assert_called_with(
        str((repo.parent / "shared-archive").resolve()), None, password_file=None
    )

    # Bare --remote on local-only commands still errors cleanly.
    assert _cli.main(["--remote", "path", "run-id"]) != 0
    assert "local" in capsys.readouterr().err

    # Unknown config keys, invalid remote values, and empty CHERRIES_REMOTE fail fast.
    monkeypatch.setenv("CHERRIES_REMOTE", "   ")
    assert _cli.main(["--remote", "gc"]) != 0
    assert "CHERRIES_REMOTE" in capsys.readouterr().err
    monkeypatch.delenv("CHERRIES_REMOTE")
    (repo / "cherries.toml").write_text('remote = "sftp:repo:/archive"\n')
    assert _cli.main(["--repo", str(repo), "--remote", "list"]) != 0
    assert "[restic]" in capsys.readouterr().err
    (repo / "cherries.toml").write_text("[restic]\nremote = 123\n")
    assert _cli.main(["--repo", str(repo), "--remote", "list"]) != 0
    assert "Invalid 'remote' value" in capsys.readouterr().err
    (repo / "cherries.toml").write_text('[restic]\nremotes = "typo"\n')
    assert _cli.main(["--repo", str(repo), "--remote", "list"]) != 0
    assert "Unknown config keys" in capsys.readouterr().err
    (repo / "cherries.toml").write_text(
        '[restic]\nremote = "repo"\npassword-file = "local.key"\n'
    )
    assert _cli.main(["--repo", str(repo), "--remote", "list"]) != 0
    assert "Unknown config keys" in capsys.readouterr().err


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
        assert _cli.main(["list", "--param", bad]) != 0
        assert capsys.readouterr().err

    record = _record(
        1,
        name="a\tb",
        description="line 1\nline 2",
    )
    stores.local.list_metadata.return_value = [record.metadata]
    assert _cli.main(["list"]) == 0
    assert capsys.readouterr().out == f"{record.id}\ta b\tline 1 line 2\n"


@pytest.mark.skipif(shutil.which("restic") is None, reason="restic is unavailable")
def test_user_password_file_protects_restic_archive(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for var in ("RESTIC_PASSWORD", "RESTIC_PASSWORD_FILE", "RESTIC_PASSWORD_COMMAND"):
        monkeypatch.delenv(var, raising=False)
    config = tmp_path / "config/cherries/config.toml"
    config.parent.mkdir(parents=True)
    config.write_text('[restic]\nremote = "archive"\npassword-file = "archive key"\n')
    key = config.parent / "archive key"
    saved = make_run(_storage.LocalStore(repo), "saved", outputs={"result": b"ok"})
    args = ["--repo", str(repo)]
    assert _cli.main([*args, "push", saved.name]) != 0
    assert not (config.parent / "archive").exists()

    key.write_text("test password\n")
    assert _cli.main([*args, "push", saved.name]) == 0
    assert (config.parent / "archive/config").is_file()
    with monkeypatch.context() as patch:
        patch.setenv("RESTIC_PASSWORD", "wrong password")
        assert _cli.main([*args, "--remote", "list"]) != 0

    assert _cli.main([*args, "remove", saved.name]) == 0
    assert _cli.main([*args, "pull", saved.name]) == 0
    assert (saved / "outputs/result").read_bytes() == b"ok"


@pytest.mark.skipif(shutil.which("restic") is None, reason="restic is unavailable")
def test_real_cli_local_to_restic_flow(
    repo: Path, saved: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run_id = saved.name
    local = ["--repo", str(repo), "--project", "experiment"]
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
    (repo / "cherries.toml").write_text(f'[restic]\nremote = "{remote}"\n')
    make_run(_storage.LocalStore(repo, "other"), "other-project")
    assert _cli.main(["--repo", str(repo), "push", "--all"]) == 0
    assert capsys.readouterr().out.strip().split("\t")[0] == run_id

    assert (
        _cli.main(["--remote", str(remote), "--project", "other", "list", "--json"])
        == 0
    )
    assert json.loads(capsys.readouterr().out) == []

    remote_args = ["--repo", str(repo), "--remote", "--project", "experiment"]
    assert _cli.main([*remote_args, "list"]) == 0
    summary_cols = capsys.readouterr().out.rstrip("\n").split("\t")
    assert summary_cols[0] == run_id
    assert summary_cols[2] == "experiment"
    assert int(summary_cols[5]) > 0
    assert int(summary_cols[6]) > 0

    assert _cli.main([*remote_args, "list", "--search", "Mesh passed", "--json"]) == 0
    [listed] = json.loads(capsys.readouterr().out)
    assert listed["name"] == "checked mesh"
    assert listed["extras"] == {"note": "ok"}
    assert _cli.main([*remote_args, "show", run_id, "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == listed

    abandoned = make_run(_storage.LocalStore(repo), "abandoned", unfinished=True)
    assert _cli.main([*local, "gc", "--dry-run"]) == 0
    assert capsys.readouterr().out.strip() == abandoned.name
    assert abandoned.exists()
    assert _cli.main([*local, "gc"]) == 0
    assert capsys.readouterr().out.strip() == abandoned.name
    assert not abandoned.exists()

    assert _cli.main([*local, "remove", run_id]) == 0
    assert not saved.exists()
    assert _cli.main([*local, "pull", run_id]) == 0
    assert capsys.readouterr().out.strip() == str(saved)
    assert (saved / "outputs/result.txt").read_text() == "shared contents"


def test_uuid7_timestamp_handles_overflow_and_non_uuid7() -> None:
    assert _cli._uuid7_timestamp("ffffffff-ffff-7fff-8fff-ffffffffffff") == ""  # noqa: SLF001
    assert _cli._uuid7_timestamp("not-a-uuid") == ""  # noqa: SLF001
    assert _cli._uuid7_timestamp("550e8400-e29b-41d4-a716-446655440000") == ""  # noqa: SLF001
