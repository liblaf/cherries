# Copyright (c) 2026 liblaf
"""Non-invasive source.base, source.head, project, and diff.patch capture."""

from __future__ import annotations

import os
import subprocess
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

_BASE_REF = "refs/remotes/origin/HEAD"
# Apply the same exclusions to worktree changes and commits ahead of the base.
_SOURCE_EXCLUDES = tuple(
    f":(top,exclude,glob){directory}{suffix}"
    for directory in ("cherries", "exp/**/assets", "exp/**/data", "exp/**/tmp")
    for suffix in ("", "/**")
)


@dataclass(frozen=True)
class SourceCapture:
    """Captured durable base commit, HEAD commit, and binary patch from base."""

    base: str
    head: str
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
            "--no-optional-locks",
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


def roots(path: Path) -> tuple[Path, Path]:
    """Return (worktree root, main worktree root) in a single Git query."""
    resolved = path.resolve()
    lines = _git(
        resolved,
        "rev-parse",
        "--path-format=absolute",
        "--show-toplevel",
        "--git-dir",
        "--git-common-dir",
    ).splitlines()
    toplevel, git_dir, common_dir = (
        Path(os.fsdecode(line)).resolve() for line in lines
    )
    if git_dir == common_dir:
        return toplevel, toplevel
    worktree = _git(
        resolved,
        "config",
        "--file",
        str(common_dir / "config"),
        "--get",
        "core.worktree",
        required=False,
    ).rstrip(b"\r\n")
    if worktree:
        return toplevel, (common_dir / os.fsdecode(worktree)).resolve()
    if common_dir.name == ".git":
        return toplevel, common_dir.parent
    raise RuntimeError(
        f"Cannot locate the main worktree for {toplevel}. "
        f"If Git metadata is stored separately in {common_dir}, "
        "set core.worktree to the main checkout's absolute path."
    )


def main_root(path: Path) -> Path:
    """Find the main worktree without treating Git metadata as a checkout."""
    return roots(path)[1]


def _clean_submodule_head(path: Path, name: str) -> str:
    if _git(path, "status", "--porcelain=v1", "-uall", "--ignore-submodules=none"):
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
        "--",
        *_SOURCE_EXCLUDES,
    )
    present: list[str] = []
    removed: list[str] = []
    submodules: dict[str, str] = {}
    for entry in status.split(b"\0"):
        if len(entry) <= 3:
            continue
        code = entry[:2]
        name = os.fsdecode(entry[3:]).rstrip("/")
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


def _project_from_url(url: str) -> str:
    raw = url.strip()
    if not raw:
        raise RuntimeError("Git origin remote URL is empty")
    if "://" in raw:
        path = urlsplit(raw).path
    elif (
        ":" in raw
        and not raw.startswith(("/", "./", "../"))
        and "/" not in raw.split(":", 1)[0]
    ):
        path = raw.split(":", 1)[1]
    else:
        path = raw
    name = path.rstrip("/").rsplit("/", 1)[-1].removesuffix(".git")
    if not name or name in {".", ".."}:
        raise RuntimeError(f"Cannot extract project name from remote URL: {url!r}")
    return name


def project(repo: Path) -> str:
    """Extract the project name from the repository's origin remote URL."""
    repo = repo.resolve()
    url = _git(repo, "remote", "get-url", "origin", required=False).decode().strip()
    if not url:
        raise RuntimeError(f"Git repository has no origin remote URL: {repo}")
    return _project_from_url(url)


def _base_commit(repo: Path, head: str) -> str:
    if not _git(repo, "rev-parse", "--verify", "--quiet", _BASE_REF, required=False):
        raise RuntimeError(
            f"Git repository has no {_BASE_REF} "
            f"(run 'git remote set-head origin --auto'): {repo}"
        )
    base = _git(repo, "merge-base", head, _BASE_REF, required=False).decode().strip()
    if not base:
        raise RuntimeError(f"HEAD has no common ancestor with {_BASE_REF}: {repo}")
    return base


def capture(repo: Path) -> SourceCapture:
    """Return HEAD, durable base commit, and binary diff from base without mutating Git."""
    repo = repo.resolve()
    head, present, removed, submodules = _inspect(repo)
    base = _base_commit(repo, head)
    if base == head and not present and not removed and not submodules:
        return SourceCapture(base=base, head=head, patch=b"")
    with tempfile.TemporaryDirectory(prefix="cherries-index-") as folder:
        # git add writes blobs even with a temporary index. Read existing objects
        # through an alternate and discard all new ones along with the index.
        objects = Path(folder) / "objects"
        (objects / "info").mkdir(parents=True)
        (objects / "info/alternates").write_bytes(
            _git(repo, "rev-parse", "--path-format=absolute", "--git-path", "objects")
        )
        env = {
            "GIT_INDEX_FILE": str(Path(folder) / "index"),
            "GIT_OBJECT_DIRECTORY": str(objects),
        }
        _git(repo, "read-tree", head, env=env)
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
        if present:
            _git(
                repo,
                "--literal-pathspecs",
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
            "--unified=3",
            "--no-color",
            "--no-ext-diff",
            "--no-textconv",
            "--no-relative",
            "--submodule=short",
            "--ignore-submodules=none",
            "--src-prefix=a/",
            "--dst-prefix=b/",
            base,
            "--",
            *_SOURCE_EXCLUDES,
            env=env,
        )
    return SourceCapture(base=base, head=head, patch=patch)
