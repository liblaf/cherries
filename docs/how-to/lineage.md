# Trace a result back to its inputs

Use `cherries lineage` to find earlier runs whose outputs match the inputs
of a result you want to keep. Start in your Git project with Cherries
active and [find the result's ID](review.md).

## Find possible producers

Start with the run that **used** the file. Replace `RUN_ID` with its ID
and look for the file under `artifacts.inputs` in the manifest.

```bash
cherries show RUN_ID
```

List the runs that could have supplied those inputs.

```bash
cherries lineage RUN_ID
```

The list includes your result and all matching runs upstream of it. It is
sorted by run ID. To check a particular match, use `cherries show` on
the other ID and compare its `artifacts.outputs` SHA-256 values with the
input's digest.

Different filenames can match. If several runs wrote the same bytes,
[the match alone cannot distinguish them](../design/cherries/storage.md#how-lineage-works).
If only your result appears, check whether the input was empty, modified,
or produced in a different store. For an archived result, use
`cherries --project PROJECT --remote lineage RUN_ID` with the archive configured.

## Use a saved output in another experiment

To preserve a link to a particular result, copy the saved output unchanged
and register that copy as an input to the next calculation. You can record
the producer's ID in `extras` as well if you need to distinguish identical
outputs.

For example, use the [first midpoint](../tutorials/README.md) to calculate
its squared distance from the origin. Replace `CENTROID_ID` with the
midpoint run's ID and start a new study in `exp/distance/`.

```bash
source_dir=$(cherries path CENTROID_ID)
mkdir -p exp/distance/src exp/distance/data
cp "$source_dir/outputs/centroid.csv" exp/distance/data/baseline.csv
```

Save the distance calculation in the new study. Use `cherries.input`
to tell Cherries that `baseline.csv` contributed to this result.

```python title="exp/distance/src/20-distance.py"
import polars as pl

from liblaf import cherries


def main() -> None:
    x, y, z = pl.read_csv(cherries.input("baseline.csv")).row(0)
    squared = x * x + y * y + z * z
    cherries.output("squared-distance.txt").write_text(f"{squared:g}\n")


if __name__ == "__main__":
    cherries.run(main)
```

Run the calculation and note the ID after `Cherries saved`.

```bash
python exp/distance/src/20-distance.py
```

For the midpoint `(1, 2, 3)`, the file `exp/distance/data/squared-distance.txt`
contains `14`, the sum of the three squared coordinates.

Replace `DISTANCE_ID` with the distance run's ID to see where its input came
from. You can find the ID again with `cherries list --search 20-distance`.

```bash
cherries lineage DISTANCE_ID
```

The list should include both the distance run and the centroid run, even
though you renamed the file. To [archive both runs](archive.md#publish-a-run),
select the distance run and include `--lineage`.
