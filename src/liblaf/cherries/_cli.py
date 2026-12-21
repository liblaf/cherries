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
from contextlib import chdir
from datetime import datetime
from pathlib import Path
from typing import Any

from . import _git, _restic, _storage
from ._io import dump_yaml
from ._version import __version__

_DEFAULT_LIMIT = 20
_PROJECT_CONFIG = ".config/cherries.toml"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cherries", description=__doc__, allow_abbrev=False
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}"
    )
    parser.add_argument(
        "-C",
        dest="directory",
        metavar="DIR",
        type=Path,
        default=Path(),
        help="Run as if started in DIR",
    )
    parser.add_argument("--project", help="Limit operations to PROJECT")
    sub = parser.add_subparsers(dest="command", required=True)

    def command(
        name: str, summary: str, *, description: str | None = None
    ) -> argparse.ArgumentParser:
        return sub.add_parser(
            name,
            help=summary,
            description=summary if description is None else description,
            allow_abbrev=False,
        )

    log = command(
        "log",
        "List recent runs or trace a result back to its inputs",
        description="Show recent finished runs, or give run IDs to trace their upstream dependencies.",
    )
    log.add_argument(
        "runs", nargs="*", metavar="RUN", help="Finished run ID or local path"
    )
    log.add_argument(
        "--tag", action="append", default=[], help="Require all specified tags"
    )
    log.add_argument(
        "--param",
        action="append",
        default=[],
        metavar="KEY=JSON",
        help="Match a top-level parameter by value",
    )
    log.add_argument(
        "--search",
        metavar="TEXT",
        help="Search names, descriptions and entry script paths",
    )
    log.add_argument(
        "--limit",
        type=int,
        metavar="N",
        help=f"Maximum results (default {_DEFAULT_LIMIT}, unlimited when tracing runs)",
    )
    log.add_argument(
        "--status",
        type=str.upper,
        choices=(*_storage.RunStatus, "ALL"),
        default=_storage.RunStatus.FINISHED,
        help="Filter by status (default FINISHED)",
    )

    show = command("show", "Show a run's manifest")
    show.add_argument("run", metavar="RUN", help="Run ID or local path")
    command("path", "Print the local run directory").add_argument(
        "run", metavar="RUN", help="Run ID or local path"
    )
    command("verify", "Check a local run's saved files").add_argument(
        "run", metavar="RUN", help="Run ID or local path"
    )

    edit = command("edit", "Edit local run annotations")
    edit.add_argument("run", metavar="RUN", help="Finished run ID or local path")
    edit.add_argument("--name", metavar="TEXT", help="Replace the display name")
    desc = edit.add_mutually_exclusive_group()
    desc.add_argument("--description", metavar="TEXT", help="Replace the description")
    desc.add_argument(
        "--clear-description", action="store_true", help="Remove the description"
    )
    edit.add_argument(
        "--add-tag",
        action="append",
        default=[],
        metavar="TAG",
        help="Add a tag",
    )
    edit.add_argument(
        "--remove-tag",
        action="append",
        default=[],
        metavar="TAG",
        help="Remove a tag",
    )
    edit.add_argument(
        "--extra",
        action="append",
        default=[],
        metavar="KEY=JSON",
        help="Set an entry in extras",
    )
    edit.add_argument(
        "--unset-extra",
        action="append",
        default=[],
        metavar="KEY",
        help="Remove a key from extras",
    )

    add = command("add", "Save an asset or report locally")
    add.add_argument("run", metavar="RUN", help="Finished run ID or local path")
    add.add_argument(
        "source", type=Path, metavar="SOURCE", help="Local file or directory to copy"
    )
    add.add_argument(
        "--as",
        dest="target",
        required=True,
        help="Path under assets/ or reports/, or README.md or README.html",
    )

    push = command("push", "Archive selected finished runs")
    push.add_argument(
        "runs", nargs="*", metavar="RUN", help="Finished run ID or local path"
    )
    push.add_argument(
        "--all",
        dest="all_runs",
        action="store_true",
        help="Archive every finished run in scope",
    )
    pull = command("pull", "Restore runs from the archive")
    pull.add_argument("runs", nargs="*", metavar="RUN", help="Archived run ID")
    pull.add_argument(
        "--lineage",
        action="store_true",
        help="Restore missing upstream runs, reusing matching local copies",
    )
    pull.add_argument(
        "--overwrite",
        action="store_true",
        help="Replace existing copies after verification",
    )

    rm = command("rm", "Delete one run")
    rm.add_argument("run", metavar="RUN", help="Run ID or local path")
    prune = command(
        "prune",
        "Keep selected runs and their dependencies, delete other finished runs",
        description=(
            "Keep the runs selected by --keep or --tag and their upstream runs. "
            "Local pruning also protects the inputs of running jobs. "
            "Delete every other finished run in scope."
        ),
    )
    prune.add_argument(
        "--keep",
        action="extend",
        nargs="+",
        default=[],
        metavar="RUN",
        help="Keep these runs and their dependencies",
    )
    gc = command("gc", "Remove failed local runs or compact archived revisions")

    for node in log, show, rm, prune, gc:
        node.add_argument(
            "--remote", action="store_true", help="Use the configured Restic archive"
        )
    for node in log, show, prune:
        node.add_argument("--json", action="store_true", help="Print JSON")
    for node in push, pull, prune:
        node.add_argument(
            "--tag",
            action="append",
            default=[],
            help="Also select runs matching all given tags",
        )
    for node in prune, gc:
        node.add_argument(
            "--dry-run",
            action="store_true",
            help="Preview cleanup without deleting anything",
        )
    return parser


def _config_string(data: dict[str, object], key: str, path: Path) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Invalid '{key}' value in {path}: expected non-empty string")
    return value.strip()


def _read_config(path: Path, *, user: bool = False) -> tuple[str, Path | None] | None:
    try:
        with path.open("rb") as stream:
            data = tomllib.load(stream)
    except FileNotFoundError:
        return None
    except tomllib.TOMLDecodeError as error:
        raise ValueError(f"Invalid TOML in {path}: {error}") from error

    if not data:
        return None
    restic = data.get("restic")
    if len(data) != 1 or not isinstance(restic, dict):
        raise ValueError(f"Expected only a [restic] table in {path}")
    allowed = {"remote", "password-file"} if user else {"remote"}
    unknown = sorted(key for key in restic if key not in allowed)
    if unknown:
        raise ValueError(f"Unknown config keys in {path}: {', '.join(unknown)}")

    remote = _config_string(restic, "remote", path)
    if _restic.is_local_repository(remote):
        remote = str((path.parent / Path(remote).expanduser()).resolve())
    password_file = None
    if "password-file" in restic:
        raw = _config_string(restic, "password-file", path)
        password_file = (path.parent / Path(raw).expanduser()).resolve()
    return remote, password_file


def _resolve_remote() -> tuple[str, Path | None]:
    """Select the repository and its password file from the same source."""
    if "CHERRIES_REMOTE" in os.environ:
        env_remote = os.environ["CHERRIES_REMOTE"].strip()
        if not env_remote:
            raise ValueError("CHERRIES_REMOTE must not be empty")
        return env_remote, None

    try:
        work_root = _git.root(Path.cwd())
    except RuntimeError:
        pass  # Remote queries can run outside a Git checkout.
    else:
        if (config := _read_config(work_root / _PROJECT_CONFIG)) is not None:
            return config
        main = _git.main_root(work_root)
        if (
            main != work_root
            and (config := _read_config(main / _PROJECT_CONFIG)) is not None
        ):
            return config

    xdg_config = os.environ.get("XDG_CONFIG_HOME")
    config_base = Path(xdg_config) if xdg_config else Path.home() / ".config"
    user_config = config_base / "liblaf/cherries/config.toml"
    config = _read_config(user_config, user=True)
    if config is not None:
        return config
    raise ValueError(
        "No remote configured. Set CHERRIES_REMOTE or set remote "
        f"under [restic] in <worktree>/{_PROJECT_CONFIG} or {user_config}"
    )


def _json_number(raw: str) -> float:
    value = float(raw)
    if not math.isfinite(value):
        raise ValueError(f"Expected a finite JSON number, got {raw!r}")
    return value


def _pairs(values: Sequence[str]) -> list[tuple[str, Any]]:
    pairs: list[tuple[str, Any]] = []
    for item in values:
        if "=" not in item:
            raise ValueError(f"Expected KEY=JSON, got {item!r}")
        key, raw = item.split("=", 1)
        if not key:
            raise ValueError(f"Expected non-empty key in KEY=JSON, got {item!r}")
        try:
            value = json.loads(
                raw, parse_float=_json_number, parse_constant=_json_number
            )
        except json.JSONDecodeError as error:
            raise ValueError(f"Invalid JSON for {key!r}: {error.msg}") from error
        pairs.append((key, value))
    return pairs


def _tsv_cell(value: str) -> str:
    return value.replace("\t", " ").replace("\r", " ").replace("\n", " ")


def _local(args: argparse.Namespace) -> _storage.LocalStore:
    return _storage.LocalStore(Path.cwd(), args.project)


def _remote(args: argparse.Namespace) -> _restic.ResticStore:
    repository, password_file = _resolve_remote()
    project = args.project
    if project is None and args.command != "gc":
        project = _git.project(Path.cwd())
    return _restic.ResticStore(repository, project, password_file=password_file)


def _store(args: argparse.Namespace) -> _storage.LocalStore | _restic.ResticStore:
    return _remote(args) if args.remote else _local(args)


def _print_json(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2))


def _print_mapping(data: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        _print_json(data)
    else:
        print(dump_yaml(data), end="")


def _uuid7_timestamp(run_id: str) -> str:
    try:
        parsed = uuid.UUID(run_id)
    except ValueError:
        return ""
    if parsed.version != 7:
        return ""
    try:
        return (
            datetime.fromtimestamp(parsed.time / 1000)
            .astimezone()
            .isoformat(timespec="seconds")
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


def _print_runs(records: Sequence[dict[str, Any]], *, as_json: bool) -> None:
    if as_json:
        _print_json(list(records))
        return
    for data in records:
        print(
            f"{_tsv_cell(data['id'])}\t{data['status']}\t"
            f"{_tsv_cell(data['name'])}\t"
            f"{_tsv_cell(data.get('description', ''))}"
        )


def _run_local_only(args: argparse.Namespace) -> None:
    record = _local(args).get(args.run)
    if args.command == "path":
        print(record.dir.resolve())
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


def _log(args: argparse.Namespace) -> None:
    params = _pairs(args.param)
    if args.limit is not None and args.limit < 0:
        raise ValueError("limit must be non-negative")
    if args.runs and args.status not in (_storage.RunStatus.FINISHED, "ALL"):
        raise ValueError("Only finished runs have an upstream history")
    limit = _DEFAULT_LIMIT if args.limit is None else args.limit
    if (
        args.remote
        and not args.runs
        and not args.tag
        and not params
        and args.search is None
        and not args.json
        and args.status in (_storage.RunStatus.FINISHED, "ALL")
    ):
        _print_snapshots(_remote(args).list_snapshots(limit=limit))
        return

    store = _store(args)
    if args.runs:
        records = [
            {**data, "status": _storage.RunStatus.FINISHED}
            for data in store.lineage(args.runs)
            if _storage.matches_filters(
                data, tags=args.tag, params=params, search=args.search
            )
        ][: args.limit]
    else:
        records = store.list_metadata(
            tags=args.tag,
            params=params,
            search=args.search,
            limit=limit,
            status=args.status,
        )
    _print_runs(records, as_json=args.json)


def _gc(args: argparse.Namespace) -> None:
    if args.remote:
        print(_remote(args).gc(dry_run=args.dry_run), end="")
    else:
        for removed in _local(args).gc(dry_run=args.dry_run):
            print(removed)


def _transfer(args: argparse.Namespace) -> None:
    if args.command == "push":
        if args.all_runs and (args.runs or args.tag):
            raise ValueError("Cannot combine --all with run IDs or --tag")
        if not args.runs and not args.tag and not args.all_runs:
            raise ValueError("Specify at least one run, --tag, or --all")
    elif not args.runs and not args.tag:
        raise ValueError("Specify at least one run or --tag")
    remote = _remote(args)
    local = _storage.LocalStore(Path.cwd(), remote.project)
    if args.command == "push":
        records = local.select_runs(args.runs, tags=args.tag, all_runs=args.all_runs)
        batch = len(args.runs) > 1 or bool(args.tag) or args.all_runs
        for record in records:
            snapshot_id = remote.push(record)
            print(f"{record.id}\t{snapshot_id}" if batch else snapshot_id, flush=True)
    else:
        for restored in remote.pull_runs(
            args.runs,
            tags=args.tag,
            lineage=args.lineage,
            local=local,
            overwrite=args.overwrite,
        ):
            print(restored.resolve(), flush=True)


def _execute(args: argparse.Namespace) -> None:
    if args.command == "log":
        _log(args)
    elif args.command == "show":
        _print_mapping(_store(args).show(args.run), as_json=args.json)
    elif args.command in {"path", "verify", "edit", "add"}:
        _run_local_only(args)
    elif args.command in {"push", "pull"}:
        _transfer(args)
    elif args.command == "rm":
        _store(args).remove(args.run)
    elif args.command == "prune":
        if not args.keep and not args.tag:
            raise ValueError("Specify --keep RUN or --tag TAG to select runs to keep")
        plan = _store(args).prune(args.keep, tags=args.tag, dry_run=args.dry_run)
        _print_mapping(plan, as_json=args.json)
    elif args.command == "gc":
        _gc(args)


def main(argv: Sequence[str] | None = None) -> int:
    """Execute a command, reporting operational failures on stderr."""
    args = _build_parser().parse_args(argv)
    try:
        with chdir(args.directory):
            _execute(args)
    except Exception as error:  # noqa: BLE001
        print(f"cherries: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
