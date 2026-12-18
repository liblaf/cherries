# Add a report to a run

Keep a conclusion with the exact result it describes. Start in a Git
checkout with Cherries active and a completed local run. If you have
only a filename, [find the run ID](review.md) first.

## Label the result

Choose a run from `cherries list`. Replace `RUN_ID` with its ID to see
the saved inputs, outputs and existing annotations before editing.

```bash
cherries show RUN_ID
```

For the original [midpoint](../tutorials/README.md), the following command
replaces the description, adds a tag and records the point count as a
number. Adapt the text and the value to your result.

```bash
cherries edit RUN_ID --description "Midpoint of the original pair" \
    --add-tag reviewed --extra 'point_count=2'
```

Find the run by its new tag and description.

```bash
cherries list --tag reviewed --search Midpoint
```

The ID should appear in the listing. `cherries show` displays the count
under `extras`. The experiment's recorded `params` stay fixed.

## Attach a finding

Use `README.md` for the main report. **An existing file at the target
path will be replaced.** Check the directory printed by `cherries path`
first. Use a new path such as `reports/midpoint.md` to keep a second report.

```bash
cherries path RUN_ID
```

Use your own report or save this example as `result.md` in your project root.

```markdown title="result.md"
# Midpoint

The first pair averages to (1, 2, 3).
```

Attach the report to the run. The command prints the saved file's path.

```bash
cherries add RUN_ID result.md --as README.md
```

For a figure, use `cherries add RUN_ID plot.png --as assets/plot.png`.
Link to `assets/plot.png` from the main report or `../assets/plot.png`
from a report in `reports/`.

These changes are local. [Push the run again](archive.md#publish-a-run)
to make the updated report available in the archive.
