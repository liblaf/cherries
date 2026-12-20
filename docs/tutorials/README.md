# Recover your first result after a second run

You'll calculate the midpoint of two points, then move one point and run
the same script again. Both calculations write to `centroid.csv`. By the
end you'll have both answers and the exact inputs that produced each one.

You'll need Bash on Linux, Git, uv and Python 3.14 or newer. Start at the
root of your own Git project with a [remote named `origin`](../how-to/record.md#troubleshoot-git-errors).
Choose a project where `exp/centroid/` is unused.

Starting from scratch? Create a GitHub or GitLab repository with a README
for the first commit. Run `uv init --bare --python 3.14` in your local
checkout to start a Python project.

## Install Cherries in your project

Add Cherries and Polars, the library we'll use to read and write CSV files.
Activate the environment so you can run `python` and `cherries` directly.

```bash
uv add liblaf-cherries polars
source .venv/bin/activate
```

## Calculate the first midpoint

Create a **study**, the directory where you'll work. Keep the script in
`src/` and the files it reads and writes in `data/`. Add `/cherries/` and
`/exp/centroid/data/` to your project's `.gitignore` so the run records and
working files stay out of Git.

```bash
mkdir -p exp/centroid/src exp/centroid/data
```

Create `points.csv` with one row for each point.

```csv title="exp/centroid/data/points.csv"
x,y,z
0,1,2
2,3,4
```

Save this script as `10-run.py` in the study's `src/` directory.
You can also [download the script](example.py).

```python title="exp/centroid/src/10-run.py"
import polars as pl

from liblaf import cherries


def main() -> None:
    points = pl.read_csv(cherries.input("points.csv"))
    points.mean().write_csv(cherries.output("centroid.csv"))


if __name__ == "__main__":
    cherries.run(main)
```

Run the script. Look for the line that says `Cherries saved`. The long
value that follows is the **run ID** for this calculation.

```bash
python exp/centroid/src/10-run.py
```

The script averages each column of `points.csv` to get the midpoint.

```csv {.no-copy title="exp/centroid/data/centroid.csv"}
x,y,z
1.0,2.0,3.0
```

## Move one point

Replace the last row of `points.csv` to move the second point to
`(4, 5, 6)`. Where do you expect the midpoint to move?

```csv title="exp/centroid/data/points.csv"
x,y,z
0,1,2
4,5,6
```

Run the same script again. This time you'll see a different run ID.

```bash
python exp/centroid/src/10-run.py
```

The script overwrote `centroid.csv`. Moving one point by two units along
each axis moved the midpoint by one.

```csv {.no-copy title="exp/centroid/data/centroid.csv"}
x,y,z
2.0,3.0,4.0
```

## Find the saved copy

Each **run** keeps its own copies of the files you marked with
`cherries.input` and `cherries.output`. Search by script path to find
both runs in the centroid study.

```bash
cherries log --search centroid/src/10-run.py
```

The newest run comes first. Both rows have the same name, but each ID
matches a different `Cherries saved` message. Your IDs will differ.

```text {.no-copy title="Output — most recent run first"}
01a287f1-dc52-7474-968f-b511dc190f38    FINISHED    10-run
01a287f1-db39-76d1-9db7-c05b5255e46c    FINISHED    10-run
```

To find the first calculation's directory, replace `RUN_ID` with its ID
from your own list. If you ran the script twice, use the second row.

```bash
cherries path RUN_ID
```

## Recover the original points and answer

Open the directory printed by `cherries path`. Compare the two saved
files with their working copies in `exp/centroid/data/`.

| File in the run directory | What to compare | First run | After the second run |
| --- | --- | --- | --- |
| `inputs/points.csv` | Second point | `(2, 3, 4)` | `(4, 5, 6)` |
| `outputs/centroid.csv` | Midpoint | `(1, 2, 3)` | `(2, 3, 4)` |

You can return to either midpoint and the points that produced it with
the run ID, even after you close this shell.

Next, [find a result when you only know the filename](../how-to/review.md)
or [record an experiment of your own](../how-to/record.md).
