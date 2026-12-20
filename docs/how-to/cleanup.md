# Preview cleanup before deleting runs

Start with the **final results you want to keep**. Cherries follows
dependencies back to their inputs. Keeping an input alone leaves later
results eligible for removal.

All cleanup commands on this page use `--dry-run`. Keep that flag while
comparing selections.

## Preview what cleanup would keep

At the root of your experiment project, choose a result to keep from
`cherries log`. Use its ID for `RUN_ID` and look up its `project`.

```bash
cherries show RUN_ID
```

Replace `PROJECT` with that name to limit the preview to its runs.

```bash
cherries --project PROJECT prune --keep RUN_ID --dry-run
```

Read both lists. `keep` contains the result and its [upstream runs](lineage.md).
It also includes the upstream runs of active jobs in this project, even
in another worktree. Only finished runs appear in `keep` and `remove`.

For example, while a distance calculation uses a saved midpoint, local
`prune` protects that midpoint as soon as `input_from` registers it.
**This protection ends when the calculation finishes or fails.** Select
the finished distance run to keep both results. If a job will read an
input later, include its producer explicitly until the job registers it.

If a required `from_run` ID is outside the project or missing, the
preview stops. Check the project scope and restore any missing producer
before pruning.

If a needed run appears under `remove`, add its ID after `--keep` and
preview again. To keep all runs tagged `reviewed` as well as your chosen
result, use the following command.

```bash
cherries --project PROJECT prune --keep RUN_ID --tag reviewed --dry-run
```

Omitting `--project` locally puts **every project in the shared store**
in scope. Local `prune` leaves unfinished records untouched. To clean
failed runs separately, preview local `gc`.

```bash
cherries --project PROJECT gc --dry-run
```

Active runs hold a lock and are skipped. Cherries also keeps and reports
directories with missing, damaged or misplaced manifests. Inspect those
directories separately before deciding what to keep.

## Preview archive cleanup

Archive cleanup only considers archived runs. It cannot see local jobs
that are still running. With [Restic configured](../reference/configuration.md),
use the archived project name for `PROJECT` to list its runs.

```bash
cherries --project PROJECT log --remote
```

Use the ID of an archived result for `RUN_ID` to see what keeping it
would protect.

```bash
cherries --project PROJECT prune --remote --keep RUN_ID --dry-run
```

Executing this plan would drop **all published revisions** of each run
under `remove`. If you also pass `--tag` and no archived run in scope
matches (for example, a tag added only locally and not yet pushed), the
command stops instead of deleting untagged runs. If you only want to
discard old revisions of the same runs, preview garbage collection
separately.

```bash
cherries --project PROJECT gc --remote --dry-run
```

`gc --remote` keeps the newest published revision of each run in scope. Its space
reclamation step covers the entire Restic repository. The preview does
not apply the proposed removals, so the space estimate can change after
snapshots are forgotten. See the [cleanup commands](../reference/cli.md#cleanup)
for the scope of each operation.
