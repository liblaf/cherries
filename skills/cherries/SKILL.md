---
name: cherries
description: Record and analyze Python experiments with Cherries local runs, diff.patch source capture, artifact lineage pruning, and Restic archives.
---

# Cherries experiments

Read the study README and existing run README/reports before continuing research.

Use `<repo>/exp/YYYY/mm/dd/<study>/src/<script>.py`, with working inputs/outputs
in `data/`, figures and report media in `assets/`, and debug intermediates in
`tmp/`. Define parameters using `cherries.BaseConfig` (a `pydantic-settings`
`BaseSettings` subclass with kebab-case CLI flags and `--flag`/`--no-flag`
booleans), and end with `cherries.run(main)` (or pass `config=` explicitly to
skip CLI parsing). `run` parses config before `start()`, uses a synchronous
entrypoint, and returns the value from `main` in both recording and debug modes.
Use `cherries.active_run()` inside a run (or `with cherries.start() as run:`)
to access `run.id` and `run.dir`, and `cherries.get_run(run_id)` to query saved
local runs from Python. Ignore `assets/`, `data/`, `tmp/` and repository
`cherries/` in Git.

`input(path, *, name=None)` resolves relative paths under `<study>/data/` and
also accepts external paths anywhere on disk (defaulting to the resolved
basename, or explicit `name=` under `inputs/`). Cherries saves inputs declared
at module scope when recording starts and new inputs declared during execution
on the first `input()` call. Keep inputs unchanged throughout the run.
`output(path)` must be called while a run is active (`start()` / inside `main`);
during normal recording it returns an isolated path inside
`<run-dir>.tmp/outputs/` and syncs recorded outputs back to `<study>/data/` on
successful completion (via reflink where supported). Close all outputs before
returning from `main`. `tmp()` uses `tmp/` and is never collected.

During normal recording, Cherries captures Git state at `start()`:
`source.entry`, `source.base` (`git merge-base HEAD refs/remotes/origin/HEAD`;
fails fast if `refs/remotes/origin/HEAD` is missing or unrelated), `source.head`
(`HEAD`), `src/<script>.py`, and optional `src/diff.patch` against `source.base`
(excluding `cherries/` and study `assets/`/`data/`/`tmp/`), without touching
`HEAD`, branches or the staging index. Later edits during a long run do not
alter the captured source. Default `project` is extracted from the `origin`
remote URL (fails fast if missing). Dirty Git LFS files, dirty or unborn Git
submodules, and untracked nested Git repositories are rejected at `start()`;
committed LFS files and clean submodules are allowed. Use
`DEBUG=1 python src/10-run.py` to run once without recording or requiring Git.
To replay code, create a clean worktree at `source.base`, apply the optional
patch with `git apply --index`, compare the saved entry script, then restore
the input files separately.

Local runs live in `<main-repo>/cherries/runs/YYYY/mm/dd/<UUIDv7>[.tmp]/`
(shared across Git worktrees; date taken strictly from `run.yaml` `time.start`).
Entry scripts must reside directly in `<study>/src/`. Normal runs stream raw
stdout/stderr to the terminal in real time while recording timestamp-prefixed
`logs/stdout.log` and `logs/stderr.log` plus `logs/root.log` via `liblaf.logging`.
Because local runs are ordinary folders, use `cherries path RUN` to locate a run
for direct `ls`/`cp`/reading, `cherries list`/`show` to query metadata,
`cherries edit` for descriptions/tags/extras, and `cherries add` for post-run
`assets/`, `reports/`, `README.md` or `README.html`.

Maintain the study README and each run's `README.md` (or `README.html` for
complex/interactive layouts) with evidence and interpretation; use `reports/`
only when a run has multiple reports, save report images in `assets/`, and
reference them via relative paths (`assets/img.png` or `../assets/img.png`).

Use `cherries lineage` and `cherries prune` (with explicit run IDs and/or
`--tag`) to trace and retain transitive SHA-256 artifact dependencies and remove
unused completed runs (works locally and with `--remote`). Check the project
scope and inspect `prune --dry-run` before any authorized deletion. Local
cleanup without `--project` covers every project in the store. Use
`cherries gc [--dry-run]` to remove inactive local `.tmp` runs without touching
completed runs, and `cherries --remote gc [--dry-run]` to compact old Restic
revisions and prune unreferenced packs.

Set `remote` and an optional `password-file` under `[restic]` in
`~/.config/cherries/config.toml`. Relative paths resolve from that directory.
`--remote RESTIC_REPO`, `CHERRIES_REMOTE` and `remote` under `[restic]`
in `<repo>/cherries.toml` override the user configuration in that order.
For overrides, supply credentials through Restic's password environment
variables (Cherries never passes `--insecure-no-password`).

`list`/`show`/`lineage`/`prune`/`remove`/`gc` default to local unless you pass
`--remote`. `push`/`pull` use the configured default remote automatically.
Bare `cherries --remote list` queries `restic snapshots --json` once without
dumping `run.yaml`; metadata queries cache immutable `snapshot_id -> run.yaml`
entries under `$XDG_CACHE_HOME/cherries/restic/` and fetch misses concurrently
with `restic dump --no-lock`. Use `cherries push --all` for the whole project
or `cherries push [RUN ...] [--tag TAG] [--lineage]` (`--all` and `--tag` skip
`*.tmp/`, while explicit `.tmp` targets are rejected) to archive runs as Restic snapshots tagged
`cherries,project:<project>,run:<UUIDv7>`, and
`cherries pull [RUN ...] [--tag TAG] [--lineage] [--overwrite]` to restore them
locally. Edit/add locally and re-push to publish revisions. Verify local runs
with `cherries verify RUN` and remote archives with `restic -r REPO check` using
the same credentials. Interrupted uploads can leave `cherries-incomplete`
snapshots. Inspect them separately with Restic.
