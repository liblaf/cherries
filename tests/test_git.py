# Copyright (c) 2026 liblaf
"""Non-invasive source.base, source.head, project, and diff.patch capture."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from liblaf.cherries import _git


def git(repo: Path, *args: str, data: bytes | None = None) -> bytes:
    return subprocess.run(
        ["git", "-c", "protocol.file.allow=always", "-C", str(repo), *args],
        input=data,
        check=True,
        capture_output=True,
        env={
            **os.environ,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
        },
    ).stdout


def init(path: Path) -> Path:
    path.mkdir(parents=True)
    git(path, "init", "--initial-branch=main")
    git(path, "config", "user.name", "Test")
    git(path, "config", "user.email", "test@example.com")
    return path


def commit(repo: Path, message: str = "source", *, sync_origin: bool = False) -> str:
    git(repo, "add", "-A")
    git(
        repo,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "-m",
        message,
    )
    head = git(repo, "rev-parse", "HEAD").decode().strip()
    if sync_origin:
        set_origin_head(repo, head)
    return head


def set_origin_head(repo: Path, target: str, branch: str = "main") -> None:
    git(repo, "update-ref", f"refs/remotes/origin/{branch}", target)
    git(
        repo,
        "symbolic-ref",
        "refs/remotes/origin/HEAD",
        f"refs/remotes/origin/{branch}",
    )


def test_capture_preserves_index_and_produces_applicable_diff_patch(
    tmp_path: Path,
) -> None:
    repo = init(tmp_path / "repo")
    (repo / "source.py").write_text("original\n")
    (repo / "removed.py").write_text("remove me\n")
    (repo / ".gitignore").write_text(
        "ignored.py\ncherries/\nexp/**/assets/\nexp/**/data/\nexp/**/tmp/\n"
    )
    study = repo / "exp/2026/11/15/test"
    (study / "data").mkdir(parents=True)
    (study / "data/tracked.dat").write_text("tracked data\n")
    (study / "tmp").mkdir()
    (study / "tmp/debug.bin").write_bytes(b"tracked debug")
    git(repo, "add", "-f", "exp/2026/11/15/test/data/tracked.dat")
    git(repo, "add", "-f", "exp/2026/11/15/test/tmp/debug.bin")
    head = commit(repo, sync_origin=True)

    (repo / "source.py").write_text("staged\n")
    git(repo, "add", "source.py")
    (repo / "source.py").write_text("ending\n")
    (repo / "removed.py").unlink()
    (repo / "ignored.py").write_text("staged ignored\n")
    git(repo, "add", "-f", "ignored.py")
    (repo / "new.py").write_text("new source\n")
    (repo / "small.bin").write_bytes(b"\x00\x01\xffbinary")
    (repo / "cherries").mkdir()
    (repo / "cherries/record").write_text("excluded\n")
    (study / "data/tracked.dat").write_text("mutated tracked data\n")
    (study / "tmp/debug.bin").write_bytes(b"mutated tracked debug")
    (study / "assets").mkdir()
    (study / "assets/plot.png").write_bytes(b"excluded")

    index = (repo / ".git/index").read_bytes()
    captured = _git.capture(repo)

    assert captured.base == head
    assert captured.head == head
    assert (repo / ".git/index").read_bytes() == index
    assert git(repo, "rev-parse", "HEAD").decode().strip() == head
    assert not git(repo, "for-each-ref", "refs/cherries/").strip()
    assert captured.patch
    patch_text = captured.patch.decode("utf-8", errors="replace")
    assert "cherries/" not in patch_text
    assert "data/tracked.dat" not in patch_text
    assert "tmp/debug.bin" not in patch_text
    assert "assets/plot.png" not in patch_text

    # Reproducing on a clean clone of source.base with git apply restores exact ending source.
    clone = tmp_path / "clone"
    git(tmp_path, "clone", str(repo), str(clone))
    git(clone, "checkout", captured.base)
    git(clone, "apply", "--index", data=captured.patch)
    assert (clone / "source.py").read_text() == "ending\n"
    assert not (clone / "removed.py").exists()
    assert (clone / "ignored.py").read_text() == "staged ignored\n"
    assert (clone / "new.py").read_text() == "new source\n"
    assert (clone / "small.bin").read_bytes() == b"\x00\x01\xffbinary"
    # Excluded tracked files stay untouched at HEAD instead of being deleted.
    assert (clone / "exp/2026/11/15/test/data/tracked.dat").read_text() == (
        "tracked data\n"
    )


def test_clean_repo_produces_empty_patch(tmp_path: Path) -> None:
    repo = init(tmp_path / "repo")
    (repo / "main.py").write_text("pass\n")
    head = commit(repo, sync_origin=True)
    captured = _git.capture(repo)
    assert captured == _git.SourceCapture(base=head, head=head, patch=b"")


def test_capture_leaves_index_and_object_store_untouched(
    tmp_path: Path,
) -> None:
    repo = init(tmp_path / "repo")
    script = repo / "main.py"
    script.write_text("pass\n")
    commit(repo, sync_origin=True)
    index = (repo / ".git/index").read_bytes()
    objects = repo / ".git/objects"
    before = set(objects.rglob("*"))
    # A stat-only change normally causes git status to refresh the real index.
    os.utime(script, (1_700_000_000, 1_700_000_000))
    (repo / "extra[1].py").write_text("value = 17\n")

    captured = _git.capture(repo)
    assert b"extra[1].py" in captured.patch
    assert (repo / ".git/index").read_bytes() == index
    assert set(objects.rglob("*")) == before


def test_branch_patch_excludes_committed_workspace_files_and_uses_context(
    tmp_path: Path,
) -> None:
    repo = init(tmp_path / "repo")
    script = repo / "model.py"
    script.write_text("first\nsecond\nthird\n")
    base = commit(repo, sync_origin=True)
    git(repo, "config", "diff.context", "0")
    script.write_text("first\nchanged\nthird\n")
    for folder in ("cherries", "exp/study/data", "exp/study/assets", "exp/study/tmp"):
        (repo / folder).mkdir(parents=True)
        (repo / folder / "private.bin").write_bytes(b"workspace data")
    commit(repo)

    patch = _git.capture(repo).patch
    assert b"private.bin" not in patch
    clone = tmp_path / "clone"
    git(tmp_path, "clone", str(repo), str(clone))
    git(clone, "checkout", base)
    git(clone, "apply", "--index", data=patch)
    assert (clone / "model.py").read_bytes() == script.read_bytes()


def test_unborn_head_is_rejected(tmp_path: Path) -> None:
    repo = init(tmp_path / "repo")
    (repo / "new.py").write_text("pass\n")
    with pytest.raises(RuntimeError, match="no HEAD commit"):
        _git.capture(repo)


def test_clean_lfs_is_allowed_and_dirty_lfs_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    repo = init(tmp_path / "repo")
    if (
        subprocess.run(
            ["git", "lfs", "version"], capture_output=True, check=False
        ).returncode
        == 0
    ):
        git(repo, "lfs", "install", "--local")
    (repo / ".gitattributes").write_text("*.bin filter=lfs diff=lfs merge=lfs -text\n")
    (repo / "weights.bin").write_bytes(b"committed lfs bytes")
    (repo / "main.py").write_text("v1\n")
    head = commit(repo, sync_origin=True)

    # Clean committed LFS with a dirty ordinary Python file succeeds.
    (repo / "main.py").write_text("v2\n")
    captured = _git.capture(repo)
    assert captured.base == head
    assert captured.head == head
    assert b"main.py" in captured.patch
    assert b"weights.bin" not in captured.patch

    # Excluded study data matching *.bin is not treated as dirty LFS.
    data_file = repo / "exp/2026/11/15/study/data/mesh.bin"
    data_file.parent.mkdir(parents=True)
    data_file.write_bytes(b"study data")
    captured = _git.capture(repo)
    assert captured.head == head

    # Untracked LFS file outside excluded roots fails fast.
    (repo / "untracked.bin").write_bytes(b"new lfs")
    with pytest.raises(RuntimeError, match=r"Dirty Git LFS.*untracked\.bin"):
        _git.capture(repo)
    (repo / "untracked.bin").unlink()

    # Modified tracked LFS file fails fast.
    (repo / "weights.bin").write_bytes(b"modified lfs bytes")
    with pytest.raises(RuntimeError, match=r"Dirty Git LFS.*weights\.bin"):
        _git.capture(repo)


def test_clean_submodule_is_allowed_and_dirty_submodule_is_rejected(
    tmp_path: Path,
) -> None:
    child = init(tmp_path / "child")
    (child / "lib.py").write_text("v1\n")
    commit(child)

    repo = init(tmp_path / "repo")
    (repo / "main.py").write_text("pass\n")
    commit(repo)
    git(repo, "submodule", "add", str(child), "deps/child")
    head = commit(repo, sync_origin=True)

    # Clean submodule succeeds with empty patch.
    captured = _git.capture(repo)
    assert captured == _git.SourceCapture(base=head, head=head, patch=b"")

    # Cleanly moving the submodule to a new commit records the gitlink bump.
    working_child = repo / "deps/child"
    (working_child / "lib.py").write_text("v2\n")
    new_child_head = commit(working_child, "v2")
    captured = _git.capture(repo)
    assert captured.head == head
    assert captured.base == head
    assert new_child_head.encode() in captured.patch

    # Any dirty modification or untracked file inside the submodule fails fast.
    (working_child / "lib.py").write_text("dirty\n")
    with pytest.raises(RuntimeError, match=r"Dirty submodule.*deps/child"):
        _git.capture(repo)
    git(working_child, "checkout", "--", "lib.py")
    (working_child / "untracked.py").write_text("untracked\n")
    with pytest.raises(RuntimeError, match=r"Dirty submodule.*deps/child"):
        _git.capture(repo)


def test_replacing_tracked_file_with_directory_produces_valid_patch(
    tmp_path: Path,
) -> None:
    repo = init(tmp_path / "repo")
    (repo / "module").write_text("old file\n")
    head = commit(repo, sync_origin=True)

    (repo / "module").unlink()
    (repo / "module").mkdir()
    (repo / "module/new.py").write_text("new package\n")

    captured = _git.capture(repo)
    assert captured.head == head
    assert captured.base == head

    clone = tmp_path / "clone"
    git(tmp_path, "clone", str(repo), str(clone))
    git(clone, "checkout", captured.base)
    git(clone, "apply", "--index", data=captured.patch)
    assert (clone / "module/new.py").read_text() == "new package\n"


def test_symlink_to_git_repo_and_custom_diff_config_produce_standard_patch(
    tmp_path: Path,
) -> None:
    other = init(tmp_path / "other")
    (other / "dirty.py").write_text("untracked\n")

    repo = init(tmp_path / "repo")
    (repo / "main.py").write_text("v1\n")
    head = commit(repo, sync_origin=True)
    git(repo, "config", "diff.noprefix", "true")
    git(repo, "config", "diff.mnemonicPrefix", "true")

    (repo / "main.py").write_text("v2\n")
    (repo / "link_to_other").symlink_to(other)

    captured = _git.capture(repo)
    assert captured.head == head
    assert captured.base == head
    assert b"diff --git a/main.py b/main.py" in captured.patch

    clone = tmp_path / "clone"
    git(tmp_path, "clone", str(repo), str(clone))
    git(clone, "checkout", captured.base)
    git(clone, "apply", "--index", data=captured.patch)
    assert (clone / "main.py").read_text() == "v2\n"
    assert (clone / "link_to_other").is_symlink()


def test_branch_capture_survives_squash_merge_and_branch_deletion(
    tmp_path: Path,
) -> None:
    remote = tmp_path / "origin.git"
    git(tmp_path, "init", "--bare", "--initial-branch=main", str(remote))

    work = tmp_path / "work"
    git(tmp_path, "clone", str(remote), str(work))
    git(work, "config", "user.name", "Test")
    git(work, "config", "user.email", "test@example.com")
    (work / "model.py").write_text("v1\n")
    (work / "obsolete.py").write_text("remove me\n")
    base = commit(work, "initial main")
    git(work, "push", "-u", "origin", "main")
    git(work, "remote", "set-head", "origin", "main")

    # Advance branch with commits, then test both clean branch and dirty worktree captures.
    git(work, "checkout", "-b", "study/ablation")
    (work / "model.py").write_text("v2\n")
    (work / "obsolete.py").unlink()
    (work / "helper.py").write_text("helper = 1\n")
    commit(work, "branch commit 1")
    (work / "model.py").write_text("v3\n")
    branch_head = commit(work, "branch commit 2")

    # Clean branch ahead of origin/main still emits a patch against source.base.
    clean_capture = _git.capture(work)
    assert clean_capture.base == base
    assert clean_capture.head == branch_head
    assert clean_capture.patch

    # Dirty edits on top of the branch are folded into the same source.base patch.
    (work / "model.py").write_text("v3-dirty\n")
    (work / "untracked.py").write_text("extra = True\n")
    dirty_capture = _git.capture(work)
    assert dirty_capture.base == base
    assert dirty_capture.head == branch_head
    assert dirty_capture.patch

    # Squash-merge the branch into main, push main, and delete the branch.
    git(work, "checkout", "--", "model.py")
    (work / "untracked.py").unlink()
    git(work, "checkout", "main")
    git(work, "merge", "--squash", "study/ablation")
    commit(work, "feat: squash study/ablation")
    git(work, "push", "origin", "main")
    git(work, "branch", "-D", "study/ablation")

    # In a fresh clone, the original branch HEAD no longer exists, yet both runs reproduce.
    fresh = tmp_path / "fresh"
    git(tmp_path, "clone", str(remote), str(fresh))
    assert (
        subprocess.run(
            ["git", "-C", str(fresh), "cat-file", "-e", f"{branch_head}^{{commit}}"],
            capture_output=True,
            check=False,
        ).returncode
        != 0
    )

    git(fresh, "checkout", clean_capture.base)
    git(fresh, "apply", "--index", data=clean_capture.patch)
    assert (fresh / "model.py").read_text() == "v3\n"
    assert not (fresh / "obsolete.py").exists()
    assert (fresh / "helper.py").read_text() == "helper = 1\n"

    git(fresh, "reset", "--hard", dirty_capture.base)
    git(fresh, "apply", "--index", data=dirty_capture.patch)
    assert (fresh / "model.py").read_text() == "v3-dirty\n"
    assert not (fresh / "obsolete.py").exists()
    assert (fresh / "helper.py").read_text() == "helper = 1\n"
    assert (fresh / "untracked.py").read_text() == "extra = True\n"


def test_base_commit_requires_origin_head_and_works_in_detached_worktree(
    tmp_path: Path,
) -> None:
    remote = tmp_path / "phace.git"
    git(tmp_path, "init", "--bare", "--initial-branch=trunk", str(remote))

    work = tmp_path / "work"
    git(tmp_path, "clone", str(remote), str(work))
    git(work, "config", "user.name", "Test")
    git(work, "config", "user.email", "test@example.com")
    (work / "app.py").write_text("root\n")
    root = commit(work, "root")
    git(work, "push", "-u", "origin", "trunk")
    git(work, "remote", "set-head", "origin", "trunk")

    # Create origin/main and local main ahead of trunk to prove origin/HEAD is used.
    git(work, "checkout", "-b", "main")
    (work / "app.py").write_text("origin-main\n")
    commit(work, "origin main")
    git(work, "push", "-u", "origin", "main")

    (work / "app.py").write_text("local-main\n")
    commit(work, "local main")

    git(work, "checkout", "-b", "feat")
    (work / "app.py").write_text("feat\n")
    feat = commit(work, "feat")

    # origin/HEAD (origin/trunk) is used even when origin/main and local main exist.
    assert _git.capture(work).base == root
    assert _git.project(work) == "phace"

    # Works identically in a detached worktree whose folder name differs from project.
    worktree = tmp_path / "wt-random"
    git(work, "worktree", "add", "--detach", str(worktree), feat)
    wt_capture = _git.capture(worktree)
    assert wt_capture.base == root
    assert wt_capture.head == feat
    assert _git.project(worktree) == "phace"
    assert _git.main_root(work) == work.resolve()
    assert _git.main_root(worktree) == work.resolve()
    nested = worktree / "exp/2026/11/15/study/src"
    nested.mkdir(parents=True)
    assert _git.main_root(nested) == work.resolve()
    git(work, "worktree", "remove", "--force", str(worktree))

    # Without origin/HEAD, fail fast even when origin/main and local main exist.
    git(work, "remote", "set-head", "origin", "--delete")
    with pytest.raises(RuntimeError, match="refs/remotes/origin/HEAD"):
        _git.capture(work)

    # Restore origin/HEAD and verify an orphan branch with no common ancestor fails fast.
    git(work, "remote", "set-head", "origin", "trunk")
    git(work, "checkout", "--orphan", "orphan")
    (work / "orphan.py").write_text("standalone\n")
    commit(work, "orphan")
    with pytest.raises(RuntimeError, match="no common ancestor"):
        _git.capture(work)


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://github.com/liblaf/phace.git", "phace"),
        ("https://github.com/liblaf/phace", "phace"),
        ("https://github.com/liblaf/phace.git/", "phace"),
        ("https://github.com/liblaf/phace/", "phace"),
        ("https://user:token@gitlab.com/group/sub/my.project.git", "my.project"),
        ("https://github.com/liblaf/phace.git?ref=main#top", "phace"),
        ("ssh://git@github.com:2222/liblaf/phace.git", "phace"),
        ("git://github.com/liblaf/phace.git", "phace"),
        ("file:///srv/remotes/phace.git", "phace"),
        ("git@github.com:liblaf/phace.git", "phace"),
        ("git@github.com:liblaf/phace/", "phace"),
        ("github.com:phace.git", "phace"),
        ("/srv/2026:11/phace.git", "phace"),
        ("../remotes/phace.git", "phace"),
    ],
)
def test_project_extracts_repo_name_from_origin_url(
    tmp_path: Path, url: str, expected: str
) -> None:
    repo = init(tmp_path / "arbitrary-folder")
    git(repo, "remote", "add", "origin", url)
    assert _git.project(repo) == expected


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "   ",
        "https://github.com",
        "https://github.com/",
        "git@github.com:",
        "/srv/remotes/.git",
        "https://github.com/liblaf/.git",
        "/srv/..",
    ],
)
def test_project_rejects_missing_or_unparseable_origin_url(
    tmp_path: Path, bad_url: str
) -> None:
    repo = init(tmp_path / "repo")
    with pytest.raises(RuntimeError, match="origin remote URL"):
        _git.project(repo)
    with pytest.raises(RuntimeError, match=r"origin remote URL|project name"):
        _git._project_from_url(bad_url)  # noqa: SLF001


def test_branch_diff_disables_textconv_for_committed_files(tmp_path: Path) -> None:
    repo = init(tmp_path / "repo")
    (repo / ".gitattributes").write_text("*.dat diff=custom\n")
    (repo / "model.py").write_text("v1\n")
    base = commit(repo, "base", sync_origin=True)

    git(repo, "config", "diff.custom.textconv", "echo CONVERTED_TEXTCONV")
    git(repo, "checkout", "-b", "feat")
    (repo / "pointer.dat").write_text("raw-pointer-body\n")
    head = commit(repo, "add pointer")

    captured = _git.capture(repo)
    assert captured.base == base
    assert captured.head == head
    assert b"CONVERTED_TEXTCONV" not in captured.patch
    assert b"raw-pointer-body" in captured.patch

    clone = tmp_path / "clone"
    git(tmp_path, "clone", str(repo), str(clone))
    git(clone, "checkout", captured.base)
    git(clone, "apply", "--index", data=captured.patch)
    assert (clone / "pointer.dat").read_text() == "raw-pointer-body\n"


def test_hostile_diff_config_still_produces_applicable_submodule_patch(
    tmp_path: Path,
) -> None:
    child = init(tmp_path / "child")
    (child / "lib.py").write_text("v1\n")
    commit(child, "v1")

    repo = init(tmp_path / "repo")
    (repo / "main.py").write_text("v1\n")
    commit(repo, "init")
    git(repo, "submodule", "add", str(child), "deps/child")
    head = commit(repo, "add submodule", sync_origin=True)

    git(repo, "config", "color.ui", "always")
    git(repo, "config", "color.diff", "always")
    git(repo, "config", "diff.submodule", "log")
    git(repo, "config", "diff.ignoreSubmodules", "all")

    (repo / "main.py").write_text("v2\n")
    working_child = repo / "deps/child"
    (working_child / "lib.py").write_text("v2\n")
    new_child_head = commit(working_child, "v2")

    captured = _git.capture(repo)
    assert captured.head == head
    assert captured.base == head
    assert b"\x1b[" not in captured.patch
    assert f"+Subproject commit {new_child_head}".encode() in captured.patch

    clone = tmp_path / "clone"
    git(tmp_path, "clone", str(repo), str(clone))
    git(clone, "checkout", captured.base)
    git(clone, "apply", "--index", data=captured.patch)
    assert (clone / "main.py").read_text() == "v2\n"


def test_untracked_nested_git_repo_is_rejected(tmp_path: Path) -> None:
    repo = init(tmp_path / "repo")
    (repo / "main.py").write_text("v1\n")
    commit(repo, "init", sync_origin=True)

    nested = init(repo / "nested")
    with pytest.raises(RuntimeError, match=r"Untracked nested Git repository.*nested"):
        _git.capture(repo)

    (nested / "x.py").write_text("x = 1\n")
    commit(nested, "nested commit")
    with pytest.raises(RuntimeError, match=r"Untracked nested Git repository.*nested"):
        _git.capture(repo)


def test_staged_submodule_missing_git_dir_is_rejected(tmp_path: Path) -> None:
    child = init(tmp_path / "child")
    (child / "lib.py").write_text("v1\n")
    commit(child, "v1")

    repo = init(tmp_path / "repo")
    (repo / "main.py").write_text("v1\n")
    commit(repo, "init", sync_origin=True)
    git(repo, "submodule", "add", str(child), "deps/child")
    (repo / "deps/child/.git").unlink()
    with pytest.raises(RuntimeError, match=r"Dirty submodule.*deps/child"):
        _git.capture(repo)


def test_main_root_handles_submodules_and_separate_git_dir(tmp_path: Path) -> None:
    child = init(tmp_path / "child")
    (child / "lib.py").write_text("v1\n")
    commit(child, "v1")

    parent = init(tmp_path / "parent")
    (parent / "main.py").write_text("v1\n")
    commit(parent, "init")
    git(parent, "submodule", "add", str(child), "deps/child")
    commit(parent, "add submodule", sync_origin=True)

    sub = parent / "deps/child"
    assert _git.main_root(sub) == sub.resolve()
    worktree = tmp_path / "sub-wt"
    git(sub, "worktree", "add", "--detach", str(worktree), "HEAD")
    assert _git.main_root(worktree) == sub.resolve()
    git(sub, "worktree", "remove", "--force", str(worktree))

    sep = tmp_path / "separate-wt"
    git(
        tmp_path,
        "init",
        "--separate-git-dir",
        str(tmp_path / "separate.git"),
        str(sep),
    )
    assert _git.main_root(sep) == sep.resolve()
    (sep / "study.py").write_text("pass\n")
    commit(sep)
    linked = tmp_path / "linked"
    git(sep, "worktree", "add", "--detach", str(linked))
    with pytest.raises(RuntimeError, match=r"core\.worktree"):
        _git.main_root(linked)
    git(sep, "config", "core.worktree", str(sep))
    assert _git.main_root(linked) == _git.main_root(sep) == sep.resolve()


def test_replacing_tracked_directory_with_clean_submodule_succeeds(
    tmp_path: Path,
) -> None:
    child = init(tmp_path / "child")
    (child / "lib.py").write_text("v1\n")
    child_head = commit(child, "v1")

    repo = init(tmp_path / "repo")
    (repo / "pkg/old.py").parent.mkdir()
    (repo / "pkg/old.py").write_text("old = 1\n")
    head = commit(repo, "init", sync_origin=True)

    git(repo, "rm", "-r", "pkg")
    git(repo, "submodule", "add", str(child), "pkg")

    captured = _git.capture(repo)
    assert captured.base == head
    assert captured.head == head
    assert f"+Subproject commit {child_head}".encode() in captured.patch
