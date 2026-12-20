# 🍒 Cherries

[![Tests](https://github.com/liblaf/cherries/actions/workflows/python-test.yaml/badge.svg)](https://github.com/liblaf/cherries/actions/workflows/python-test.yaml)
[![PyPI](https://img.shields.io/pypi/v/liblaf-cherries)](https://pypi.org/project/liblaf-cherries/)

**Which inputs and code produced this CSV?** Cherries records each execution
of a Python experiment in its own directory. Even if you overwrite a working
file, you can open the saved inputs and outputs, read the logs and metrics,
and recover the source from Git and the recorded patch.

[Documentation](https://liblaf.github.io/cherries/) ·
[Tutorial](https://liblaf.github.io/cherries/tutorials/) ·
[Python API](https://liblaf.github.io/cherries/reference/liblaf/cherries/) ·
[CLI](https://liblaf.github.io/cherries/reference/cli/)

## Install in your project

Cherries runs on Linux with Python 3.14 or newer. Start in your own Git
project with an `origin` remote. Cherries uses the project's history to
record the code behind each result.

At the root of your uv project, install Cherries and Polars, the CSV
library used in this example. The [tutorial](https://liblaf.github.io/cherries/tutorials/)
also covers starting in a new repository.

```bash
uv add liblaf-cherries polars
source .venv/bin/activate
```

## Record a run

Create a study for a script that calculates the midpoint of two points.
Choose an unused `exp/centroid/` directory. [Ignore the run store and working
data](https://liblaf.github.io/cherries/reference/run-format/#directory-layout)
in Git so you can commit the script on its own.

```bash
mkdir -p exp/centroid/src exp/centroid/data
```

Save the two points in `exp/centroid/data/points.csv`.

```csv
x,y,z
0,1,2
2,3,4
```

Save this script as `exp/centroid/src/10-run.py`.

```python
import polars as pl

from liblaf import cherries


def main() -> None:
    points = pl.read_csv(cherries.input("points.csv"))
    points.mean().write_csv(cherries.output("centroid.csv"))


if __name__ == "__main__":
    cherries.run(main)
```

Run the script. The `Cherries saved` message gives you the run ID.

```bash
python exp/centroid/src/10-run.py
```

The script writes the midpoint to `exp/centroid/data/centroid.csv`.

```csv
x,y,z
1.0,2.0,3.0
```

Cherries also saved both CSV files under `cherries/` in your main Git
worktree. From any linked worktree, find the ID with `cherries log` and
use `cherries path RUN_ID` to locate the saved copies. Now [change one point
and compare the two results](https://liblaf.github.io/cherries/tutorials/#move-one-point)
or [adapt your own Python script](https://liblaf.github.io/cherries/how-to/record/).

## Work with a saved result

- [Find a file](https://liblaf.github.io/cherries/how-to/review/), [trace its inputs](https://liblaf.github.io/cherries/how-to/lineage/) or [attach a report](https://liblaf.github.io/cherries/how-to/report/).
- [Archive a run](https://liblaf.github.io/cherries/how-to/archive/) and [restore its files](https://liblaf.github.io/cherries/how-to/restore/) with [Restic](https://restic.net/) 0.17 or newer.
- [Recreate the original code and compare the output](https://liblaf.github.io/cherries/how-to/reproduce/).
