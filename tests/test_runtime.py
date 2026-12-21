# Copyright (c) 2026 liblaf
from __future__ import annotations

import hashlib
import math
import re
import signal
import subprocess
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path

import polars as pl
import pytest

from liblaf import cherries
from liblaf.cherries._io import RunMeta, read_yaml
from liblaf.cherries._storage import LocalStore

from .conftest import execute, git, make_run, python_env

FIELDS = {name for name in RunMeta.model_fields if name != "description"}


def _assert_artifacts(directory: Path, expected: dict[str, dict[str, bytes]]) -> None:
    artifacts = read_yaml(directory / "run.yaml")["artifacts"]
    assert set(artifacts) == {"inputs", "outputs"}
    for role in artifacts:
        entries = artifacts[role]
        assert isinstance(entries, dict)
        assert set(entries) == set(expected.get(role, {}))
        for name, entry in entries.items():
            payload = expected[role][name]
            assert entry == {
                "sha256": hashlib.sha256(payload).hexdigest(),
                "size": len(payload),
            }
            assert type(entry["size"]) is int
            assert (directory / role / name).read_bytes() == payload


@pytest.mark.parametrize(
    ("timezone", "offset"),
    [("Asia/Shanghai", "+08:00"), ("Pacific/Marquesas", "-09:30")],
)
def test_actual_script_records_paths_metrics_diff_and_native_logs(  # noqa: PLR0915
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    timezone: str,
    offset: str,
) -> None:
    monkeypatch.setenv("TZ", timezone)
    study = repo / "exp/2026/11/15/example"
    (study / "data").mkdir(parents=True)
    (study / "data/input.txt").write_text("before")
    (study / "src").mkdir()
    (study / "src/helper.py").write_text("value = 42\n")
    head = git(repo, "rev-parse", "HEAD")
    index = (repo / ".git/index").read_bytes()
    before = datetime.now(UTC).replace(microsecond=0)
    result = execute(
        repo,
        """from __future__ import annotations
import ctypes
import logging
import os
import subprocess
import sys
from pathlib import Path
from liblaf import cherries

class Config(cherries.BaseConfig):
    scale: float = 0.25
    source: Path = Path("input.txt")
    output_name: str = "nested/result.txt"

def main(cfg: Config):
    out = cherries.output(cfg.output_name)
    source = cherries.input(cfg.source)
    assert source.is_absolute() and out.is_absolute()
    assert out == cherries.active_run().dir / "outputs" / cfg.output_name
    assert source == cherries.active_run().dir / "inputs" / cfg.source
    (Path(__file__).parents[1] / "data/input.txt").write_text("later edit")
    assert source == cherries.input("input.txt")
    assert source.read_text() == "before"
    out.write_text("answer")
    print("python stdout")
    print("python stderr", file=sys.stderr)
    os.write(1, b"native stdout\\n")
    os.write(2, b"native stderr\\n")
    logging.getLogger().info("root logger message")
    ctypes.CDLL(None).printf(b"libc buffered text")
    subprocess.run([sys.executable, "-c", "print('subprocess text')"], check=True)
    assert cherries.get_step() == 0
    cherries.log_metrics({"x": 1, "y": 2}, timestamp_ms=0)
    journal = cherries.active_run().dir / "metrics.jsonl"
    assert len(journal.read_text().splitlines()) == 2
    cherries.set_step(7)
    cherries.log_metric("x", 3, step=0, timestamp_ms=0)
    assert cherries.get_step() == 7
    cherries.log_metrics({"nan": float("nan"), "inf": float("inf"), "neg": -float("inf")})

if __name__ == "__main__":
    cherries.run(main)
""",
    )
    (record,) = LocalStore(repo).runs()
    directory = record.dir
    metadata = record.metadata
    assert set(metadata) == FIELDS
    assert metadata["version"] == cherries.__version__
    assert "T" in metadata["time"]["start"]
    assert "T" in metadata["time"]["end"]
    assert metadata["time"]["start"].endswith(offset)
    assert metadata["time"]["end"].endswith(offset)
    start_time = datetime.fromisoformat(metadata["time"]["start"])
    end_time = datetime.fromisoformat(metadata["time"]["end"])
    assert before <= start_time <= end_time <= datetime.now(UTC)
    assert directory == (
        repo / "cherries/runs" / start_time.strftime("%Y/%m/%d") / metadata["id"]
    )
    assert metadata["project"] == "experiment"
    assert metadata["name"] == "10-run"
    assert metadata["source"] == {
        "entry": "exp/2026/11/15/example/src/10-run.py",
        "base": head,
        "head": head,
    }
    assert uuid.UUID(metadata["id"]).version == 7
    assert metadata["params"] == {
        "scale": 0.25,
        "source": "input.txt",
        "output_name": "nested/result.txt",
    }
    assert (study / "data/nested/result.txt").read_text() == "answer"
    _assert_artifacts(
        directory,
        {
            "inputs": {"input.txt": b"before"},
            "outputs": {"nested/result.txt": b"answer"},
        },
    )
    assert sorted(p.name for p in (directory / "src").iterdir()) == [
        "10-run.py",
        "diff.patch",
    ]
    assert (directory / "src/10-run.py").read_bytes() == (
        study / "src/10-run.py"
    ).read_bytes()
    patch = (directory / "src/diff.patch").read_text()
    assert "exp/2026/11/15/example/src/helper.py" in patch
    assert "value = 42" in patch
    assert git(repo, "rev-parse", "HEAD") == head
    assert (repo / ".git/index").read_bytes() == index
    assert not git(repo, "for-each-ref", "refs/cherries/")
    assert not (directory / "metrics.jsonl").exists()
    frame = pl.read_parquet(directory / "metrics.parquet")
    assert frame.schema == {
        "key": pl.String,
        "value": pl.Float64,
        "step": pl.Int64,
        "timestamp_ms": pl.Int64,
    }
    assert frame["key"].to_list() == ["x", "y", "x", "nan", "inf", "neg"]
    assert frame["step"].to_list() == [0, 0, 0, 7, 7, 7]
    assert frame["timestamp_ms"].head(3).to_list() == [0, 0, 0]
    assert len(set(frame["timestamp_ms"].tail(3))) == 1
    assert math.isnan(frame["value"][3])
    assert frame["value"].tail(2).to_list() == [math.inf, -math.inf]
    stamp_re = re.compile(
        rf"^\d{{4}}-\d{{2}}-\d{{2}}T\d{{2}}:\d{{2}}:\d{{2}}{re.escape(offset)} "
    )
    stdout_log = (directory / "logs/stdout.log").read_text()
    stderr_log = (directory / "logs/stderr.log").read_text()
    root_log = (directory / "logs/root.log").read_text()
    for text in (
        "python stdout",
        "native stdout",
        "libc buffered text",
        "subprocess text",
    ):
        assert text in result.stdout
        assert text in stdout_log
        assert text not in stderr_log
    for text in (
        "python stderr",
        "native stderr",
        "Cherries started",
    ):
        assert text in result.stderr
        assert text in stderr_log
        assert text not in stdout_log
    for text in ("root logger message", "Cherries started"):
        assert text in root_log
    assert f"Cherries saved {record.id}" in result.stderr
    assert "Cherries saved" not in stderr_log + root_log
    assert all(stamp_re.match(line) for line in stdout_log.splitlines())
    assert all(stamp_re.match(line) for line in stderr_log.splitlines())
    assert not any(stamp_re.match(line) for line in result.stdout.splitlines())
    assert not any(stamp_re.match(line) for line in result.stderr.splitlines())
    (study / "data/input.txt").write_text("later workspace edit")
    assert (directory / "inputs/input.txt").read_text() == "before"
    assert read_yaml(directory / "run.yaml")["artifacts"] == metadata["artifacts"]
    assert (directory / "inputs/input.txt").stat().st_ino != (
        study / "data/input.txt"
    ).stat().st_ino
    record.verify()


def test_clean_committed_script_omits_diff_patch(repo: Path) -> None:
    entry = repo / "exp/2026/11/15/example/src/10-run.py"
    entry.parent.mkdir(parents=True)
    entry.write_text(
        """from liblaf import cherries
def main():
    cherries.output("result.txt").write_text("clean")
if __name__ == "__main__":
    cherries.run(main)
"""
    )
    git(repo, "add", str(entry))
    git(repo, "commit", "-m", "add script")
    git(repo, "push", "origin", "main")
    execute(repo, entry.read_text())
    (record,) = LocalStore(repo).runs()
    directory = record.dir
    assert [p.name for p in (directory / "src").iterdir()] == ["10-run.py"]
    record.verify()


def test_feature_branch_records_head_and_durable_base_commit(repo: Path) -> None:
    base = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-b", "study/branch-exp")
    entry = repo / "exp/2026/11/15/example/src/10-run.py"
    entry.parent.mkdir(parents=True)
    entry.write_text(
        """from liblaf import cherries
def main():
    cherries.output("result.txt").write_text("branch")
if __name__ == "__main__":
    cherries.run(main)
"""
    )
    git(repo, "add", str(entry))
    git(repo, "commit", "-m", "branch script")
    head = git(repo, "rev-parse", "HEAD")

    execute(repo, entry.read_text())
    (record,) = LocalStore(repo).runs()
    directory = record.dir
    metadata = record.metadata
    assert metadata["source"] == {
        "entry": "exp/2026/11/15/example/src/10-run.py",
        "base": base,
        "head": head,
    }
    assert (directory / "src/diff.patch").is_file()
    assert (
        "exp/2026/11/15/example/src/10-run.py"
        in (directory / "src/diff.patch").read_text()
    )
    record.verify()


def test_registered_directories_have_relative_file_manifests(repo: Path) -> None:
    study = repo / "exp/2026/11/15/example"
    source = study / "data/meshes"
    (source / "nested/empty").mkdir(parents=True)
    (source / "nested/model.lfs").write_bytes(b"mesh source")
    execute(
        repo,
        """from pathlib import Path
from liblaf import cherries

class Config(cherries.BaseConfig):
    meshes: Path = Path("meshes")

def main(cfg: Config):
    export = cherries.output("export")
    assert (cherries.input(cfg.meshes) / "nested/model.lfs").read_bytes() == b"mesh source"
    cherries.output("wholly-empty").mkdir()
    (export / "nested/empty").mkdir(parents=True)
    (export / "nested/result.lfs").write_bytes(b"computed mesh")
    (export / "empty.bin").write_bytes(b"")

if __name__ == "__main__":
    cherries.run(main)
""",
    )
    (record,) = LocalStore(repo).runs()
    directory = record.dir
    assert (study / "data/export/nested/result.lfs").read_bytes() == b"computed mesh"
    assert (study / "data/export/empty.bin").read_bytes() == b""
    _assert_artifacts(
        directory,
        {
            "inputs": {"meshes/nested/model.lfs": b"mesh source"},
            "outputs": {
                "export/nested/result.lfs": b"computed mesh",
                "export/empty.bin": b"",
            },
        },
    )
    for role in ("inputs", "outputs"):
        assert all(
            any(path.iterdir())
            for path in (directory / role).rglob("*")
            if path.is_dir()
        )
    record.verify()


def test_working_directory_merges_outputs_but_input_from_selects_one_run(
    repo: Path,
) -> None:
    execute(
        repo,
        """from liblaf import cherries

with cherries.start():
    cherries.output("pack/a").write_text("first")
    cherries.output("pack/b").write_text("retained")

with cherries.start() as second:
    cherries.output("pack/a").write_text("second")

with cherries.start():
    working = cherries.input("pack")
    snapshot = cherries.input_from(second.id, "pack")
    assert (working / "a").read_text() == (snapshot / "a").read_text() == "second"
    assert (working / "b").read_text() == "retained"
    assert not (snapshot / "b").exists()
""",
    )
    consumer, second, _ = LocalStore(repo).runs()
    consumer.verify()
    assert set(consumer.metadata["artifacts"]["inputs"]) == {
        "pack/a",
        "pack/b",
        f"{second.id}/pack/a",
    }


def test_dynamic_inputs_preserve_first_copy_across_overlapping_paths(
    repo: Path,
) -> None:
    data = repo / "exp/2026/11/15/example/data"
    (data / "batch").mkdir(parents=True)
    (data / "empty").mkdir()
    (data / "batch/value.txt").write_text("84")
    (data / "batch/other.txt").write_text("other")
    execute(
        repo,
        """from pathlib import Path
from liblaf import cherries
from liblaf.cherries._storage import LocalStore

def main():
    assert cherries.input("empty").is_dir()
    source = cherries.input("batch/value.txt")
    result = cherries.output("result.txt")
    (pending,) = LocalStore(Path(__file__).parent).runs(status=cherries.RunStatus.RUNNING)
    assert (pending.dir / "inputs/batch/value.txt").read_text() == "84"
    pending.verify()
    result.write_text("intermediate")
    assert (pending.dir / "outputs/result.txt").read_text() == "intermediate"
    assert not (Path(__file__).parent.parent / "data/result.txt").exists()
    # A later registration must never replace an earlier snapshot.
    original = Path(__file__).parents[1] / "data/batch/value.txt"
    replacement = original.with_suffix(".new")
    replacement.write_text("changed")
    replacement.replace(original)
    assert cherries.input("batch") / "value.txt" == source
    assert cherries.input(original) == source
    result.write_text(str(int(source.read_text()) + 1))

cherries.run(main)
""",
    )
    (record,) = LocalStore(repo).runs()
    assert (data / "result.txt").read_text() == "85"
    _assert_artifacts(
        record.dir,
        {
            "inputs": {"batch/value.txt": b"84", "batch/other.txt": b"other"},
            "outputs": {"result.txt": b"85"},
        },
    )
    record.verify()


def test_missing_inputs_fail_at_registration_and_allow_retry(
    repo: Path,
) -> None:
    execute(
        repo,
        """import sys
from pathlib import Path
from liblaf import cherries

source = Path(__file__).parent.parent / "data/source.txt"
streams = sys.stdout, sys.stderr
try:
    cherries.run(lambda: cherries.input("source.txt"))
except FileNotFoundError as error:
    assert "source.txt" in str(error)
else:
    raise AssertionError("Missing input accepted")
assert streams == (sys.stdout, sys.stderr)

source.parent.mkdir(exist_ok=True)
source.write_text("ready")
run = cherries.start()
assert cherries.input("source.txt") == run.dir / "inputs/source.txt"
try:
    cherries.input("missing.txt")
except FileNotFoundError as error:
    assert "missing.txt" in str(error)
else:
    raise AssertionError("Missing dynamic input accepted")
source.unlink()
assert cherries.input("source.txt").read_text() == "ready"
cherries.end()
""",
    )
    store = LocalStore(repo)
    (saved,) = store.runs()
    _assert_artifacts(saved.dir, {"inputs": {"source.txt": b"ready"}})
    saved.verify()
    (incomplete,) = store.runs(status=cherries.RunStatus.FAILED)
    assert incomplete.metadata["time"]["end"] is not None
    assert "source.txt" in (incomplete.dir / "logs/root.log").read_text()
    incomplete.verify()


def test_only_the_resolved_config_input_is_registered_per_run(repo: Path) -> None:
    execute(
        repo,
        """from pathlib import Path
from liblaf import cherries

class Config(cherries.BaseConfig):
    source: Path = Path("missing-default.txt")

count = 0

def main(cfg: Config):
    global count
    count += 1
    out = cherries.output("result.txt")
    if count == 1:
        cherries.output("first-only.txt").write_text("once")
    out.write_text(cherries.input(cfg.source).read_text())

source = Path(__file__).parent.parent / "data/source.txt"
source.parent.mkdir(parents=True, exist_ok=True)
source.write_text("first")
cherries.run(main)
source.unlink()
source.with_name("second.txt").write_text("second")
cherries.run(main, config=Config(source=Path("second.txt")))
""",
        args=("--source", "source.txt"),
    )
    second, first = LocalStore(repo).runs()
    assert first.metadata["params"]["source"] == "source.txt"
    assert second.metadata["params"]["source"] == "second.txt"
    assert (repo / "exp/2026/11/15/example/data/result.txt").read_text() == "second"
    _assert_artifacts(
        first.dir,
        {
            "inputs": {"source.txt": b"first"},
            "outputs": {"result.txt": b"first", "first-only.txt": b"once"},
        },
    )
    _assert_artifacts(
        second.dir,
        {
            "inputs": {"second.txt": b"second"},
            "outputs": {"result.txt": b"second"},
        },
    )
    assert first.id < second.id


def test_registered_directories_reject_symlinks_in_outputs(repo: Path) -> None:
    result = execute(
        repo,
        """from liblaf import cherries

def main():
    directory = cherries.output("results")
    directory.mkdir()
    scratch = cherries.tmp("scratch.txt")
    scratch.write_text("debug only")
    (directory / "leak").symlink_to(scratch)

cherries.run(main)
""",
        check=False,
    )
    assert result.returncode != 0
    assert "Symlink" in result.stderr
    local = LocalStore(repo)
    assert not local.runs()
    (failed,) = local.runs(status=cherries.RunStatus.FAILED)
    assert not (repo / "exp/2026/11/15/example/data/results/leak").exists()
    assert failed.dir.suffix == ".tmp"


def test_outputs_are_isolated_from_workspace_edits_during_sync(
    repo: Path,
) -> None:
    execute(
        repo,
        """from pathlib import Path
from liblaf import cherries
from liblaf.cherries import _io

original_copy = _io._copy_file

def copy(source, destination):
    original_copy(source, destination)
    if destination.name == "result.txt":
        destination.write_bytes(b"later workspace edit")

_io._copy_file = copy

def main():
    cherries.output("result.txt").write_bytes(b"completed result")

if __name__ == "__main__":
    cherries.run(main)
""",
    )
    (record,) = LocalStore(repo).runs()
    directory = record.dir
    assert (
        repo / "exp/2026/11/15/example/data/result.txt"
    ).read_bytes() == b"later workspace edit"
    _assert_artifacts(directory, {"outputs": {"result.txt": b"completed result"}})
    record.verify()


def test_failure_preserves_unfinished_record_and_original_exception(repo: Path) -> None:
    previous = repo / "exp/2026/11/15/example/data/partial.txt"
    previous.parent.mkdir(parents=True)
    previous.write_text("previous result")
    result = execute(
        repo,
        """from liblaf import cherries
def main():
    cherries.output("partial.txt").write_text("partial")
    cherries.output("not-yet-created.txt")
    cherries.log_metric("loss", 1.0)
    raise ValueError("experiment failed")
if __name__ == "__main__":
    cherries.run(main)
""",
        check=False,
    )
    assert result.returncode != 0
    assert "ValueError: experiment failed" in result.stderr
    store = LocalStore(repo)
    assert not store.runs()
    (run,) = store.runs(status=cherries.RunStatus.FAILED)
    assert run.dir.suffix == ".tmp"
    assert f"Cherries run failed: {run.id}" in result.stderr
    assert f"{run.id}.tmp" not in result.stderr
    assert "Cherries saved" not in result.stderr
    assert (run.dir / "outputs/partial.txt").read_text() == "partial"
    assert previous.read_text() == "previous result"
    assert "experiment failed" in (run.dir / "logs/stderr.log").read_text()
    assert "experiment failed" in (run.dir / "logs/root.log").read_text()
    assert run.metadata["source"]["base"]
    assert run.metadata["source"]["head"]
    assert run.metadata["source"]["entry"] == "exp/2026/11/15/example/src/10-run.py"
    assert set(run.metadata) == FIELDS
    _assert_artifacts(run.dir, {"outputs": {"partial.txt": b"partial"}})
    run.verify()


def test_manual_start_end_and_no_metrics_or_config(repo: Path) -> None:
    execute(
        repo,
        """from liblaf import cherries
if __name__ == "__main__":
    active = cherries.start(params={"n": 42})
    assert active is cherries.active_run()
    assert active.dir.suffix == ".tmp"
    cherries.output("result.txt").write_text("42")
    cherries.end()
    assert active.dir.suffix != ".tmp"
    assert (active.dir / "outputs/result.txt").read_text() == "42"
    print("restored stdout")
""",
    )
    (record,) = (repo / "cherries/runs").glob("*/*/*/*/run.yaml")
    directory = record.parent
    assert read_yaml(directory / "run.yaml")["params"] == {"n": 42}
    _assert_artifacts(directory, {"outputs": {"result.txt": b"42"}})
    assert {p.name for p in directory.iterdir()} == {
        "run.yaml",
        "logs",
        "src",
        "outputs",
    }
    assert {p.name for p in (directory / "logs").iterdir()} == {
        "stdout.log",
        "stderr.log",
        "root.log",
    }
    assert hasattr(cherries, "ActiveRun")
    assert hasattr(cherries, "Run")
    assert hasattr(cherries, "active_run")
    assert hasattr(cherries, "get_run")
    assert not hasattr(cherries, "last_run")
    assert not hasattr(cherries, "Input")
    assert not hasattr(cherries, "Store")
    assert not hasattr(cherries, "fig")
    assert not hasattr(cherries, "upload")


def test_source_captured_at_start_and_ignores_midrun_edits_or_lfs(repo: Path) -> None:
    (repo / ".gitattributes").write_text("*.bin filter=lfs diff=lfs merge=lfs -text\n")
    (repo / "helper.py").write_text("VALUE = 1\n")
    git(repo, "add", ".gitattributes", "helper.py")
    git(repo, "commit", "-m", "lfs rule and helper")
    git(repo, "push", "origin", "main")

    # Pre-existing dirty LFS fails fast at start() before running main() or creating .tmp.
    (repo / "dirty.bin").write_bytes(b"uncommitted lfs")
    result = execute(
        repo,
        """from liblaf import cherries
def main():
    raise AssertionError("main should not run when preflight fails")
if __name__ == "__main__":
    cherries.run(main)
""",
        check=False,
    )
    assert result.returncode != 0
    assert "Dirty Git LFS" in result.stderr
    assert not (repo / "cherries").exists()
    (repo / "dirty.bin").unlink()

    # Mid-run source edits and dirty LFS do not alter the snapshot captured at start().
    execute(
        repo,
        """from pathlib import Path
from liblaf import cherries
def main():
    repo_root = Path(__file__).resolve().parents[6]
    (repo_root / "helper.py").write_text("VALUE = 999\\n")
    (repo_root / "midrun.bin").write_bytes(b"created mid-run")
    Path(__file__).write_text("# mutated mid-run\\n")
    cherries.output("result.txt").write_text("done")
if __name__ == "__main__":
    cherries.run(main)
""",
    )
    (record,) = LocalStore(repo).runs()
    patch = (record.dir / "src/diff.patch").read_text()
    assert "diff --git a/helper.py" not in patch
    assert (record.dir / "src/10-run.py").read_text() != "# mutated mid-run\n"
    record.verify()


@pytest.mark.parametrize(
    "mode", ["automatic", "manual", "failure", "recording-failure"]
)
@pytest.mark.parametrize(
    ("start_time", "end_time", "collection_time", "date_path"),
    [
        (
            "2026-01-02T00:01:00+08:00",
            "2026-01-03T00:03:12+08:00",
            "2026-01-03T00:59:00+08:00",
            "2026/01/02",
        ),
        (
            "2026-12-31T23:59:00-09:30",
            "2027-01-01T00:03:12-09:30",
            "2027-01-01T00:59:00-09:30",
            "2026/12/31",
        ),
    ],
    ids=["positive-offset-near-midnight", "negative-offset-year-end"],
)
def test_lifecycle_times_exclude_artifact_collection(
    repo: Path,
    mode: str,
    start_time: str,
    end_time: str,
    collection_time: str,
    date_path: str,
) -> None:
    result = execute(
        repo,
        f"""from pathlib import Path
from liblaf import cherries
from liblaf.cherries import _io, _runtime
from liblaf.cherries._io import read_yaml
from liblaf.cherries._storage import LocalStore

clock = {{"value": {start_time!r}}}
_runtime.now = lambda: clock["value"]
repo = Path(__file__).resolve().parents[6]
original_identity = _io.identity
original_copy = _io._copy_file

def timed_identity(path):
    clock["value"] = {collection_time!r}
    pending = next((repo / "cherries/runs").glob("*/*/*/*.tmp/run.yaml"))
    assert read_yaml(pending)["time"]["end"] == {end_time!r}
    return original_identity(path)

def copy(source, destination):
    clock["value"] = {collection_time!r}
    original_copy(source, destination)

_io.identity = timed_identity
_io._copy_file = copy

def main():
    result = cherries.output("result.txt")
    pending = next((repo / "cherries/runs").glob("*/*/*/*.tmp/run.yaml"))
    metadata = read_yaml(pending)
    assert pending.parent == repo / "cherries/runs" / {date_path!r} / (metadata["id"] + ".tmp")
    assert metadata["time"] == {{"start": {start_time!r}, "end": None}}
    assert metadata["source"]["entry"] == "exp/2026/11/15/example/src/10-run.py"
    assert metadata["artifacts"] == {{"inputs": {{}}, "outputs": {{}}}}
    LocalStore(repo).get(pending.parent).verify()
    if {mode!r} != "recording-failure":
        result.write_text("result")
    clock["value"] = {end_time!r}
    if {mode!r} == "failure":
        raise ValueError("experiment failed")

if __name__ == "__main__":
    if {mode!r} == "manual":
        cherries.start()
        main()
        cherries.end()
    else:
        cherries.run(main)
""",
        check=False,
    )
    assert (result.returncode == 0) == (mode in {"automatic", "manual"})
    (record,) = (repo / "cherries/runs").glob("*/*/*/*/run.yaml")
    directory = record.parent
    data = read_yaml(record)
    assert data["time"] == {"start": start_time, "end": end_time}
    unfinished = mode in {"failure", "recording-failure"}
    expected_name = data["id"] + (".tmp" if unfinished else "")
    assert directory == repo / "cherries/runs" / date_path / expected_name
    if not unfinished:
        assert not (directory.parent / (data["id"] + ".tmp")).exists()


def test_tmp_is_workspace_only_and_cannot_escape_its_root(repo: Path) -> None:
    study = repo / "exp/2026/11/15/example"
    temporary = study / "tmp/debug/nested.txt"
    temporary.parent.mkdir(parents=True)
    temporary.write_text("tracked intermediate")
    git(repo, "add", "--force", str(temporary))
    git(repo, "commit", "-m", "tracked intermediate")
    git(repo, "push", "origin", "main")
    execute(
        repo,
        """from pathlib import Path
from liblaf import cherries

class Config(cherries.BaseConfig):
    intermediate: Path = cherries.tmp("debug/nested.txt")

def main(cfg: Config):
    study = Path(__file__).resolve().parent.parent
    assert cfg.intermediate == study / "tmp/debug/nested.txt"
    assert cherries.tmp(cfg.intermediate) == cfg.intermediate
    cfg.intermediate.write_text("updated intermediate")
    cherries.tmp("new/deep/intermediate.txt").write_text("new intermediate")
    (study / "tmp/link").symlink_to(study / "data", target_is_directory=True)
    for path in (".", "../data/escaped.txt", study / "data/escaped.txt", "link/escaped.txt"):
        try:
            cherries.tmp(path)
        except ValueError:
            pass
        else:
            raise AssertionError(f"tmp accepted an escaping path: {path}")
    for fn in (cherries.input, cherries.output):
        try:
            fn(".")
        except ValueError:
            pass
        else:
            raise AssertionError(f"{fn.__name__} accepted root directory")
    cherries.output("result.txt").write_text("saved result")

if __name__ == "__main__":
    cherries.run(main)
""",
    )
    (record,) = LocalStore(repo).runs()
    directory = record.dir
    _assert_artifacts(directory, {"outputs": {"result.txt": b"saved result"}})
    assert temporary.read_text() == "updated intermediate"
    assert not (directory / "tmp").exists()
    patch = (directory / "src/diff.patch").read_text()
    script_rel = "exp/2026/11/15/example/src/10-run.py"
    headers = [line for line in patch.splitlines() if line.startswith("diff --git ")]
    assert headers == [f"diff --git a/{script_rel} b/{script_rel}"]
    record.verify()


@pytest.mark.parametrize("debug", [False, True])
def test_run_returns_main_result_with_and_without_config(
    repo: Path, monkeypatch: pytest.MonkeyPatch, *, debug: bool
) -> None:
    if debug:
        monkeypatch.setenv("DEBUG", "1")
    result = execute(
        repo,
        """from liblaf import cherries

class Config(cherries.BaseConfig):
    value: int = 21

def main(cfg: Config) -> int:
    print("experiment output")
    return cfg.value * 2

assert cherries.run(main) == 42
empty = []
assert cherries.run(lambda: empty) is empty
""",
    )
    assert result.stdout == "experiment output\n"
    if debug:
        assert not (repo / "cherries").exists()
    else:
        first, second = LocalStore(repo).runs()
        first.verify()
        second.verify()


@pytest.mark.parametrize("fail", [False, True])
def test_debug_runs_config_once_without_recording_and_keeps_console_output(
    repo: Path, monkeypatch: pytest.MonkeyPatch, *, fail: bool
) -> None:
    monkeypatch.setenv("DEBUG", "1")
    study = repo / "exp/2026/11/15/example"
    (study / "data").mkdir(parents=True)
    (study / "data/input.txt").write_text("input")
    head = git(repo, "rev-parse", "HEAD")
    index = (repo / ".git/index").read_bytes()
    result = execute(
        repo,
        f"""import os
import subprocess
import sys
import uuid
from pathlib import Path
from pydantic import ConfigDict
from liblaf import cherries
from liblaf.cherries import _logs, _runtime

def forbidden(*args, **kwargs):
    raise AssertionError("debug attempted recording")

_runtime._git.root = forbidden
_runtime._git.roots = forbidden
_runtime._git.main_root = forbidden
_runtime._git.project = forbidden
_runtime._git.capture = forbidden
_logs.capture = forbidden
_runtime.copy_input = forbidden
_runtime.index_outputs = forbidden
_runtime.sync_outputs = forbidden
_runtime.write_yaml = forbidden
_runtime.pl.scan_ndjson = forbidden

class Config(cherries.BaseConfig):
    model_config = ConfigDict(arbitrary_types_allowed=True)
    opaque: object = object()
    source: Path = Path("input.txt")
    intermediate: Path = cherries.tmp("debug/nested.txt")

    def model_dump(self, **kwargs):
        raise AssertionError("debug serialized parameters")

calls = 0
original_error = ValueError("original debug failure")

def main(cfg: Config):
    global calls
    calls += 1
    assert isinstance(cfg, Config)
    active = cherries.active_run()
    assert active.debug is True
    assert uuid.UUID(active.id).version == 7
    try:
        _ = active.dir
    except RuntimeError as error:
        assert "DEBUG=1" in str(error)
    else:
        raise AssertionError("DEBUG=1 active_run().dir did not raise")
    source = cherries.input(cfg.source)
    assert source.is_absolute() and source.read_text() == "input"
    assert cherries.input("debug.txt") == source.with_name("debug.txt")
    assert cherries.get_step() == 0
    os.environ["DEBUG"] = "0"
    cherries.set_step(7)
    cherries.log_metric("loss", 1)
    cherries.log_metrics({{"a": 2, "b": 3}}, step=42, timestamp_ms=0)
    assert cherries.get_step() == 7
    cherries.output("nested/result.txt").write_text("debug result")
    cfg.intermediate.write_text("debug intermediate")
    print("python stdout")
    print("python stderr", file=sys.stderr)
    os.write(1, b"native stdout\\n")
    os.write(2, b"native stderr\\n")
    subprocess.run([sys.executable, "-c", "print('subprocess stdout')"], check=True)
    if {fail!r}:
        raise original_error

if __name__ == "__main__":
    try:
        assert cherries.run(main) is None
    except ValueError as error:
        assert error is original_error
        assert calls == 1
        raise
    assert calls == 1
""",
        check=False,
    )
    assert (result.returncode != 0) == fail
    for text in ("python stdout", "native stdout", "subprocess stdout"):
        assert text in result.stdout
    for text in ("python stderr", "native stderr"):
        assert text in result.stderr
    if fail:
        assert "ValueError: original debug failure" in result.stderr
    assert "debug attempted recording" not in result.stderr
    assert not (repo / "cherries").exists()
    assert git(repo, "rev-parse", "HEAD") == head
    assert (repo / ".git/index").read_bytes() == index
    assert (study / "data/nested/result.txt").read_text() == "debug result"
    assert (study / "tmp/debug/nested.txt").read_text() == "debug intermediate"


def test_manual_debug_outside_git_and_next_run_records(
    repo: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("DEBUG", "1")
    outside = tmp_path / "outside-git"
    result = execute(
        outside,
        """import os
from liblaf import cherries

cherries.start(params={"not_serializable": object()})
assert cherries.get_step() == 0
cherries.set_step(9)
os.environ["DEBUG"] = "0"
cherries.log_metrics({"loss": 1})
cherries.output("nested/result.txt").write_text("manual debug")
cherries.tmp("debug/intermediate.txt").write_text("intermediate")
assert cherries.get_step() == 9
cherries.end()
print("manual debug ended")
""",
    )
    assert result.stdout.strip() == "manual debug ended"
    assert not (outside / "cherries").exists()
    execute(
        repo,
        """import os
from liblaf import cherries
cherries.start()
cherries.set_step(9)
cherries.output("debug-only-missing.txt")
cherries.end()
os.environ["DEBUG"] = "0"
def main():
    assert cherries.get_step() == 0
    cherries.output("result.txt").write_text("recorded")
assert cherries.run(main) is None
""",
    )
    (record,) = LocalStore(repo).runs()
    _assert_artifacts(record.dir, {"outputs": {"result.txt": b"recorded"}})


@pytest.mark.parametrize("value", ["0", "true", "01"])
def test_only_exact_debug_one_disables_recording(
    repo: Path, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("DEBUG", value)
    execute(
        repo,
        """import os
from liblaf import cherries
def main():
    os.environ["DEBUG"] = "1"
    cherries.log_metric("recorded", 1)
    cherries.output("result.txt").write_text("recorded")
assert cherries.run(main) is None
""",
    )
    (record,) = LocalStore(repo).runs()
    assert (record.dir / "metrics.parquet").exists()
    _assert_artifacts(record.dir, {"outputs": {"result.txt": b"recorded"}})


def test_lifecycle_helpers_require_an_active_run() -> None:
    with pytest.raises(RuntimeError, match="No active Cherries run"):
        cherries.active_run()
    with pytest.raises(RuntimeError, match="No active Cherries run"):
        cherries.input("input.txt")
    with pytest.raises(RuntimeError, match="No active Cherries run"):
        cherries.input_from("producer", "output.txt")
    with pytest.raises(RuntimeError, match="No active Cherries run"):
        cherries.output("result.txt")
    with pytest.raises(RuntimeError, match="No active Cherries run"):
        cherries.get_step()
    with pytest.raises(RuntimeError, match="No active Cherries run"):
        cherries.end()
    with pytest.raises(RuntimeError, match="No active Cherries run"):
        cherries.log_metrics({})


def test_killed_run_releases_its_lock_without_an_end_time(repo: Path) -> None:
    result = execute(
        repo,
        """import os
import signal
from liblaf import cherries

with cherries.start() as run:
    assert cherries.get_run(run.dir).status == "RUNNING"
    os.kill(os.getpid(), signal.SIGKILL)
""",
        check=False,
    )
    assert result.returncode == -signal.SIGKILL
    (run,) = LocalStore(repo).runs(status=cherries.RunStatus.FAILED)
    assert run.metadata["time"]["end"] is None
    assert run.status is cherries.RunStatus.FAILED


@pytest.mark.parametrize("debug", ["0", "1"])
def test_run_handle_retains_failure_after_exception(
    repo: Path, monkeypatch: pytest.MonkeyPatch, debug: str
) -> None:
    monkeypatch.setenv("DEBUG", debug)
    execute(
        repo,
        """from liblaf import cherries
try:
    with cherries.start() as failed:
        assert failed.status is cherries.RunStatus.RUNNING
        raise ValueError("failed experiment")
except ValueError:
    assert failed.status is cherries.RunStatus.FAILED
with cherries.start() as next_run:
    assert failed.status is cherries.RunStatus.FAILED
assert next_run.status is cherries.RunStatus.FINISHED
""",
    )


def test_start_validation_and_canonical_key_order(repo: Path) -> None:
    # Invalid tags or unserializable params fail before creating cherries/.
    bad_tags = execute(
        repo,
        """from liblaf import cherries
cherries.start(tags="selected")
""",
        check=False,
    )
    assert bad_tags.returncode != 0
    assert "TypeError" in bad_tags.stderr
    assert not (repo / "cherries").exists()

    bad_params = execute(
        repo,
        """from liblaf import cherries
cherries.start(params={"bad": object()})
""",
        check=False,
    )
    assert bad_params.returncode != 0
    assert not (repo / "cherries").exists()

    # description is written in canonical position right after name.
    execute(
        repo,
        """from liblaf import cherries
def main():
    pass
if __name__ == "__main__":
    cherries.run(main, description="ordered", extras={"note": 1})
""",
    )
    (record,) = LocalStore(repo).runs()
    data = record.metadata
    assert list(data) == [
        "id",
        "version",
        "project",
        "name",
        "description",
        "tags",
        "extras",
        "time",
        "source",
        "params",
        "artifacts",
    ]
    assert data["extras"] == {"note": 1}


def test_start_uses_origin_remote_project_and_fails_without_origin_head_or_url(
    repo: Path,
) -> None:
    git(repo, "remote", "set-url", "origin", "git@github.com:liblaf/phace.git")
    execute(
        repo,
        """from liblaf import cherries
def main():
    pass
if __name__ == "__main__":
    cherries.run(main)
""",
    )
    (record,) = LocalStore(repo).runs()
    assert record.metadata["project"] == "phace"

    # An unparseable origin fails before main or any new record.
    git(repo, "remote", "set-url", "origin", "https://github.com/")
    bad_url = execute(
        repo,
        """from liblaf import cherries
def main():
    raise AssertionError("should fail before main")
if __name__ == "__main__":
    cherries.run(main)
""",
        check=False,
    )
    assert bad_url.returncode != 0
    assert "project name" in bad_url.stderr

    # Missing refs/remotes/origin/HEAD fails fast at start().
    git(repo, "remote", "set-url", "origin", "git@github.com:liblaf/phace.git")
    git(repo, "remote", "set-head", "origin", "--delete")
    missing_head = execute(
        repo,
        """from liblaf import cherries
def main():
    raise AssertionError("should fail before main")
if __name__ == "__main__":
    cherries.run(main)
""",
        check=False,
    )
    assert missing_head.returncode != 0
    assert "refs/remotes/origin/HEAD" in missing_head.stderr
    assert [r.id for r in LocalStore(repo).runs(status="ALL")] == [record.id]


def test_worktree_shares_main_repo_storage_and_script_must_be_in_src(
    repo: Path, tmp_path: Path
) -> None:
    worktree = tmp_path / "wt-study"
    git(repo, "worktree", "add", "-b", "study/wt", str(worktree), "HEAD")
    execute(
        worktree,
        """from liblaf import cherries
def main():
    cherries.output("wt.txt").write_text("from worktree")
if __name__ == "__main__":
    cherries.run(main)
""",
    )
    (record,) = LocalStore(repo).runs()
    directory = record.dir
    assert directory.is_relative_to(repo / "cherries/runs")
    assert not (worktree / "cherries").exists()
    assert LocalStore(worktree).get(directory.name).dir == directory
    assert LocalStore(repo).get(directory.name).dir == directory
    assert (
        worktree / "exp/2026/11/15/example/data/wt.txt"
    ).read_text() == "from worktree"
    assert not (repo / "exp/2026/11/15/example/data/wt.txt").exists()

    git(repo, "worktree", "remove", "--force", str(worktree))
    assert directory.is_dir()
    LocalStore(repo).get(directory.name).verify()
    execute(
        repo,
        f"""from liblaf import cherries
with cherries.start():
    source = cherries.input_from({record.id!r}, "wt.txt")
    assert source.read_text() == "from worktree"
""",
    )

    # Scripts outside a direct src/ directory fail fast.
    for bad_rel in (
        "exp/2026/11/15/example/run.py",
        "exp/2026/11/15/example/src/sub/run.py",
    ):
        failed = execute(
            repo,
            "from liblaf import cherries\ncherries.run(lambda: None)\n",
            entry_rel=bad_rel,
            cwd=repo,
            check=False,
        )
        assert failed.returncode != 0
        assert "src/" in failed.stderr


def test_symlinked_study_data_root(repo: Path, tmp_path: Path) -> None:
    external_data = tmp_path / "external-data"
    external_data.mkdir()
    (external_data / "input.txt").write_text("from symlinked data")
    study = repo / "exp/2026/11/15/example"
    study.mkdir(parents=True)
    (study / "data").symlink_to(external_data, target_is_directory=True)

    execute(
        repo,
        """from pathlib import Path
from liblaf import cherries

class Config(cherries.BaseConfig):
    source: Path = Path("input.txt")

def main(cfg: Config):
    cherries.output("out.txt").write_text(cherries.input(cfg.source).read_text() + "!")

if __name__ == "__main__":
    cherries.run(main)
""",
    )
    (record,) = LocalStore(repo).runs()
    directory = record.dir
    assert (external_data / "out.txt").read_text() == "from symlinked data!"
    _assert_artifacts(
        directory,
        {
            "inputs": {"input.txt": b"from symlinked data"},
            "outputs": {"out.txt": b"from symlinked data!"},
        },
    )
    record.verify()


def test_metrics_validation_is_atomic(repo: Path) -> None:
    execute(
        repo,
        """from liblaf import cherries

def main():
    cherries.log_metric("ok", 1.5)
    for bad in (
        lambda: cherries.set_step(True),
        lambda: cherries.log_metric("flag", True),
        lambda: cherries.log_metric("numeric string", "3.14"),
        lambda: cherries.log_metrics({"good": 1.0, "bad": True}),
        lambda: cherries.log_metric("step", 1.0, step=True),
        lambda: cherries.log_metric("ts", 1.0, timestamp_ms=True),
    ):
        try:
            bad()
        except TypeError:
            pass
        else:
            raise AssertionError("Expected TypeError")
    for bad in (
        lambda: cherries.set_step(2**63),
        lambda: cherries.log_metric("step", 1.0, step=-(2**63) - 1),
        lambda: cherries.log_metric("ts", 1.0, timestamp_ms=2**63),
    ):
        try:
            bad()
        except ValueError:
            pass
        else:
            raise AssertionError("Expected Int64 range check")
    assert cherries.get_step() == 0

if __name__ == "__main__":
    cherries.run(main)
""",
    )
    (record,) = LocalStore(repo).runs()
    frame = pl.read_parquet(record.dir / "metrics.parquet")
    assert frame["key"].to_list() == ["ok"]


def test_missing_output_preserves_logs_metrics_and_other_outputs(repo: Path) -> None:
    previous = repo / "exp/2026/11/15/example/data/b.txt"
    previous.parent.mkdir(parents=True)
    previous.write_text("previous result")
    failed = execute(
        repo,
        """from liblaf import cherries
def main():
    cherries.output("a.txt").write_text("present")
    cherries.output("b.txt")
    cherries.output("c.txt").write_text("last")
    cherries.log_metric("progress", 1.0)
if __name__ == "__main__":
    cherries.run(main)
""",
        check=False,
    )
    assert failed.returncode != 0
    assert "FileNotFoundError" in failed.stderr
    assert "b.txt" in failed.stderr
    assert previous.read_text() == "previous result"
    (unfinished,) = LocalStore(repo).runs(status=cherries.RunStatus.FAILED)
    for name in ("stderr.log", "root.log"):
        log = (unfinished.dir / "logs" / name).read_text()
        assert "FileNotFoundError" in log
        assert "Missing declared outputs: b.txt" in log
    _assert_artifacts(
        unfinished.dir, {"outputs": {"a.txt": b"present", "c.txt": b"last"}}
    )
    assert unfinished.metadata["source"]["entry"].endswith("10-run.py")
    assert (unfinished.dir / "metrics.parquet").is_file()
    unfinished.verify()


def test_sequential_runs_preserve_caller_handlers_and_manual_crash_exits_cleanly(
    repo: Path,
) -> None:
    # Two sequential runs in one process isolate root.log and preserve caller handlers.
    execute(
        repo,
        """import logging
from liblaf import cherries

records: list[str] = []

class MemoryHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        records.append(record.getMessage())

handler = MemoryHandler()
logging.getLogger().addHandler(handler)
logging.getLogger().setLevel(logging.INFO)

def first():
    logging.getLogger().info("first-only")

def second():
    logging.getLogger().info("second-only")

cherries.run(first)
cherries.run(second)
assert handler in logging.getLogger().handlers
logging.getLogger().info("after-runs")
assert records == ["after-runs"]
""",
    )
    second, first = LocalStore(repo).runs()
    first_log = (first.dir / "logs/root.log").read_text()
    second_log = (second.dir / "logs/root.log").read_text()
    assert "first-only" in first_log
    assert "second-only" not in first_log
    assert "second-only" in second_log
    assert "first-only" not in second_log

    # Manual start() followed by an uncaught crash must exit promptly (daemon tee).
    crashed = execute(
        repo,
        """from liblaf import cherries
cherries.start()
raise RuntimeError("manual crash without end")
""",
        check=False,
        timeout=15,
    )
    assert crashed.returncode != 0
    assert "manual crash without end" in crashed.stderr


def test_end_drains_pending_logs_without_waiting_for_inherited_writers(
    repo: Path,
) -> None:
    result = execute(
        repo,
        """import os
import sys
from liblaf import cherries

cherries.start()
# A worker may keep an inherited copy of a pipe open past the end of main().
writers = [os.dup(1), os.dup(2)]
print("x" * 100000)
print("last stderr", file=sys.stderr, end="")
cherries.end()
for fd in writers:
    os.close(fd)
print("after capture")
""",
    )
    (saved,) = LocalStore(repo).runs()
    lines = (saved.dir / "logs/stdout.log").read_text().splitlines()
    assert len(lines) == 1
    assert lines[0].endswith("x" * 100000)
    assert "last stderr" in (saved.dir / "logs/stderr.log").read_text()
    assert result.stdout.endswith("after capture\n")


def test_log_write_failure_keeps_tmp_and_restores_streams_for_next_run(
    repo: Path,
) -> None:
    result = execute(
        repo,
        """import sys
from liblaf import cherries
from liblaf.cherries import _logs

original = _logs._write_prefixed
streams = sys.stdout, sys.stderr
def fail(*args, **kwargs):
    raise OSError("log disk full")

_logs._write_prefixed = fail
try:
    cherries.run(lambda: print("x" * 100000))
except OSError as error:
    assert "log disk full" in str(error)
else:
    raise AssertionError("Published a run with incomplete logs")
finally:
    _logs._write_prefixed = original
assert (sys.stdout, sys.stderr) == streams
cherries.run(lambda: print("next run"))
""",
    )
    local = LocalStore(repo)
    assert len(local.runs(status=cherries.RunStatus.FAILED)) == 1
    (saved,) = local.runs()
    assert "next run" in (saved.dir / "logs/stdout.log").read_text()
    assert result.stdout.endswith("next run\n")


def test_base_config_cli_parsing_and_explicit_config_override(repo: Path) -> None:
    script = """from liblaf import cherries

class Config(cherries.BaseConfig):
    learning_rate: float = 0.01
    use_cache: bool = True
    arm: str = "base"

def main(cfg: Config) -> tuple[float, bool, str]:
    cherries.output("summary.txt").write_text(f"{cfg.arm}:{cfg.learning_rate}:{cfg.use_cache}")
    return (cfg.learning_rate, cfg.use_cache, cfg.arm)

if __name__ == "__main__":
    cherries.run(main)
"""
    # --help exits cleanly before start(), leaving no cherries/ directory behind.
    help_run = execute(repo, script, args=["--help"])
    assert "--learning-rate" in help_run.stdout
    assert "--no-use-cache" in help_run.stdout
    assert not (repo / "cherries").exists()

    # Invalid CLI flag also fails before start(), leaving no .tmp directory.
    bad_cli = execute(repo, script, args=["--unknown-flag", "1"], check=False)
    assert bad_cli.returncode != 0
    assert not (repo / "cherries").exists()

    # Valid CLI flags populate Config and run.yaml params.
    execute(
        repo,
        script,
        args=["--learning-rate", "0.25", "--no-use-cache", "--arm", "K5"],
    )
    (record,) = LocalStore(repo).runs()
    assert record.metadata["params"] == {
        "learning_rate": 0.25,
        "use_cache": False,
        "arm": "K5",
    }
    assert (record.dir / "outputs/summary.txt").read_text() == "K5:0.25:False"
    record.verify()

    # Explicit config= skips sys.argv and supports multi-run loops; direct Config() ignores sys.argv.
    execute(
        repo,
        """from liblaf import cherries

class Config(cherries.BaseConfig):
    arm: str = "base"

def main(cfg: Config) -> str:
    cherries.output("arm.txt").write_text(cfg.arm)
    return cfg.arm

assert Config().arm == "base"
assert cherries.run(main, config=Config(arm="A")) == "A"
assert cherries.run(main, config=Config(arm="B")) == "B"
""",
        args=["--unrelated-flag", "ignored"],
    )
    runs = LocalStore(repo).runs()
    assert [r.metadata["params"]["arm"] for r in runs[:2]] == ["B", "A"]


def test_input_allows_external_paths_and_rejects_name_collisions(
    repo: Path, tmp_path: Path
) -> None:
    ext_a = tmp_path / "upstream-a"
    ext_b = tmp_path / "upstream-b"
    ext_a.mkdir()
    ext_b.mkdir()
    (ext_a / "pack.bin").write_bytes(b"pack-A")
    (ext_b / "pack.bin").write_bytes(b"pack-B")
    bundle = tmp_path / "shared-bundle"
    (bundle / "sub").mkdir(parents=True)
    (bundle / "sub/mesh.txt").write_text("mesh-v1")

    execute(
        repo,
        f"""from pathlib import Path
import pytest
from liblaf import cherries

def main():
    a = cherries.input(Path({str(ext_a / "pack.bin")!r}))
    other = Path({str(ext_b / "pack.bin")!r})
    with pytest.raises(ValueError, match="conflict"):
        cherries.input(other)
    b = cherries.input(other, name="alt/pack.bin")
    d = cherries.input(Path({str(bundle)!r}), name="bundle")
    inputs = cherries.active_run().dir / "inputs"
    assert a == inputs / "pack.bin"
    assert b == inputs / "alt/pack.bin"
    assert d == inputs / "bundle"
    assert a.read_bytes() == b"pack-A"
    assert b.read_bytes() == b"pack-B"
    assert (d / "sub/mesh.txt").read_text() == "mesh-v1"
    for name in ("pack.bin/mesh.txt", "bundle"):
        with pytest.raises(ValueError, match="file/directory conflict"):
            cherries.input(other, name=name)
    cherries.output("ok.txt").write_text("ok")

if __name__ == "__main__":
    cherries.run(main)
""",
    )
    (record,) = LocalStore(repo).runs()
    _assert_artifacts(
        record.dir,
        {
            "inputs": {
                "pack.bin": b"pack-A",
                "alt/pack.bin": b"pack-B",
                "bundle/sub/mesh.txt": b"mesh-v1",
            },
            "outputs": {"ok.txt": b"ok"},
        },
    )
    record.verify()


def test_end_logs_unregistered_outputs_before_raising(repo: Path) -> None:
    execute(
        repo,
        """import pytest
from liblaf import cherries

cherries.start()
cherries.log_metric("loss", 0.5)
out = cherries.output("registered.txt")
out.write_text("ok")
(out.parent / "stray.txt").write_text("unregistered")
with pytest.raises(ValueError, match="Unregistered files"):
    cherries.end()
""",
    )
    (failed,) = LocalStore(repo).runs(status=cherries.RunStatus.FAILED)
    assert "stray.txt" in (failed.dir / "logs/stderr.log").read_text()
    assert not (failed.dir / "metrics.jsonl").exists()
    assert pl.read_parquet(failed.dir / "metrics.parquet")["key"].to_list() == ["loss"]
    assert not (repo / "exp/2026/11/15/example/data/registered.txt").exists()


def test_concurrent_runs_isolate_outputs(repo: Path) -> None:
    study = repo / "exp/2026/11/15/example"
    entry = study / "src/10-run.py"
    entry.parent.mkdir(parents=True)
    entry.write_text(
        """import time
from liblaf import cherries

class Config(cherries.BaseConfig):
    label: str = "a"

def main(cfg: Config):
    out = cherries.output("result.txt")
    out.write_text(cfg.label)
    time.sleep(0.15)
    assert out.read_text() == cfg.label

if __name__ == "__main__":
    cherries.run(main)
"""
    )
    env = python_env()
    p1 = subprocess.Popen(
        [sys.executable, str(entry), "--label", "arm-1"],
        cwd=repo.parent,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    p2 = subprocess.Popen(
        [sys.executable, str(entry), "--label", "arm-2"],
        cwd=repo.parent,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    out1, err1 = p1.communicate(timeout=30)
    out2, err2 = p2.communicate(timeout=30)
    assert p1.returncode == 0, out1 + err1
    assert p2.returncode == 0, out2 + err2
    completed = LocalStore(repo).runs()
    assert len(completed) == 2
    by_label = {
        r.metadata["params"]["label"]: (r.dir / "outputs/result.txt").read_text()
        for r in completed
    }
    assert by_label == {"arm-1": "arm-1", "arm-2": "arm-2"}
    assert (study / "data/result.txt").read_text() in {"arm-1", "arm-2"}


def test_active_run_context_manager_and_public_get_run(repo: Path) -> None:
    execute(
        repo,
        """from liblaf import cherries

with cherries.start(name="first", tags=["upstream"]) as run:
    assert run is cherries.active_run()
    assert run.status is cherries.RunStatus.RUNNING
    assert cherries.get_run(run.id).dir == run.dir
    assert cherries.get_run(run.id).status is cherries.RunStatus.RUNNING
    assert cherries.get_run(run.dir).status is cherries.RunStatus.RUNNING
    assert run.debug is False
    assert run.dir.suffix == ".tmp"
    cherries.output("artifact.txt").write_text("payload")
    first_id = run.id

assert run.dir.suffix != ".tmp"
assert run.dir.name == first_id

loaded = cherries.get_run(first_id)
assert loaded.id == first_id
assert loaded.dir == run.dir
assert run.status is loaded.status is cherries.RunStatus.FINISHED
assert loaded.metadata["tags"] == ["upstream"]
loaded.verify()

# Consume upstream output directly via get_run() + external cherries.input() to preserve lineage.
with cherries.start(name="second") as second:
    upstream = cherries.input(loaded.dir / "outputs/artifact.txt")
    cherries.output("downstream.txt").write_text(upstream.read_text() + "!")

second_loaded = cherries.get_run(second.id)
assert second_loaded.metadata["artifacts"]["inputs"]["artifact.txt"]["sha256"] == (
    loaded.metadata["artifacts"]["outputs"]["artifact.txt"]["sha256"]
)
""",
    )
    store = LocalStore(repo)
    second, first = store.runs()
    assert [m["id"] for m in store.lineage([second.id])] == [second.id, first.id]
    loaded_from_repo = cherries.get_run(first.id, repo=repo)
    assert loaded_from_repo.dir == first.dir
    assert loaded_from_repo.metadata["name"] == "first"


def test_input_from_selects_verified_files_and_tracks_the_producer(
    repo: Path, saved: Path
) -> None:
    store = LocalStore(repo)
    make_run(store, "another", outputs={"result.txt": b"another result"})
    make_run(store, "duplicate", outputs={"other.txt": b"shared contents"})
    upstream = store.get(saved)
    outputs = upstream.metadata["artifacts"]["outputs"]
    digest = outputs["result.txt"]["sha256"]
    execute(
        repo,
        f"""from pathlib import Path
from liblaf import cherries

with cherries.start(name="consumer") as run:
    first = cherries.input_from({saved.name!r}, "result.txt", {digest!r})
    other = cherries.input_from("another", "result.txt")
    assert first == run.dir / "inputs" / {saved.name!r} / "result.txt"
    assert first.read_text() == "shared contents"
    assert other.read_text() == "another result"
    tree = cherries.input_from({saved.name!r}, Path("bundle"))
    assert (tree / "nested/data.bin").read_bytes() == b"tree data"
    assert cherries.input_from({saved.name!r}, "bundle/nested/data.bin") == tree / "nested/data.bin"
    cherries.get_run(run.dir).verify()
""",
    )
    (consumer,) = store.list_metadata(search="consumer")
    assert consumer["artifacts"]["inputs"] == {
        f"{saved.name}/result.txt": {**outputs["result.txt"], "from_run": saved.name},
        f"{saved.name}/bundle/nested/data.bin": {
            **outputs["bundle/nested/data.bin"],
            "from_run": saved.name,
        },
        "another/result.txt": {
            **store.show("another")["artifacts"]["outputs"]["result.txt"],
            "from_run": "another",
        },
    }
    child = store.get(consumer["id"])
    child.verify()
    assert {row["id"] for row in store.lineage([child.id])} == {
        saved.name,
        "another",
        child.id,
    }
    assert store.prune([child.id], dry_run=True)["remove"] == ["duplicate"]
    upstream.remove()
    child.verify()
    with pytest.raises(FileNotFoundError, match="Missing upstream run"):
        store.prune([child.id], dry_run=True)


def test_input_from_rejects_invalid_selections_before_registration(
    repo: Path, saved: Path
) -> None:
    (saved / "outputs/stray.txt").write_text("not registered")
    execute(
        repo,
        f"""import pytest
from liblaf import cherries

upstream = {saved.name!r}
with cherries.start() as run:
    with pytest.raises(ValueError, match="Unfinished"):
        cherries.input_from(run.id, "result.txt")
    with pytest.raises(ValueError, match="Cherries log"):
        cherries.input(cherries.get_run(upstream).dir / "logs/stdout.log")
    with pytest.raises(ValueError, match="Cherries log"):
        cherries.input(run.dir / "logs")
    with pytest.raises(ValueError, match="Path must be inside"):
        cherries.output(run.dir / "logs/root.log")
    with pytest.raises(ValueError, match="digest mismatch"):
        cherries.input_from(upstream, "result.txt", digest="0" * 64)
    with pytest.raises(ValueError, match="single file"):
        cherries.input_from(upstream, "bundle", "0" * 64)
    for name in ("/etc/passwd", "../logs/stdout.log", "bundle/../other.lfs", ""):
        with pytest.raises(ValueError, match="Invalid output name"):
            cherries.input_from(upstream, name)
    for name in ("stray.txt", "logs/root.log", "missing"):
        with pytest.raises(FileNotFoundError, match="No registered output"):
            cherries.input_from(upstream, name)
    for invalid in (run.dir.name, str(run.dir), "../outside"):
        with pytest.raises(ValueError, match="Invalid run ID"):
            cherries.input_from(invalid, "result.txt")
    assert cherries.get_run(run.dir).metadata["artifacts"]["inputs"] == {{}}
    assert cherries.input_from(upstream, "result.txt").read_text() == "shared contents"
""",
    )


@pytest.mark.parametrize("debug", [False, True])
def test_input_from_checks_only_the_requested_output_even_in_debug(
    repo: Path, saved: Path, monkeypatch: pytest.MonkeyPatch, *, debug: bool
) -> None:
    make_run(LocalStore(repo), "failed", outputs={"partial": b"data"}, unfinished=True)
    root = saved / "outputs"
    (root / "result.txt").write_text("modified")
    (root / "bundle/extra").write_text("unlisted")
    (root / "other.lfs").unlink()
    (root / "other.lfs").symlink_to(root / "empty.bin")
    monkeypatch.setenv("DEBUG", "1" if debug else "0")
    execute(
        repo,
        f"""import pytest
from liblaf import cherries

upstream = {saved.name!r}
with cherries.start() as run:
    assert cherries.get_run("failed").status is cherries.RunStatus.FAILED
    with pytest.raises(ValueError, match="Unfinished"):
        cherries.input_from("failed", "partial")
    with pytest.raises(ValueError, match="Artifact content mismatch"):
        cherries.input_from(upstream, "result.txt")
    with pytest.raises(ValueError, match="unlisted"):
        cherries.input_from(upstream, "bundle")
    with pytest.raises(ValueError, match="Symlink"):
        cherries.input_from(upstream, "other.lfs")
    path = cherries.input_from(upstream, "empty.bin")
    assert path.read_bytes() == b""
    if run.debug:
        assert path == cherries.get_run(upstream).dir / "outputs/empty.bin"
assert run.status is cherries.RunStatus.FINISHED
""",
    )
    store = LocalStore(repo)
    if debug:
        assert [run.id for run in store.runs()] == [saved.name]
    else:
        child, _ = store.runs()
        child.verify()
        assert list(child.metadata["artifacts"]["inputs"]) == [
            f"{saved.name}/empty.bin"
        ]
        assert [row["id"] for row in store.lineage([child.id])] == [
            child.id,
            saved.name,
        ]


def test_rejected_upstream_directory_does_not_leave_partial_inputs(repo: Path) -> None:
    store = LocalStore(repo)
    parent = make_run(
        store, "producer", outputs={"pack/a": b"a", "pack/b": b"b", "keep": b"keep"}
    )
    files = list((parent / "outputs/pack").iterdir())
    files[-1].write_text("damaged")
    execute(
        repo,
        """import pytest
from liblaf import cherries

with cherries.start() as run:
    keep = cherries.input_from("producer", "keep")
    with pytest.raises(ValueError, match="Artifact content mismatch"):
        cherries.input_from("producer", "pack")
    assert keep.read_text() == "keep"
    assert not (run.dir / "inputs/producer/pack").exists()
    assert list(cherries.get_run(run.dir).metadata["artifacts"]["inputs"]) == ["producer/keep"]
cherries.get_run(run.id).verify()
""",
    )


def test_sync_outputs_runs_only_after_publish_and_rejects_symlinks(
    repo: Path, tmp_path: Path
) -> None:
    study_data = repo / "exp/2026/11/15/example/data"
    study_data.mkdir(parents=True)
    (study_data / "result.txt").write_text("previous")

    # A log close failure keeps the run unpublished (.tmp) and leaves data/ untouched.
    failed = execute(
        repo,
        """from liblaf import cherries
from liblaf.cherries import _logs

orig_close = _logs._StreamTee.close
def failing_close(self):
    orig_close(self)
    raise OSError("disk full on log close")
_logs._StreamTee.close = failing_close

def main():
    cherries.output("result.txt").write_text("unpublished")

if __name__ == "__main__":
    cherries.run(main)
""",
        check=False,
    )
    assert failed.returncode != 0
    assert "disk full on log close" in failed.stderr
    assert "Cherries saved" not in failed.stderr
    assert (study_data / "result.txt").read_text() == "previous"
    assert not LocalStore(repo).runs()

    # Symlinks inside <study>/data/ are rejected rather than followed when syncing outputs.
    outside = tmp_path / "outside.txt"
    outside.write_text("secret")
    (study_data / "result.txt").unlink()
    (study_data / "result.txt").symlink_to(outside)
    symlink_fail = execute(
        repo,
        """from liblaf import cherries
def main():
    cherries.output("result.txt").write_text("overwrite attempt")
if __name__ == "__main__":
    cherries.run(main)
""",
        check=False,
    )
    assert symlink_fail.returncode != 0
    assert "symlink" in symlink_fail.stderr.lower()
    assert outside.read_text() == "secret"
    (published,) = LocalStore(repo).runs()
    assert f"Cherries saved {published.id}" in symlink_fail.stderr
    assert published.status is cherries.RunStatus.FINISHED
    published.verify()


def test_data_symlinks_preserve_logical_names_and_reject_backslash_input(
    repo: Path, tmp_path: Path
) -> None:
    study_data = repo / "exp/2026/11/15/example/data"
    ext1 = tmp_path / "v1/data.csv"
    ext2 = tmp_path / "v2/data.csv"
    ext1.parent.mkdir()
    ext2.parent.mkdir()
    ext1.write_text("train-split")
    ext2.write_text("val-split")
    (study_data / "train").mkdir(parents=True)
    (study_data / "val").mkdir(parents=True)
    (study_data / "train/data.csv").symlink_to(ext1)
    (study_data / "val/data.csv").symlink_to(ext2)

    execute(
        repo,
        """from liblaf import cherries
def main():
    a = cherries.input("train/data.csv")
    b = cherries.input("val/data.csv")
    assert a.read_text() == "train-split"
    assert b.read_text() == "val-split"
if __name__ == "__main__":
    cherries.run(main)
""",
    )
    (run,) = LocalStore(repo).runs()
    assert sorted(run.metadata["artifacts"]["inputs"]) == [
        "train/data.csv",
        "val/data.csv",
    ]
    run.verify()

    bad_dir = tmp_path / "bad-dir"
    bad_dir.mkdir()
    (bad_dir / "a\\b.txt").write_text("bad")
    bad = execute(
        repo,
        f"""from liblaf import cherries
def main():
    cherries.input({str(bad_dir)!r})
if __name__ == "__main__":
    cherries.run(main)
""",
        check=False,
    )
    assert bad.returncode != 0
    assert "Invalid artifact name" in bad.stderr


def test_nonfinite_params_and_extras(repo: Path) -> None:
    # Non-finite floats in params or extras fail fast at start().
    bad_param = execute(
        repo,
        """from liblaf import cherries
class Config(cherries.BaseConfig):
    lr: float = float("inf")
def main(cfg: Config):
    pass
if __name__ == "__main__":
    cherries.run(main)
""",
        check=False,
    )
    assert bad_param.returncode != 0
    assert "finite JSON-compatible" in bad_param.stderr

    bad_extra = execute(
        repo,
        """from liblaf import cherries
cherries.start(extras={"score": float("nan")})
""",
        check=False,
    )
    assert bad_extra.returncode != 0
    assert "finite JSON-compatible" in bad_extra.stderr


def test_get_run_prefers_script_over_another_working_repository(
    repo: Path, saved: Path, tmp_path: Path
) -> None:
    # get_run() inside a <study>/src/ script resolves the script's repo even if cwd is another repo.
    other_repo = tmp_path / "other-repo"
    other_repo.mkdir()
    git(other_repo, "init")
    execute(
        repo,
        f"""from pathlib import Path
from liblaf import cherries
loaded = cherries.get_run({saved.name!r})
assert loaded.dir == Path({str(saved)!r})
""",
        cwd=other_repo,
    )


def test_start_setup_failure_leaves_no_partial_tmp_directory(repo: Path) -> None:
    failed = execute(
        repo,
        """from liblaf import cherries
from liblaf.cherries import _logs

def broken_capture(_logs_dir):
    raise OSError("capture init failed")

_logs.capture = broken_capture
cherries.start()
""",
        check=False,
    )
    assert failed.returncode != 0
    assert "capture init failed" in failed.stderr
    assert not list((repo / "cherries").glob("runs/*/*/*/*"))
    assert LocalStore(repo).gc(dry_run=True) == []
