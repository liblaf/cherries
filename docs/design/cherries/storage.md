# What survives a rerun?

Imagine opening `centroid.csv` on Friday to check a number you reported
on Monday. The filename is right, but the number has changed. Did the
data change, did the code change, or did both change?

Cherries keeps two kinds of directories. The **study** is where you work.
Each time you run the script, it can write to the same paths. A **run**
keeps the inputs and outputs registered for one execution. Its ID lets
you refer to that execution even if the study changes again.

In the [midpoint experiment](../../tutorials/README.md), only the second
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

When the script calls [`input`][liblaf.cherries.input] during a run,
Cherries saves the file before returning its resolved path (which may live
inside `<study>/data/` or at an external path). An input declared earlier at
module scope is ready to copy as soon as recording starts. In either case, the
calculation still reads the source path. If another process replaces it between
capture and reading, the saved bytes can differ from the ones the calculation
saw.

An [`output`][liblaf.cherries.output] must be called while a run is active.
During a recorded run, it returns an isolated path inside
`<run-dir>.tmp/outputs/` so concurrent runs never overwrite each other and
stale files in `<study>/data/` are never collected by accident. When the
calculation finishes cleanly, Cherries hashes those outputs and syncs them back
to `<study>/data/` using reflinks where supported. A worker that keeps writing
after `main` returns can still leave both the saved output and the logs
incomplete.

This distinction matters in [debug mode](../../reference/configuration.md#recording-mode). The
script still reads inputs and writes outputs directly inside `<study>/data/`
without creating a new run. Your earlier saved copies remain intact.

### What a `.tmp` directory means

During a run, the input may already be safe while the result is still
being written. Cherries keeps the directory locked and gives it a `.tmp`
suffix. On success a single rename removes the suffix. That's when the
run appears in the default listing.

A missing input stops recording at capture time. A missing output prevents
completion. If `main` raises, Cherries tries to save the traceback,
available outputs and metrics before raising the exception again (source was
already captured at startup).
An abrupt termination can leave much less. This explains why [unfinished
runs](../../how-to/review.md#inspect-an-unfinished-run) may have an end
time and even a result file, yet never appear in `cherries list`.

## How Git captures the source

Two executions can have the same Git commit and different code. For
example, the tutorial creates a new script in `src/` without committing
it. A commit ID alone would leave the script out. Keeping only that
script would miss changes to the modules it imports.

Cherries saves the entry script separately and describes the rest of the
working tree relative to a Git commit. To choose that commit, it looks
for the common ancestor of your current commit (`HEAD`) and the default
branch of `origin`. Git keeps a local pointer to that branch called
[`origin/HEAD`](../../how-to/record.md#troubleshoot-git-errors).

Consider a branch with two commits and an uncommitted edit.

```text title="Git history"
A ── B ── C     origin/HEAD
     └── D ── E HEAD, plus the working edit
```

Here `source.base` is `B`, the common ancestor, and `source.head` is `E`.
The patch describes the combined change from `B` through `D`, `E` and
the edit. That is why [reproduction](../../how-to/reproduce.md) starts
at `B`. Even if the branch disappears, Git can supply the unchanged
files as long as the repository still contains `B`.

Recording captures the entry script and Git working tree at **startup**
(`start()`), before `main` begins. Editing a module or switching branches while
a long job is running therefore does not alter the source snapshot recorded for
that run. The [source capture rules](../../reference/run-format.md#source-files)
also explain which untracked files, large files and submodules can be
recovered from a run.

## How lineage works

Suppose you copy Monday's `centroid.csv` to `baseline.csv` for a
[distance calculation](../../how-to/lineage.md). The filenames differ,
but the two files still have the same SHA-256 digest. Cherries uses that
digest to connect the distance run's input to the midpoint run's output.

For each nonempty input, Cherries finds **every** completed run in scope
with a matching output. It follows the inputs of those runs in turn.
Each digest needs to be followed only once, even if a cycle leads back
to it. Empty files are recorded and verified but create no links.

Two independent calculations can produce identical bytes. Both then
appear as possible producers. Conversely, changing a CSV's formatting
can break the link while keeping every number the same. The result
describes a match in content. It can't establish who copied a file or
when.

This explains the direction of [cleanup](../../how-to/cleanup.md).
Keeping the distance result also protects the midpoint it uses.
Keeping just the midpoint leaves later calculations unprotected.
The set of matches can change when you change projects or stores.

## How Restic identifies a run

An **archive** keeps a second copy of a run. The first time you push
Monday's result, Restic saves a snapshot. On Friday you might attach a
report and push again. The experiment still ran only once, so there is
one **run ID** and now two **snapshot IDs**. A repeat push without
changes reuses the previous snapshot.

A backup can leave a partial snapshot behind if interrupted. Cherries
marks a new snapshot as incomplete until Restic reports success. Only
then does it publish that revision. A later [restore](../../how-to/restore.md)
selects the newest published revision, so a failed upload cannot take
the place of the last successful one.

Restoring brings back the run directory. The Git base commit, dependency
environment and working study are separate. This is why recovering a
CSV and reproducing a calculation are different tasks. Because every Restic
snapshot ID is content-addressed and immutable, Cherries also caches fetched
`run.yaml` manifests locally under `$XDG_CACHE_HOME/cherries/restic/` while
keeping Restic snapshots as the single source of truth.
