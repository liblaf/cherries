# Preview cleanup before deleting runs

Start with the **final results you want to keep**. Cherries follows
dependencies back to their inputs. Keeping an input alone leaves later
results eligible for removal.

All cleanup commands on this page use `--dry-run`. Keep that flag while
comparing selections.

## Preview what cleanup would keep

At the root of your experiment project, choose a result to keep from
`cherries list`. Use its ID for `RUN_ID` and look up its `project`.

```bash
cherries show RUN_ID
```

Replace `PROJECT` with that name to limit the preview to its runs.

```bash
cherries --project PROJECT prune RUN_ID --dry-run
```

Read both lists. `keep` should contain the result and its
[upstream runs](lineage.md). Every other completed run in this project
appears under `remove`. Check for results that depend on files from other
projects, since this preview only follows matches within the named project.

If a needed run appears under `remove`, add its ID to the command and
preview again. To include all runs tagged `reviewed` as well as your
chosen result, use the following command.

```bash
cherries --project PROJECT prune RUN_ID --tag reviewed --dry-run
```

Omitting `--project` locally puts **every project in the shared store**
in scope. Local `prune` leaves `.tmp` records untouched. To clean inactive
`.tmp` runs without deleting completed runs, run local `gc`:

```bash
cherries --project PROJECT gc --dry-run
```

An active run holds a lock and is skipped.

## Preview archive cleanup

The archive may contain a different set of runs. With [Restic configured](../reference/configuration.md),
use the archived project name for `PROJECT` to list its runs.

```bash
cherries --project PROJECT --remote list
```

Use the ID of an archived result for `RUN_ID` to see what keeping it
would protect.

```bash
cherries --project PROJECT --remote prune RUN_ID --dry-run
```

Executing this plan would drop **all published revisions** of each run
under `remove`. If you only want to discard old revisions of the same
runs, preview garbage collection separately.

```bash
cherries --project PROJECT --remote gc --dry-run
```

`--remote gc` keeps the newest published revision of each run in scope. Its space
reclamation step covers the entire Restic repository. The preview does
not apply the proposed removals, so the space estimate can change after
snapshots are forgotten. See the [cleanup commands](../design/cherries/cli.md#cleanup)
for the scope of each operation.
