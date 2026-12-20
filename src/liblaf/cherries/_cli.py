# Copyright (c) 2026 liblaf
"""Manage local experiment records and Restic remote archives."""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import tomllib
import uuid
from collections.abc import Sequence
from datetime import datetime
from itertools import pairwise
from pathlib import Path
from typing import Any

from . import _git, _restic, _storage
from ._io import dump_yaml
from ._version import __version__

_DEFAULT_REMOTE = object()


def _build_parser() -> tuple[argparse.ArgumentParser, frozenset[str]]:
    parser = argparse.ArgumentParser(
        prog="cherries", description=__doc__, allow_abbrev=False
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}"
    )
    parser.add_argument("--repo", type=Path, help="Use the Git checkout at REPO")
    parser.add_argument(
        "--project", help="Limit local and remote operations to PROJECT"
    )
    parser.add_argument(
        "--remote",
        nargs="?",
        const=_DEFAULT_REMOTE,
        default=None,
        metavar="RESTIC_REPO",
        help="Use Restic, with the configured repository if no path is given",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    listing = sub.add_parser(
        "list",
        help="List experiment records",
        description="Show successful runs by default, newest first.",
    )
    listing.add_argument(
        "--tag", action="append", default=[], help="Require every specified tag"
    )
    listing.add_argument(
        "--param",
        action="append",
        default=[],
        metavar="KEY=JSON",
        help="Match a top-level parameter by value",
    )
    listing.add_argument("--search", help="Search names and descriptions")
    listing.add_argument(
        "--limit", type=int, default=20, help="Maximum results (default 20)"
    )
    listing.add_argument(
        "--unfinished",
        action="store_true",
        help="Show only active and failed local runs (.tmp)",
    )
    listing.add_argument("--json", action="store_true")

    show = sub.add_parser("show", help="Show run.yaml")
    show.add_argument("run")
    show.add_argument("--json", action="store_true")

    for cmd, help_text in (
        ("path", "Print the local run directory path"),
        ("remove", "Remove the selected run copy"),
        ("verify", "Verify a local run record"),
    ):
        sub.add_parser(cmd, help=help_text).add_argument("run")

    edit = sub.add_parser("edit", help="Edit local run annotations")
    edit.add_argument("run")
    edit.add_argument("--name")
    desc = edit.add_mutually_exclusive_group()
    desc.add_argument("--description")
    desc.add_argument("--clear-description", action="store_true")
    edit.add_argument("--add-tag", action="append", default=[])
    edit.add_argument("--remove-tag", action="append", default=[])
    edit.add_argument("--extra", action="append", default=[], metavar="KEY=JSON")
    edit.add_argument("--unset-extra", action="append", default=[])

    add = sub.add_parser("add", help="Save an asset or report locally")
    add.add_argument("run")
    add.add_argument("source", type=Path)
    add.add_argument(
        "--as",
        dest="target",
        required=True,
        help="Path under assets/ or reports/, or README.md or README.html",
    )

    for cmd, help_text in (
        ("lineage", "Show selected runs and all their upstream dependencies"),
        ("prune", "Keep selected runs and their dependencies and delete the rest"),
        ("push", "Verify and archive completed local runs to Restic"),
        ("pull", "Restore verified Restic snapshots to the local store"),
    ):
        node = sub.add_parser(cmd, help=help_text, description=help_text)
        node.add_argument(
            "runs",
            nargs="*",
            metavar="RUN",
            help="Run IDs"
            if cmd == "pull"
            else "Run IDs (local runs also accept paths)",
        )
        node.add_argument(
            "--tag",
            action="append",
            default=[],
            help="Also select runs matching all given tags",
        )
        if cmd in {"lineage", "prune"}:
            node.add_argument("--json", action="store_true")
        else:
            node.add_argument(
                "--lineage", action="store_true", help="Include upstream dependencies"
            )
        if cmd == "prune":
            node.add_argument(
                "--dry-run",
                action="store_true",
                help="Preview which runs to keep and remove",
            )
        elif cmd == "push":
            node.add_argument(
                "--all",
                dest="all_runs",
                action="store_true",
                help="Archive all completed runs in scope",
            )
        elif cmd == "pull":
            node.add_argument(
                "--overwrite",
                action="store_true",
                help="Replace existing copies after verifying restored files",
            )

    gc = sub.add_parser(
        "gc",
        help="Remove inactive local .tmp runs, or compact Restic snapshots with --remote",
    )
    gc.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview cleanup without modifying runs or Restic",
    )
    return parser, frozenset(sub.choices)


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser, commands = _build_parser()
    args = list(sys.argv[1:] if argv is None else argv)
    # A bare --remote before a command would consume its name as a repository.
    # End the global options there and leave the subcommand arguments intact.
    for index, (arg, following) in enumerate(pairwise(args)):
        if arg == "--":
            break
        if arg == "--remote" and following in commands:
            args.insert(index + 1, "--")
            break
    return parser.parse_args(args)


def _config_string(data: dict[str, object], key: str, path: Path) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        message = f"Invalid '{key}' value in {path}: expected non-empty string"
        raise ValueError(message)
    return value.strip()


def _read_config(path: Path, *, user: bool = False) -> tuple[str, Path | None] | None:
    try:
        with path.open("rb") as stream:
            data = tomllib.load(stream)
    except FileNotFoundError:
        return None

    if not data:
        return None
    restic = data.get("restic")
    if len(data) != 1 or not isinstance(restic, dict):
        message = f"Expected only a [restic] table in {path}"
        raise ValueError(message)
    allowed = {"remote", "password-file"} if user else {"remote"}
    unknown = sorted(key for key in restic if key not in allowed)
    if unknown:
        message = f"Unknown config keys in {path}: {', '.join(unknown)}"
        raise ValueError(message)

    remote = _config_string(restic, "remote", path)
    if _restic.is_local_repository(remote):
        remote = str((path.parent / Path(remote).expanduser()).resolve())
    password_file = None
    if "password-file" in restic:
        raw = _config_string(restic, "password-file", path)
        password_file = (path.parent / Path(raw).expanduser()).resolve()
    return remote, password_file


def _resolve_remote(args: argparse.Namespace) -> tuple[str, Path | None]:
    """Select the repository and its password file from the same source."""
    if isinstance(args.remote, str):
        return args.remote, None
    if "CHERRIES_REMOTE" in os.environ:
        env_remote = os.environ["CHERRIES_REMOTE"].strip()
        if not env_remote:
            message = "CHERRIES_REMOTE must not be empty"
            raise ValueError(message)
        return env_remote, None

    work_root: Path | None = None
    if args.repo is not None:
        work_root = _git.root(args.repo)
    else:
        try:
            work_root = _git.root(Path.cwd())
        except RuntimeError:
            work_root = None
    if work_root is not None:
        for root in dict.fromkeys((work_root, _git.main_root(work_root))):
            if (config := _read_config(root / "cherries.toml")) is not None:
                return config

    xdg_config = os.environ.get("XDG_CONFIG_HOME")
    config_base = Path(xdg_config) if xdg_config else Path.home() / ".config"
    config = _read_config(config_base / "cherries" / "config.toml", user=True)
    if config is not None:
        return config
    message = (
        f"No remote configured for {args.command}; "
        "pass --remote, set CHERRIES_REMOTE, or configure [restic].remote in "
        "cherries.toml / config.toml"
    )
    raise ValueError(message)


def _json_number(raw: str) -> float:
    value = float(raw)
    if not math.isfinite(value):
        message = f"Expected a finite JSON number, got {raw!r}"
        raise ValueError(message)
    return value


def _pairs(values: Sequence[str]) -> list[tuple[str, Any]]:
    pairs: list[tuple[str, Any]] = []
    for item in values:
        if "=" not in item:
            message = f"Expected KEY=JSON, got {item!r}"
            raise ValueError(message)
        key, raw = item.split("=", 1)
        if not key:
            message = f"Expected non-empty key in KEY=JSON, got {item!r}"
            raise ValueError(message)
        try:
            value = json.loads(
                raw, parse_float=_json_number, parse_constant=_json_number
            )
        except json.JSONDecodeError as error:
            message = f"Invalid JSON for {key!r}: {error.msg}"
            raise ValueError(message) from error
        pairs.append((key, value))
    return pairs


def _tsv_cell(value: str) -> str:
    return value.replace("\t", " ").replace("\r", " ").replace("\n", " ")


def _local(args: argparse.Namespace) -> _storage.LocalStore:
    return _storage.LocalStore(args.repo or Path.cwd(), args.project)


def _remote(args: argparse.Namespace) -> _restic.ResticStore:
    repository, password_file = _resolve_remote(args)
    project = args.project
    if project is None and args.command != "gc":
        project = _git.project(args.repo or Path.cwd())
    return _restic.ResticStore(repository, project, password_file=password_file)


def _print_json(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2))


def _uuid7_timestamp(run_id: str) -> str:
    try:
        parsed = uuid.UUID(run_id)
    except ValueError:
        return ""
    if parsed.version != 7:
        return ""
    ms = parsed.int >> 80
    try:
        return (
            datetime.fromtimestamp(ms / 1000).astimezone().isoformat(timespec="seconds")
        )
    except ValueError, OverflowError, OSError:
        return ""


def _print_snapshots(snapshots: Sequence[_restic.Snapshot]) -> None:
    for snap in snapshots:
        created = _uuid7_timestamp(snap.run_id)
        archived = snap.time.isoformat(timespec="seconds")
        files = "" if snap.files is None else str(snap.files)
        size = "" if snap.size is None else str(snap.size)
        print(
            f"{_tsv_cell(snap.run_id)}\t"
            f"{_tsv_cell(created)}\t"
            f"{_tsv_cell(snap.project)}\t"
            f"{_tsv_cell(snap.short_id)}\t"
            f"{_tsv_cell(archived)}\t"
            f"{files}\t"
            f"{size}"
        )


def _print_runs(
    records: Sequence[dict[str, Any]], *, as_json: bool, unfinished: bool = False
) -> None:
    if as_json:
        _print_json(list(records))
        return
    suffix = ".tmp" if unfinished else ""
    for data in records:
        print(
            f"{_tsv_cell(data['id'])}{suffix}\t"
            f"{_tsv_cell(data['name'])}\t"
            f"{_tsv_cell(data.get('description', ''))}"
        )


def _run_local_only(args: argparse.Namespace) -> None:
    if args.remote is not None:
        messages = {
            "path": "path is only available for local runs",
            "verify": "Use 'restic check' to verify a remote Restic repository",
            "edit": "Remote Restic snapshots are immutable; edit locally and push",
            "add": "Remote Restic snapshots are immutable; add locally and push",
        }
        raise ValueError(messages[args.command])
    record = _local(args).get(args.run)
    if args.command == "path":
        print(record.directory.resolve())
    elif args.command == "verify":
        record.verify()
    elif args.command == "edit":
        print(
            record.edit(
                name=args.name,
                description=args.description,
                clear_description=args.clear_description,
                add_tags=args.add_tag,
                remove_tags=args.remove_tag,
                extras=dict(_pairs(args.extra)),
                unset_extras=args.unset_extra,
            ).resolve()
        )
    elif args.command == "add":
        print(record.add(args.source.resolve(), args.target).resolve())


def _print_yaml(value: dict[str, Any]) -> None:
    print(dump_yaml(value), end="")


def _run_store_command(args: argparse.Namespace) -> None:
    if args.command == "list":
        if (
            args.remote is not None
            and not args.tag
            and not args.param
            and args.search is None
            and not args.json
            and not args.unfinished
        ):
            _print_snapshots(_remote(args).list_snapshots(limit=args.limit))
            return
        store = _remote(args) if args.remote is not None else _local(args)
        _print_runs(
            store.list_metadata(
                tags=args.tag,
                params=_pairs(args.param),
                search=args.search,
                limit=args.limit,
                unfinished=args.unfinished,
            ),
            as_json=args.json,
            unfinished=args.unfinished,
        )
        return
    if args.command == "gc":
        if args.remote is not None:
            if output := _remote(args).gc(dry_run=args.dry_run):
                print(output, end="")
        else:
            for removed in _local(args).gc(dry_run=args.dry_run):
                print(removed)
        return
    store = _remote(args) if args.remote is not None else _local(args)
    if args.command == "show":
        data = store.show(args.run)
        _print_json(data) if args.json else _print_yaml(data)
    elif args.command == "lineage":
        _print_runs(store.lineage(args.runs, tags=args.tag), as_json=args.json)
    elif args.command == "prune":
        plan = store.prune(
            args.runs,
            tags=args.tag,
            dry_run=args.dry_run,
        )
        _print_json(plan) if args.json else _print_yaml(plan)
    elif args.command == "remove":
        store.remove(args.run)


def _transfer(args: argparse.Namespace) -> None:
    remote = _remote(args)
    local = _storage.LocalStore(args.repo or Path.cwd(), remote.project)
    if args.command == "push":
        records = local.select_runs(
            args.runs,
            tags=args.tag,
            lineage=args.lineage,
            all_runs=args.all_runs,
        )
        batch = len(args.runs) > 1 or bool(args.tag) or args.lineage or args.all_runs
        for record in records:
            snapshot_id = remote.push(record)
            print(f"{record.id}\t{snapshot_id}" if batch else snapshot_id)
    else:
        for restored in remote.pull_runs(
            args.runs,
            tags=args.tag,
            lineage=args.lineage,
            local=local,
            overwrite=args.overwrite,
        ):
            print(restored.resolve())


def _execute(args: argparse.Namespace) -> None:
    if args.command in {"path", "verify", "edit", "add"}:
        _run_local_only(args)
    elif args.command in {"list", "show", "lineage", "prune", "remove", "gc"}:
        _run_store_command(args)
    elif args.command in {"push", "pull"}:
        _transfer(args)


def main(argv: Sequence[str] | None = None) -> int:
    """Execute a command, reporting operational failures on stderr."""
    args = _parse_args(argv)
    try:
        _execute(args)
    except Exception as error:  # noqa: BLE001
        print(f"cherries: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
