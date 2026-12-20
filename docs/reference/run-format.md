# Run format

`cherries path RUN` prints a local run directory. `cherries show RUN`
prints its `run.yaml` manifest. A run ID or the path to the run directory
identifies a local record.

## Directory layout

| Location | Path |
| --- | --- |
| Entry script | `<study>/src/<script>.py` |
| Working inputs and outputs | `<study>/data/` |
| Working scratch files | `<study>/tmp/` |
| Completed run | `<main-worktree>/cherries/runs/YYYY/mm/dd/<id>/` |
| Active or failed run | Same path with `.tmp` appended to the ID |

The entry script sits directly in a directory named `src`. The
[tutorial](../tutorials/README.md) uses `exp/centroid/src/10-run.py`.
A dated study name such as `exp/2026/12/18/centroid` is optional.

All checkouts in the same Git repository use the main worktree's run store.
Each worktree keeps its own study files. The date in
a run path comes from the original local date in `time.start`. Finishing
after midnight or restoring in another time zone preserves that date.

These repository `.gitignore` entries cover studies under `exp/`.

```gitignore title=".gitignore"
/cherries/
/exp/**/assets/
/exp/**/data/
/exp/**/tmp/
```

### Path helpers

Each helper returns an absolute path. Call `input`, `input_from` and
`output` only inside `main` or between `start()` and `end()`.

| Helper | Location | Capture |
| --- | --- | --- |
| [`input`][liblaf.cherries.input] | `<run>.tmp/inputs/<name>` | Copied on first registration from `<study>/data/` or an external path |
| [`input_from`][liblaf.cherries.input_from] | `<run>.tmp/inputs/<producer-id>/<name>` | Copied from the producer's `outputs/` and checked on registration |
| [`output`][liblaf.cherries.output] | `<run>.tmp/outputs/` | Indexed at `end()`, then synced to `<study>/data/` |
| [`tmp`][liblaf.cherries.tmp] | `<study>/tmp/` | Never registered as an artifact |

`output` and `tmp` create missing parent directories. Directory
registrations include files recursively. For overlapping input
registrations of the same source file, the first copy wins. By default,
`input` keeps the path relative to `data/` or uses the basename of an
external file. Use `name=` to choose another path under `inputs/`.
If a reader needs adjacent files, register the containing directory.
Copies use filesystem reflinks where supported.

In [debug mode](configuration.md#recording-mode), `input` and `input_from`
read the originals and `output` writes directly to `<study>/data/`.
Treat captured inputs as read-only. Paths inside `<run>.tmp/` move when
the run finishes.

### Files inside a run

| Path | Contents |
| --- | --- |
| `run.yaml` | [Manifest](#runyaml) |
| `inputs/`, `outputs/` | Registered files (`outputs/` written directly during the run and synced to `data/` on publish) |
| `logs/stdout.log`, `logs/stderr.log` | Timestamped standard output and error, including inherited child process streams |
| `logs/root.log` | Python root logger output |
| `metrics.jsonl` | Temporary stream of [metric rows](#metrics) during recording |
| `metrics.parquet` | Final metric rows, if any |
| `src/<script>.py` | Entry script copied at the start of the run |
| `src/diff.patch` | Git patch against `source.base` captured at the start of the run, if there are changes |
| `README.md`, `README.html`, `reports/`, `assets/` | Optional [reports and figures](../how-to/report.md) |

## `run.yaml`

The manifest is a UTF-8 YAML mapping. All top-level fields except
`description` are required. Duplicate keys and unknown top-level fields
are invalid.

| Field | Type and meaning |
| --- | --- |
| `id` | Run ID. Writers generate a UUIDv7. Matches the directory name without any `.tmp` suffix. |
| `version` | Nonempty string identifying the installed writer version. |
| `project` | Repository name from Git `origin` at the start of recording. |
| `name` | Display name. Defaults to the entry script's filename stem. |
| `description` | Optional string. Clearing it removes the key. |
| `tags` | List of strings for filtering and selection. |
| `extras` | Mapping of user annotations. |
| `time` | `start` and `end` as `YYYY-MM-DDTHH:MM:SS±HH:MM`. |
| `source` | Repository-relative `entry` path and full Git commit IDs `base` and `head`. |
| `params` | Parameter mapping. [`run`][liblaf.cherries.run] saves the configuration's `model_dump(mode="json")` or `{}` without a configuration. [`start`][liblaf.cherries.start] accepts a mapping directly. |
| `artifacts` | Separate `inputs` and `outputs` mappings keyed by relative file path. Each value contains a lowercase `sha256` digest and `size` in bytes. |

At startup, `source` is already populated and `time.end` is `null`.
Cherries derives [run status](../explanation/storage.md#what-a-tmp-directory-means)
from the directory and its lock. It stores no status field in `run.yaml`.
[`edit`](cli.md#annotate-and-add-reports)
can change `name`, `description`, `tags` and `extras` after completion.

Artifact paths use canonical relative POSIX paths with `/` separators
and no `..` components. Directories contribute one entry per file. Empty
directories have no entry. An empty file has `size: 0` and a digest.

Only inputs registered with `input_from` carry `from_run`, the upstream
run ID. Each such file has the key `<producer-id>/<output-path>`, so
two producers can supply files with the same name. Logs are separate
diagnostic files and contribute no lineage.

### Example manifest

This example shows the [tutorial's first calculation](../tutorials/README.md)
in a repository named `midpoint`.
Your run ID, installed version, timestamps and Git commits may differ.

```yaml title="run.yaml"
id: 01a287f1-db39-76d1-9db7-c05b5255e46c
version: 9.0.0
project: midpoint
name: 10-run
tags: []
extras: {}
time:
  start: '2026-12-18T14:58:24+08:00'
  end: '2026-12-18T14:58:24+08:00'
source:
  entry: exp/centroid/src/10-run.py
  base: ea3edef303c98175fc00b1bc2e449fa8ed5ce6c5
  head: ea3edef303c98175fc00b1bc2e449fa8ed5ce6c5
params: {}
artifacts:
  inputs:
    points.csv:
      sha256: 78a5a8623b5f962a2abcba47eb881f4a2e27752f15ab1c3a93b6cc6ea0ea59bf
      size: 18
  outputs:
    centroid.csv:
      sha256: d0d3d573aaacf8851527fe2f3e59725e21e3064c4777fbe148e2cc64a9418d21
      size: 18
```

## Source files

Recording captures the entry script and Git working tree at startup (`start()`).
Later edits during execution do not modify `source` or the files under `src/`.

| Item | Definition |
| --- | --- |
| `source.entry` | Entry script's path relative to the worktree root |
| `source.head` | Commit checked out at startup |
| `source.base` | Result of `git merge-base HEAD refs/remotes/origin/HEAD` |
| `src/diff.patch` | Binary-capable diff from `source.base` to the startup working tree, omitted when empty |

The patch includes changes committed since the base, staged and unstaged
changes, deletions and untracked files that Git does not ignore. Cherries
uses a temporary Git index and object directory. The user's staging area
stays intact.

Cherries excludes `cherries/`, `exp/**/assets/`, `exp/**/data/` and
`exp/**/tmp/`, even for committed changes since the base. Keep code outside
these reserved directories. Untracked files elsewhere can enter the patch
independently of artifact registration.

Dirty Git LFS files, dirty or unborn submodules and untracked nested Git
repositories block capture. Clean LFS and submodule references require
separate access to the objects and commits during [reproduction](../how-to/reproduce.md).

## Metrics

[`log_metric`][liblaf.cherries.log_metric] writes one row.
[`log_metrics`][liblaf.cherries.log_metrics] writes a batch in mapping order
with one step and timestamp. Cherries flushes each batch to `metrics.jsonl`.
At finalization it writes `metrics.parquet` and removes the JSONL file.

| Column | Polars type | Value |
| --- | --- | --- |
| `key` | `String` | Metric name |
| `value` | `Float64` | Numeric value, including non-finite values |
| `step` | `Int64` | Explicit step or current step, initially `0` |
| `timestamp_ms` | `Int64` | Explicit or current Unix time in milliseconds |

Logging leaves the current step unchanged. [`set_step`][liblaf.cherries.set_step]
changes it. JSONL encodes non-finite values as `"NaN"`, `"Infinity"` and
`"-Infinity"`. Parquet stores the corresponding floating-point values.

## What verify checks

`cherries verify RUN` checks the following conditions on a local record.

- The manifest matches the schema, directory ID, start date and completion state.
- All three log files exist, and `src/` contains the named entry script and at
  most one additional file, `diff.patch`.
- If `metrics.parquet` exists, its column names and types match the table above.
- The files under `inputs/` and `outputs/` match the manifest exactly, including
  each path, byte count and SHA-256 digest. Symlinks and files with multiple
  hard links fail artifact verification.

Only the registered inputs and outputs have content hashes in `run.yaml`.
Verification checks the local copy of each input independently of the producer.
It does not load upstream runs, compare source, logs, metrics or reports with
earlier copies, or rerun the calculation.
