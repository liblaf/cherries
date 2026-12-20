# Reproduce a result

Check whether the saved code and inputs still produce the recorded
output. You'll run the calculation in a separate Git worktree so the
files in your current study stay untouched.

Use Bash at the root of your experiment project with Cherries active,
the project's Git history and a [local run](review.md). If you only have
an archive, [restore the run](restore.md) first. The commands below use
the [midpoint calculation](../tutorials/README.md) and uv.

## Find the recorded source

Choose the calculation to repeat from `cherries log`. Replace `RUN_ID`
with its ID to verify the saved files and inspect the recorded source.

```bash
cherries verify RUN_ID
cherries show RUN_ID
```

If verification fails, [restore a clean copy](restore.md) before continuing.
Otherwise, find `source.base` in the manifest. Start from this commit even
when `source.head` differs. The [saved patch](../explanation/storage.md#how-git-captures-the-source)
already includes changes committed on the branch.

## Recreate the code in a clean worktree

Replace `BASE_COMMIT` with the value of `source.base`. Choose an unused
directory beside your project for the worktree.

```bash
replay=../replay
git worktree add --detach "$replay" BASE_COMMIT
```

If Git can't find the commit, fetch the history containing it and retry.

Locate the saved run. Keep this shell open for the remaining steps so
you can refer to both directories.

```bash
run_dir=$(cherries path RUN_ID)
ls "$run_dir/src"
```

**If you see `diff.patch`**, review it in a text editor and apply it
only if you trust the changes. Skip this step if you see only the script.

```bash
git -C "$replay" apply --index "$run_dir/src/diff.patch"
```

Compare the entry script with the saved copy. For another experiment,
use the path in `source.entry` and the corresponding filename under `src/`.

```bash
cmp "$replay/exp/centroid/src/10-run.py" "$run_dir/src/10-run.py"
```

A match prints nothing. Resolve any difference before running the code.
For projects using submodules or Git LFS, retrieve the required commits
and objects too.

## Restore the inputs and compare outputs

The midpoint script reads only `points.csv`. Copy it into the new study
after checking that `data/` is local to the worktree.

```bash
study="$replay/exp/centroid"
mkdir -p "$study/data"
cp "$run_dir/inputs/points.csv" "$study/data/"
```

For other scripts, check `params` and `artifacts.inputs` before running.

- For `input`, put each saved file where the script expects it. Check
  absolute paths and any names changed with `name=`.
- For `input_from`, pass the original producer IDs and any configured
  digests. Linked worktrees share the run store. [Restore](restore.md)
  any missing producer named by `from_run`.

Run the calculation in a fresh environment using the restored lockfile.
This records a new run in the shared store. For a trial without a new record, use
[debug mode](record.md#try-a-change-without-recording).

```bash
uv run --directory "$replay" --isolated --locked python exp/centroid/src/10-run.py
```

For the tutorial's first run, the new `centroid.csv` should contain the
midpoint `(1, 2, 3)`. Compare it with the saved file byte for byte.

```bash
cmp "$study/data/centroid.csv" "$run_dir/outputs/centroid.csv"
```

A silent `cmp` confirms identical bytes. If the output format or
floating-point results can vary, compare the quantities that matter
at a documented tolerance.
