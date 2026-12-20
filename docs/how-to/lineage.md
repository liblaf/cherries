# Trace a result back to its inputs

Use `cherries log RUN_ID` to find the runs behind a result you want to keep.
Start in your Git project with Cherries active and
[find the result's ID](review.md).

## Find possible producers

Start with the run that **used** the file. Replace `RUN_ID` with its ID
and look for the file under `artifacts.inputs` in the manifest.

```bash
cherries show RUN_ID
```

An input with a `from_run` field names its producer. To see the full
chain of dependencies, run the following command.

```bash
cherries log RUN_ID
```

The list includes your result and its available upstream runs, newest
ID first. A warning names each missing producer. Check the project scope
or [restore the missing run](restore.md) and try again. To inspect the
archive, use `cherries log --remote RUN_ID`.

For inputs without `from_run`, Cherries compares nonempty files by their
SHA-256 digests. Different filenames can match. If several runs wrote the
same bytes, [each is a possible producer](../explanation/storage.md#how-lineage-works).

## Use a saved output in another experiment

Use [`input_from`][liblaf.cherries.input_from] to read an output directly
from a finished local run. For example, calculate the squared distance
of the [first midpoint](../tutorials/README.md) from the origin, even
after the second calculation overwrites the working CSV.

```bash
mkdir -p exp/distance/src
```

Save the distance calculation in the new study.

```python title="exp/distance/src/20-distance.py"
import polars as pl

from liblaf import cherries


class Config(cherries.BaseConfig):
    centroid_id: str
    digest: str | None = None


def main(cfg: Config) -> None:
    path = cherries.input_from(cfg.centroid_id, "centroid.csv", cfg.digest)
    x, y, z = pl.read_csv(path).row(0)
    squared = x * x + y * y + z * z
    cherries.output("squared-distance.txt").write_text(f"{squared:g}\n")


if __name__ == "__main__":
    cherries.run(main)
```

Replace `CENTROID_ID` with the first midpoint's run ID. For a reproducible
reference, take `DIGEST` from the `sha256` field of `centroid.csv` under
`artifacts.outputs` in `cherries show CENTROID_ID`.

```bash
python exp/distance/src/20-distance.py --centroid-id CENTROID_ID --digest DIGEST
```

You can omit `--digest DIGEST`. Cherries still checks the file against
the producer's manifest. To use a directory, pass its path relative to
`outputs/` and omit the digest. Cherries checks each file in the directory.

For the midpoint `(1, 2, 3)`, the file `exp/distance/data/squared-distance.txt`
contains `14`, the sum of the three squared coordinates.

Replace `DISTANCE_ID` with the distance run's ID to see where its input came
from. You can find the ID again with `cherries log --search distance/src/20-distance.py`.

```bash
cherries log DISTANCE_ID
```

The list should include the distance run and the selected centroid run.
To [archive both runs](archive.md#include-upstream-runs) for the first time,
use `cherries push CENTROID_ID DISTANCE_ID`. If the midpoint is already
archived, `cherries push DISTANCE_ID` is enough.
