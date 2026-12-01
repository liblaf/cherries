# Copyright (c) 2026 liblaf
# ruff: noqa: EM102, TRY003
"""Non-invasive base-commit, head-commit, and diff.patch capture, rejecting dirty LFS/submodules."""

from __future__ import annotations

import os
import subprocess
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

_BASE_REFS = (
    "refs/remotes/origin/HEAD",
    "refs/remotes/origin/main",
    "refs/heads/main",
)


@dataclass(frozen=True)
class SourceCapture:
    """Captured durable base commit, HEAD commit, and binary patch from base."""

    base_commit: str
    head_commit: str
    patch: bytes


def _git(
    repo: Path,
    *args: str,
    data: bytes | None = None,
    env: dict[str, str] | None = None,
    required: bool = True,
) -> bytes:
    result = subprocess.run(
        [
            "git",
            "-c",
            "gc.auto=0",
            "-c",
            "maintenance.auto=false",
            "-C",
            str(repo),
            *args,
        ],
        input=data,
        capture_output=True,
        check=False,
        env={**os.environ, "GIT_NO_LAZY_FETCH": "1", **(env or {})},
    )
    if result.returncode and required:
        raise RuntimeError(
            f"Git {' '.join(args[:2])} in {repo}: "
            f"{result.stderr.decode(errors='replace').strip()}"
        )
    return result.stdout if result.returncode == 0 else b""


def _excluded(name: str) -> bool:
    parts = Path(name).parts
    return bool(
        parts
        and (
            parts[0] == "cherries"
            or (
                parts[0] == "exp"
                and any(part in {"assets", "data", "tmp"} for part in parts[1:])
            )
        )
    )


def _reject_dirty_lfs(repo: Path, paths: Sequence[str]) -> None:
    if not paths:
        return
    output = _git(
        repo,
        "check-attr",
        "-z",
        "--stdin",
        "filter",
        data=b"\0".join(os.fsencode(path) for path in paths) + b"\0",
    )
    tokens = output.split(b"\0")
    dirty = [
        os.fsdecode(tokens[index])
        for index in range(0, len(tokens) - 2, 3)
        if tokens[index + 2] == b"lfs"
    ]
    if dirty:
        raise RuntimeError(
            "Dirty Git LFS files are not supported: " + ", ".join(sorted(dirty))
        )


def root(path: Path) -> Path:
    """Return the enclosing Git repository root for path."""
    return Path(
        os.fsdecode(_git(path, "rev-parse", "--show-toplevel").rstrip(b"\r\n"))
    ).resolve()


def _clean_submodule_head(path: Path, name: str) -> str:
    if _git(path, "status", "--porcelain=v1", "--ignore-submodules=none"):
        raise RuntimeError(f"Dirty submodule is not supported: {name}")
    head = _git(path, "rev-parse", "--verify", "HEAD", required=False).decode().strip()
    if not head:
        raise RuntimeError(f"Submodule has no HEAD commit: {name}")
    return head


def _inspect(repo: Path) -> tuple[str, list[str], list[str], dict[str, str]]:
    head = _git(repo, "rev-parse", "--verify", "HEAD", required=False).decode().strip()
    if not head:
        raise RuntimeError(f"Git repository has no HEAD commit: {repo}")
    status = _git(
        repo,
        "status",
        "--porcelain=v1",
        "-z",
        "-uall",
        "--no-renames",
        "--ignore-submodules=none",
    )
    present: list[str] = []
    removed: list[str] = []
    submodules: dict[str, str] = {}
    for entry in status.split(b"\0"):
        if len(entry) <= 3:
            continue
        code = entry[:2]
        name = os.fsdecode(entry[3:]).rstrip("/")
        if _excluded(name):
            continue
        path = repo / name
        if path.is_symlink() or path.is_file():
            present.append(name)
        elif (path / ".git").exists():
            if code == b"??":
                raise RuntimeError(
                    f"Untracked nested Git repository is not supported: {name}"
                )
            submodules[name] = _clean_submodule_head(path, name)
        elif not path.exists() or b"D" in code:
            removed.append(name)
        elif path.is_dir() and any(path.iterdir()):
            raise RuntimeError(f"Dirty submodule is not supported: {name}")
    present = sorted(set(present))
    removed = sorted(set(removed) - set(present))
    _reject_dirty_lfs(repo, present)
    return head, present, removed, submodules


def _base_commit(repo: Path, head: str) -> str:
    for ref in _BASE_REFS:
        if base := (
            _git(repo, "merge-base", head, ref, required=False).decode().strip()
        ):
            return base
    return head


def preflight(repo: Path) -> None:
    """Fail fast before running if HEAD is missing or LFS/submodules are dirty."""
    _inspect(repo.resolve())


def capture(repo: Path) -> SourceCapture:
    """Return HEAD, durable base commit, and binary diff from base without mutating Git."""
    repo = repo.resolve()
    head, present, removed, submodules = _inspect(repo)
    base = _base_commit(repo, head)
    if base == head and not present and not removed and not submodules:
        return SourceCapture(base_commit=base, head_commit=head, patch=b"")
    with tempfile.TemporaryDirectory(prefix="cherries-index-") as folder:
        env = {
            "GIT_INDEX_FILE": str(Path(folder) / "index"),
            "GIT_LITERAL_PATHSPECS": "1",
        }
        _git(repo, "read-tree", head, env=env)
        for name, oid in submodules.items():
            _git(
                repo,
                "update-index",
                "--add",
                "--cacheinfo",
                "160000",
                oid,
                name,
                env=env,
            )
        if removed:
            _git(
                repo,
                "update-index",
                "--force-remove",
                "-z",
                "--stdin",
                env=env,
                data=b"\0".join(os.fsencode(path) for path in removed) + b"\0",
            )
        if present:
            _git(
                repo,
                "add",
                "--force",
                "--pathspec-from-file=-",
                "--pathspec-file-nul",
                env=env,
                data=b"\0".join(os.fsencode(path) for path in present) + b"\0",
            )
        patch = _git(
            repo,
            "diff",
            "--cached",
            "--binary",
            "--no-color",
            "--no-ext-diff",
            "--no-textconv",
            "--no-relative",
            "--submodule=short",
            "--ignore-submodules=none",
            "--src-prefix=a/",
            "--dst-prefix=b/",
            base,
            env=env,
        )
    return SourceCapture(base_commit=base, head_commit=head, patch=patch)
