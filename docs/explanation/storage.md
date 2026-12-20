# What survives a rerun?

Imagine opening `centroid.csv` on Friday to check a number you reported
on Monday. The filename is right, but the number has changed. Did the
data change, did the code change, or did both change?

Cherries keeps two kinds of directories. The **study** is where you work.
Each time you run the script, it can write to the same paths. A **run**
keeps the inputs and outputs registered for one execution. All branches
and linked worktrees of a repository share one run store under
`<main-worktree>/cherries/`. Switching branches leaves those records in place.

In the [midpoint experiment](../tutorials/README.md), only the second
point moves. After two executions, all three rows below exist at once.

| Where you look | Second point | Midpoint |
| --- | --- | --- |
| Study (`data/`) | `(4, 5, 6)` | `(2, 3, 4)` |
| First run (`inputs/` and `outputs/`) | `(2, 3, 4)` | `(1, 2, 3)` |
| Second run (`inputs/` and `outputs/`) | `(4, 5, 6)` | `(2, 3, 4)` |

The first run lets you recover Monday's numbers. Explaining where they
came from also requires knowing when Cherries took the copies.

## When files are saved

An experiment can spend hours between reading its first input and
writing its last output. Cherries saves the two at different times.

Configuration fields hold paths. Once command-line overrides have been
applied, the script calls [`input`][liblaf.cherries.input] inside the run
to register the selected file. Cherries copies it into the run and returns
the copy. If another job replaces the working file while you calculate,
your script still reads the version it recorded.

When the input comes from a previous run, [`input_from`][liblaf.cherries.input_from]
checks the named output against that run's manifest and returns a copy
inside the current run. It also records which run produced the file.

During recording, [`output`][liblaf.cherries.output] returns a path inside
the active run's own `outputs/`. Finish all writes before `main` returns,
including those in child processes. Cherries then hashes and publishes
the outputs and copies them into this study's `data/`.

**The working directory can contain files from several runs.** If one run
writes `pack/a` and `pack/b` and the next writes only `pack/a`, both files
remain in `data/pack/`. Use `input("pack")` for the current contents or
`input_from(run_id, "pack")` for exactly what that run produced.

This distinction matters in [debug mode](../reference/configuration.md#recording-mode). The
script reads the original files and writes outputs directly inside
`<study>/data/` without creating a new run.

### What a `.tmp` directory means

The run ID stays the same throughout a calculation. Cherries uses the
directory name and its lock to tell whether the result is ready.

| Status | Directory | Meaning |
| --- | --- | --- |
| `RUNNING` | `<id>.tmp` with a live lock | The writer may still be saving files. |
| `FINISHED` | `<id>` | Cherries published the run by renaming the directory. |
| `FAILED` | `<id>.tmp` without a live lock | The writer stopped before publication. |

The `Cherries saved` message appears after publication, when the run
is available to other experiments. If the later
copy to the study's `data/` fails, the script reports the error and
the published run remains `FINISHED`.

Cherries closes the logs just before publication. If `main` raises or
saving the record fails, [check the logs](../how-to/review.md#inspect-an-unfinished-run)
for the traceback. A missing output, for example, leaves a failed run
with the other outputs and metrics. An abrupt termination can leave less.

## How Git captures the source

Two executions can have the same Git commit and different code. For
example, the tutorial creates a new script in `src/` without committing
it. A commit ID alone would leave the script out. Keeping only that
script would miss changes to the modules it imports.

Cherries saves the entry script separately and describes the rest of the
working tree relative to a Git commit. To choose that commit, it looks
for the common ancestor of your current commit (`HEAD`) and the default
branch of `origin`. Git keeps a local pointer to that branch called
[`origin/HEAD`](../how-to/record.md#troubleshoot-git-errors).

Consider a branch with two commits and an uncommitted edit.

```text title="Git history"
A ── B ── C     origin/HEAD
     └── D ── E HEAD, plus the working edit
```

Here `source.base` is `B`, the common ancestor, and `source.head` is `E`.
The patch describes the combined change from `B` through `D`, `E` and
the edit. That is why [reproduction](../how-to/reproduce.md) starts
at `B`. Even if the branch disappears, Git can supply the unchanged
files as long as the repository still contains `B`.

Recording captures the entry script and Git working tree at **startup**
(`start()`), before `main` begins. Editing a module or switching branches while
a long job is running therefore does not alter the source snapshot recorded for
that run. The [source capture rules](../reference/run-format.md#source-files)
also explain which untracked files, large files and submodules can be
recovered from a run.

## How lineage works

Suppose two runs produced identical copies of `centroid.csv`. The
[distance calculation](../how-to/lineage.md) selects one of them with
`input_from`. Cherries records its ID in `from_run` and follows only that
producer for this input, even for an empty file. The recorded output path,
digest and size must agree across both manifests. Another run with the
same output cannot take its place.

Each run saves a copy of its inputs, so the distance result can be archived
on its own. If the midpoint run is missing, `cherries log RUN_ID` reports
its ID and shows the available history. You can still read the saved CSV.
To run the original script again, `input_from` needs the midpoint run
itself. A full restore with `pull --lineage` and cleanup with `prune` both
require the explicit links they follow to be complete.

If you copy the CSV into your study and pass it to `input`, Cherries
has only the contents to go on. It finds **every** finished run in
scope with a matching nonempty output by SHA-256. Renaming the CSV
preserves that match. Changing the formatting can break it even when
all the numbers stay the same.

Cherries applies these rules in turn to each upstream run's inputs.

This explains the direction of [cleanup](../how-to/cleanup.md).
Keeping the distance result also protects the midpoint it uses.
Keeping just the midpoint leaves later calculations unprotected.
While a calculation runs, local cleanup also follows the inputs it has
already registered. Registration and publication wait for an ongoing
prune to finish, and pruning waits for either operation in progress.
The set of matches can change when you change projects or stores.

## How Restic identifies a run

An **archive** keeps a second copy of a run. The first time you push
Monday's result, Restic saves a snapshot. On Friday you might attach a
report and push again. The experiment still ran only once, so there is
one **run ID** and now two **snapshot IDs**. Restic can reuse the previous
snapshot when it detects no changes.

A backup can leave a partial snapshot behind if interrupted. Cherries
marks a new snapshot as incomplete until Restic reports success. Only
then does it publish that revision. A later [restore](../how-to/restore.md)
selects the newest published revision, so a failed upload cannot take
the place of the last successful one.

Restoring brings back the run directory. The Git base commit, dependency
environment and working study are separate. This is why recovering a
CSV and reproducing a calculation are different tasks. Because every Restic
snapshot ID is content-addressed and immutable, Cherries also caches fetched
`run.yaml` manifests locally under `$XDG_CACHE_HOME/liblaf/cherries/restic/` while
keeping Restic snapshots as the single source of truth.
