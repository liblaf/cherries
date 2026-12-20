# Find a saved output

If a script has overwritten a result, you can recover the earlier copy
from its run directory. Start in the **main Git checkout** with the
Cherries environment active. In a linked worktree, `git worktree list`
shows the main checkout first.

## Find the run that produced a file

**If you know the filename**, search the saved files. Replace
`centroid.csv` with the name you're looking for.

```bash
find cherries/runs -type f -name 'centroid.csv'
```

After the [midpoint tutorial](../tutorials/README.md), you'll see two
matches like these, in either order.

```text {.no-copy title="Output — matching files"}
cherries/runs/2026/12/18/01a287f1-db39-76d1-9db7-c05b5255e46c/outputs/centroid.csv
cherries/runs/2026/12/18/01a287f1-dc52-7474-968f-b511dc190f38/outputs/centroid.csv
```

Each path tells you how the run used the file. A run that produced it
lists it under `outputs/`. A run that read it lists it under `inputs/`.
A run directory ending in `.tmp` belongs to an [unfinished run](#inspect-an-unfinished-run).
Omit the suffix when copying its ID from a path.

Open the matching files. For the original midpoint, look for the row
`1.0,2.0,3.0`. The directory name immediately before `outputs/` is the
**run ID**. Use it to [check the run](#check-a-candidate).

**If you know the study or script**, search for part of its path.
Including the study directory distinguishes scripts with the same name.

```bash
cherries log --search centroid/src/10-run.py
```

The first column is the ID. `--search` matches the entry script path,
run name and description. Use `find` above for output filenames.
[Log filters](../reference/cli.md#query-and-locate) can narrow the
results by tag or parameter.

## Check a candidate

Replace `RUN_ID` with the ID you found to see the run's manifest.

```bash
cherries show RUN_ID
```

If several files match, compare `time.start`, `project` and `source.entry`
for each candidate. Check the paths under `artifacts.inputs` and
`artifacts.outputs`.

Verify the saved files before copying them. Success is silent.
If the check fails, stop and look for [another copy](restore.md).

```bash
cherries verify RUN_ID
```

## Recover the files

Find the directory for the verified run.

```bash
cherries path RUN_ID
```

Open that directory and copy the files you need to a new folder so your
current study stays untouched. For the first midpoint, take both files.

- `inputs/points.csv` contains the original points `(0, 1, 2)` and `(2, 3, 4)`.
- `outputs/centroid.csv` contains their midpoint `(1, 2, 3)`.

If you need to establish how the result was calculated, [rerun the saved
code](reproduce.md). To make this ID easier to find next time,
[add a description or report](report.md).

## Inspect an unfinished run

Find runs that stopped before publishing their results.

```bash
cherries log --status FAILED
```

Use `cherries log --status RUNNING` to check active jobs or
`cherries log --status ALL` to see them alongside finished and failed
runs. The second column shows the status.

Use the first column as `RUN_ID` for either status.

```bash
cherries path RUN_ID
```

In that directory, look near the end of `logs/stderr.log` for a traceback
or a missing file. Python's root logger writes to `logs/root.log`.

An active process may still be writing logs. If it finishes, the directory
moves. Run `cherries path RUN_ID` again with the same ID to find it.
In Python, pass that ID to `cherries.get_run` and read its
[`status`][liblaf.cherries.Run.status] property.
