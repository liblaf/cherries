---
name: run-cherries-experiments
description: Record and analyze Python experiments with Cherries local runs, diff.patch source capture, artifact lineage pruning, and Restic archives.
---

# Cherries experiments

Read the study README and existing run README/reports before continuing research.

Use `<repo>/exp/YYYY/mm/dd/<study>/src/<script>.py`, with working inputs/outputs
in `data/`, figures and report media in `assets/`, and debug intermediates in
`tmp/`. Define all parameters in the script using `cherries.BaseConfig`, and end
with `cherries.run(main)`. Use a synchronous entrypoint. `run` returns the
value from `main` in both recording and debug modes. For a recorded run,
find the ID in the `Cherries saved` message or `cherries list`.
Both modes share the study's `data/` directory. Ignore `assets/`, `data/`,
`tmp/` and repository `cherries/` in Git.

`input()` and `output()` return absolute working paths inside `data/`. Cherries
saves inputs declared at module scope when recording starts and new inputs
declared during execution on the first `input()` call. Keep inputs unchanged
throughout the run. Write results to separate `output()` paths and close files
before returning from `main` so Cherries can save their final contents.
`tmp()` uses `tmp/` and is never collected.

During normal recording, Cherries checks Git state at `start()` and captures
`source.entry`, `source.base` (`git merge-base HEAD refs/remotes/origin/HEAD`;
fails fast if `refs/remotes/origin/HEAD` is missing or unrelated), `source.head`
(`HEAD`), and optional `src/diff.patch` against `source.base` at `end()`
(excluding `cherries/` and study `assets/`/`data/`/`tmp/`), without touching
`HEAD`, branches or the staging index. Default `project` is extracted from the
`origin` remote URL (fails fast if missing). Dirty Git LFS files, dirty or
unborn Git submodules, and untracked nested Git repositories are rejected;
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
unused runs (works locally and with `--remote`). Check the project scope
and inspect `prune --dry-run` before any authorized deletion. Local cleanup
without `--project` covers every project in the store. Use `--unfinished`
only to include abandoned runs.

Set `remote` and an optional `password-file` under `[restic]` in
`~/.config/cherries/config.toml`. Relative paths resolve from that directory.
`--remote RESTIC_REPO`, `CHERRIES_REMOTE` and `remote` under `[restic]`
in `<repo>/cherries.toml` override the user configuration in that order.
For overrides, supply credentials through Restic's password environment
variables.

`list`/`show`/`lineage`/`prune`/`remove` default to local unless you pass
`--remote`. `push`/`pull`/`gc` use the configured default remote automatically.
Use `cherries push --all` for the
whole project or `cherries push [RUN ...] [--tag TAG] [--lineage]`
(automatically skipping `*.tmp/`) to archive runs as Restic snapshots tagged
`cherries,project:<project>,run:<UUIDv7>`, and `cherries pull [RUN ...] [--tag TAG] [--lineage] [--overwrite]`
to restore them locally. Edit/add locally and re-push to publish revisions.
Verify local runs with `cherries verify RUN` and remote archives with
`restic -r REPO check` using the same credentials. Interrupted uploads can
leave `cherries-incomplete` snapshots. Inspect them separately with Restic.
