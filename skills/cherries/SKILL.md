---
name: cherries
description: Record and analyze Python experiments with Cherries local runs, diff.patch source capture, artifact lineage pruning, and Restic archives.
---

# Cherries experiments

Read the study README and existing run README/reports before continuing research.

## Study layout and script template

- Place scripts at `<repo>/exp/YYYY/mm/dd/<study>/src/<script>.py` (directly inside `src/`).
- Keep working inputs/outputs in `<study>/data/`, report media in `<study>/assets/`, and scratch intermediates in `<study>/tmp/`.
- Ignore `/cherries/`, `/exp/**/assets/`, `/exp/**/data/`, and `/exp/**/tmp/` in Git.
- Define parameters with `cherries.BaseConfig` (kebab-case CLI flags, `--flag`/`--no-flag` booleans) and finish with `cherries.run(main)` (or pass `config=` to skip CLI parsing). `main` must be synchronous; its return value passes through unchanged.

```python
from pathlib import Path

from liblaf import cherries


class Config(cherries.BaseConfig):
    source: Path = Path("input.csv")


def main(cfg: Config) -> None:
    src = cherries.input(cfg.source)
    out = cherries.output("result.csv")
    out.write_bytes(src.read_bytes())
    cherries.log_metric("bytes", out.stat().st_size)


if __name__ == "__main__":
    cherries.run(main)
```

- Access the active run via `cherries.active_run()` or `with cherries.start() as run:` (`run.id`, `run.dir`, `run.status`), and query saved local runs with `cherries.get_run(run_id)`.

## Inputs, outputs, and scratch files

- Store paths as plain config values; call `input`, `input_from`, and `output` only during an active run, after CLI overrides are resolved.
- `cherries.input(path, *, name=None)` captures relative paths under `<study>/data/` or external paths (defaulting to the resolved basename, or explicit `name=` under `inputs/`). Read the returned copy without modifying it; register the containing directory if a reader needs adjacent files.
- `cherries.input_from(run_id, name, digest=None)` reads a finished local run's output (`outputs/<name>`), verifies it against the upstream manifest, copies it to `inputs/<run_id>/<name>`, and records `from_run`. Supply lowercase SHA-256 `digest` for single files when available; omit `digest` for directories.
- `cherries.output(path)` writes inside `<run-dir>.tmp/outputs/` during recording and syncs back to `<study>/data/` on publish (via reflinks where supported) without removing unrelated files in `data/`. Close all outputs before `main` returns.
- `cherries.tmp(path)` writes to `<study>/tmp/` and is never recorded.
- Under `DEBUG=1` (`DEBUG=1 python src/10-run.py`), `input` and `input_from` read the originals (`input_from` still verifies the upstream output) and `output` writes directly to `<study>/data/` with no run directory, Git capture, or log redirection.

## Git source capture and reproduction

- At `start()`, Cherries infers `project` from Git `origin` and captures `source.entry`, `source.base` (`git merge-base HEAD refs/remotes/origin/HEAD`), `source.head` (`HEAD`), `src/<script>.py`, and optional `src/diff.patch` against `source.base` (excluding `cherries/` and `exp/**/{assets,data,tmp}/`), without touching `HEAD`, branches, or the staging index.
- Later edits during a long run do not alter the captured source.
- Missing `origin` / `refs/remotes/origin/HEAD`, dirty Git LFS files, dirty or unborn submodules, and untracked nested Git repositories fail fast at `start()`. Committed LFS files and clean submodules are allowed.
- To reproduce code: create a clean worktree at `source.base`, apply `src/diff.patch` (if present) with `git apply --index`, compare `src/<script>.py`, then restore inputs separately.

## Inspect, annotate, and write reports

- All worktrees share `<main-worktree>/cherries/runs/YYYY/mm/dd/<UUIDv7>[.tmp]/` (date from local `time.start`). Use the bare run ID in every state for `path`, `show`, and `get_run`; `.tmp` appears only in directory names.
- Normal runs stream stdout/stderr in real time while writing timestamp-prefixed `logs/stdout.log`, `logs/stderr.log`, and `logs/root.log`. Keep logs separate from experiment inputs/outputs.
- `cherries log` lists the latest 20 `FINISHED` runs; filter with `--search` (name, description, entry path), `--tag`, `--param KEY=JSON`, or `--status RUNNING|FAILED|ALL`.
- Use `cherries path RUN` to access ordinary run files, `cherries show RUN` for `run.yaml`, `cherries verify RUN` for local integrity checks, `cherries edit RUN` for `name`/`description`/`tags`/`extras`, and `cherries add RUN SRC --as TARGET` for `assets/`, `reports/`, `README.md`, or `README.html`.
- Keep the study README and each run's `README.md` (or `README.html` for interactive layouts) updated with evidence and interpretation; use `reports/` only for multiple reports, save report images in `assets/`, and link via relative paths (`assets/img.png` or `../assets/img.png`).

## Lineage and cleanup

- `cherries log RUN` traces upstream dependencies: explicit `from_run` links follow only that producer; other nonempty inputs match every finished producer by SHA-256. Missing producers warn on stderr.
- Preview cleanup with `cherries prune --keep RUN --dry-run` (or `--tag TAG`). When `--tag` is given, at least one finished run in scope must match all tags. Pruning stops if a protected chain lacks an explicit producer, and local pruning also protects inputs already registered by `RUNNING` jobs.
- Local cleanup without `--project` covers every project in the shared store. `cherries rm RUN` deletes one record without a dependency check.
- `cherries gc --dry-run` previews failed local run cleanup; `cherries gc --remote --dry-run` previews dropping older Restic revisions and unreferenced packs.

## Restic configuration and archive workflow

- Repository priority: `CHERRIES_REMOTE` > `<worktree>/.config/cherries.toml` > `<main-worktree>/.config/cherries.toml` > `$XDG_CONFIG_HOME/liblaf/cherries/config.toml` (default `~/.config/liblaf/cherries/config.toml`).
- Both TOML files accept only `[restic]`: `remote` (required) and, in user config only, optional `password-file`. Relative paths resolve from the file's directory.
- For repo overrides, supply credentials via Restic password env vars (use an absolute path for `RESTIC_PASSWORD_FILE`; Cherries never passes `--insecure-no-password`).
- Use `cherries -C DIR` for another directory; put `--remote` after `log`, `show`, `rm`, `prune`, or `gc`. `push` and `pull` always use the archive.
- Bare `cherries log --remote` reads snapshot summaries in one query. Metadata queries cache immutable `snapshot_id -> run.yaml` files under `$XDG_CACHE_HOME/liblaf/cherries/restic/` and fetch misses concurrently with `restic dump --no-lock`.
- `cherries push [--tag TAG] [RUN ...]` or `cherries push --all` archives only the selected finished runs (select upstream runs explicitly if needed; re-push after local edits/reports). Snapshots carry tags `cherries,project:<project>,run:<UUIDv7>`.
- `cherries pull [--tag TAG] [--lineage] [--overwrite] [RUN ...]` restores the latest published revision. Without `--overwrite`, `pull --lineage` verifies and reuses matching local runs in the chain (including requested runs, preserving local reports) and pulls only missing ones; `pull` without `--lineage` rejects existing runs unless `--overwrite` is set.
- Verify remote archives directly with `restic -r REPO check` using the same credentials. Interrupted uploads can leave `cherries-incomplete` snapshots; inspect them separately with Restic.
