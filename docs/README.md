# Cherries

Cherries records Python experiments. Tell it which files your script
reads and writes, and each run gets its own copies. You can keep writing
to the same `centroid.csv` and still open yesterday's result, see which
points went into it and recover the code that calculated it.

## Start here

In [your **first experiment**](tutorials/README.md), you'll calculate
the midpoint of two points, move one point and recover the original
answer after the script overwrites it. Your runs stay on your machine.

The tutorial walks you through installing [Cherries](https://pypi.org/project/liblaf-cherries/)
with uv in your own Git project. You'll need Linux, Python 3.14+ and Bash.

## Work on your own experiment

| What do you have? | What do you want to do? |
| --- | --- |
| A Python script | [Record its settings, files and measurements](how-to/record.md) |
| A filename | [Find the right run and recover its output](how-to/review.md) |
| A failed run | [Find its logs](how-to/review.md#inspect-an-unfinished-run) |
| A result to share | [Add a description, tag or report](how-to/report.md) |
| A result that depends on earlier work | [Trace its inputs back to other runs](how-to/lineage.md) |
| A run to back up | [Archive it with Restic](how-to/archive.md) |
| An archived run | [Restore its files](how-to/restore.md) |
| A result to check | [Rerun the saved code and compare outputs](how-to/reproduce.md) |
| A store you want to clean up | [Preview which runs and revisions would be removed](how-to/cleanup.md) |

## Look up a detail

- [Python API][liblaf.cherries] and [command-line reference](design/cherries/cli.md)
- [Archive settings and recording mode](reference/configuration.md)
- [Directory layout, `run.yaml` and metrics](reference/run-format.md)

[How recording works](design/cherries/storage.md) explains what survives
a rerun, what Git supplies and what a matching file can tell you about
two experiments.
