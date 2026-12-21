# Copyright (c) 2026 liblaf
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from liblaf.cherries._io import run_directory, write_yaml
from liblaf.cherries._storage import LocalStore

needs_restic = pytest.mark.skipif(
    shutil.which("restic") is None, reason="restic is unavailable"
)


def python_env() -> dict[str, str]:
    source = Path(__file__).resolve().parents[1] / "src"
    env = {
        **os.environ,
        "PYTHONPATH": str(source),
        "NO_COLOR": "1",
        "PYTHON_COLORS": "0",
    }
    env.pop("FORCE_COLOR", None)
    return env


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(repo), *args],
        text=True,
        stderr=subprocess.PIPE,
    ).strip()


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("DEBUG", raising=False)
    monkeypatch.delenv("CHERRIES_REMOTE", raising=False)
    monkeypatch.setenv("RESTIC_PASSWORD", "test-password")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    remote = tmp_path / "remotes/experiment.git"
    remote.parent.mkdir(parents=True)
    subprocess.check_call(
        ["git", "init", "--bare", "--initial-branch=main", str(remote)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    path = tmp_path / "experiment"
    path.mkdir()
    git(path, "init", "--initial-branch=main")
    git(path, "config", "user.name", "Test")
    git(path, "config", "user.email", "test@example.com")
    (path / ".gitignore").write_text(
        "cherries/\nexp/**/assets/\nexp/**/data/\nexp/**/tmp/\n"
    )
    git(path, "add", ".gitignore")
    git(path, "commit", "-m", "initial source")
    git(path, "remote", "add", "origin", str(remote))
    git(path, "push", "-u", "origin", "main")
    git(path, "remote", "set-head", "origin", "main")
    return path


def execute(
    repo: Path,
    body: str,
    *,
    args: tuple[str, ...] | list[str] = (),
    check: bool = True,
    entry_rel: str = "exp/2026/11/15/example/src/10-run.py",
    cwd: Path | None = None,
    timeout: int = 30,
) -> subprocess.CompletedProcess[str]:
    entry = repo / entry_rel
    entry.parent.mkdir(parents=True, exist_ok=True)
    entry.write_text(body)
    result = subprocess.run(
        [sys.executable, str(entry), *args],
        cwd=repo.parent if cwd is None else cwd,
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
        env=python_env(),
    )
    if check and result.returncode:
        pytest.fail(
            f"{entry} exited with {result.returncode}\n{result.stdout}{result.stderr}"
        )
    return result


@pytest.fixture
def saved(repo: Path) -> Path:
    execute(
        repo,
        """from liblaf import cherries
def main():
    cherries.output("result.txt").write_text("shared contents")
    cherries.output("other.lfs").write_text("shared contents")
    cherries.output("empty.bin").write_bytes(b"")
    tree = cherries.output("bundle")
    (tree / "nested/empty").mkdir(parents=True)
    (tree / "nested/data.bin").write_bytes(b"tree data")
if __name__ == "__main__":
    cherries.run(main, name="record", description="initial", tags=["baseline"])
""",
    )
    return next((repo / "cherries/runs").glob("*/*/*/*/run.yaml")).parent


def make_run(
    store: LocalStore,
    run_id: str,
    *,
    start_time: str = "2026-11-15T08:00:00+08:00",
    tags: list[str] | None = None,
    inputs: dict[str, bytes] | None = None,
    outputs: dict[str, bytes] | None = None,
    unfinished: bool = False,
) -> Path:
    directory = run_directory(store.runs_dir, run_id, start_time, unfinished=unfinished)
    (directory / "src").mkdir(parents=True)
    (directory / "src/10-run.py").write_text("pass\n")
    (directory / "logs").mkdir()
    (directory / "logs/stdout.log").write_text("")
    (directory / "logs/stderr.log").write_text("")
    (directory / "logs/root.log").write_text("ok\n")
    artifacts: dict[str, dict[str, dict[str, Any]]] = {
        "inputs": {},
        "outputs": {},
    }
    for role, files in (
        ("inputs", inputs or {}),
        ("outputs", outputs or {}),
    ):
        for name, payload in sorted(files.items()):
            target = directory / role / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(payload)
            artifacts[role][name] = {
                "sha256": hashlib.sha256(payload).hexdigest(),
                "size": len(payload),
            }
    write_yaml(
        directory / "run.yaml",
        {
            "id": run_id,
            "version": "9.0.0",
            "project": store.project,
            "name": run_id,
            "tags": list(tags or []),
            "extras": {},
            "time": {
                "start": start_time,
                "end": None if unfinished else start_time,
            },
            "source": {
                "entry": "exp/2026/11/15/example/src/10-run.py",
                "base": "a" * 40,
                "head": "a" * 40,
            },
            "params": {},
            "artifacts": artifacts,
        },
    )
    return directory
