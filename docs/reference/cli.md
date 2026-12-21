# Cherries CLI

Use `log` to find a run, `show` to inspect it, and `push` or `pull` to
transfer it between your project and its archive.

```text title="Command syntax"
cherries [-C DIR] [--project NAME] COMMAND ...
cherries --version
cherries COMMAND --help
```

Replace uppercase names with your own values. Brackets mark optional
arguments. An ellipsis means you can repeat an argument. Command errors
go to standard error and produce a nonzero exit status.

## Scope and configuration

Put global options before the command. `-C DIR` runs the command from
that directory, including Git discovery and relative path resolution.
`--project NAME` restricts the operation to one project.

Put `--remote` **after** the command to use the
[configured Restic archive](configuration.md#repository-selection).
For a one-time override, set `CHERRIES_REMOTE` in the environment.

```bash
cherries -C ~/work/study log --remote
CHERRIES_REMOTE=/mnt/archive cherries log --remote
```

| Commands | Store | Default scope without `--project` |
| --- | --- | --- |
| `log`, `show`, `rm`, `prune`, `gc` | Local by default | All projects in the shared store |
| `log`, `show`, `rm`, `prune` with `--remote` | Archive | Project inferred from Git `origin` |
| `gc --remote` | Archive | All Cherries projects in the archive |
| `path`, `verify`, `edit`, `add` | Local only | All projects in the shared store |
| `push`, `pull` | Between local store and archive | Project inferred from Git `origin` |

Cherries takes the project name from the last path component of the Git
`origin` URL and strips a trailing `.git`. Use `--project` to select existing
records when [testing recovery in an empty repository](../how-to/archive.md#test-recovery-in-an-empty-repository).
Restic project names cannot contain whitespace or commas.

A local `RUN` is a run ID or the path to a run directory in the selected
store. Use the same ID throughout the run's lifetime. The `.tmp` suffix
belongs only to the [directory name](../explanation/storage.md#what-a-tmp-directory-means).
Remote commands and `pull` accept run IDs. A Restic snapshot ID identifies
a particular archived revision and cannot be used as `RUN`.

## Query and locate

### `log`

```text title="Command syntax"
cherries log [--remote] [--status STATUS] [--limit N] [--json]
             [--tag TAG]... [--param KEY=JSON]... [--search TEXT] [RUN ...]
```

- `cherries log` returns up to 20 finished runs, newest ID first.
- `cherries log RUN` returns that finished run and its upstream runs,
  newest ID first, with no default limit. Multiple starting runs share
  one history. Each run appears once.

History follows [explicit producers and content matches](../explanation/storage.md#how-lineage-works).
If an explicit producer is missing, Cherries prints its ID to standard
error and shows the available history. A missing starting run or a
conflict between an input and the recorded producer's output is an error.

Filters apply to the rows **after** tracing. For example, `log --tag reviewed RUN`
shows only reviewed runs in that history. All filters must match.

| Option | Effect |
| --- | --- |
| `--tag TAG` | Require every supplied tag. |
| `--param KEY=JSON` | Match a top-level parameter by value. Strings require JSON quotes, as in `--param 'mode="fast"'`. |
| `--search TEXT` | Match a case-sensitive substring of the name, description or entry script path. For an [output filename](../how-to/review.md), search the saved files. |
| `--limit N` | Return at most N matching runs. Zero returns no records. Negative values are invalid. |
| `--status STATUS` | Select `RUNNING`, `FINISHED` (default), `FAILED` or `ALL`, case-insensitively. Archives and upstream histories accept only `FINISHED` and `ALL`. |
| `--json` | Return an array of [manifests](run-format.md#runyaml) with a `status` field. |

Local rows contain the ID, [status](../explanation/storage.md#what-a-tmp-directory-means),
name and description, separated by tabs. Remote history and searches
by tag, parameter or text use the same columns.

A plain `log --remote` reads snapshot summaries in one Restic query.
Its columns are the run ID, creation time from UUIDv7 (if available),
project, short snapshot ID, archive time, file count and total bytes.

### `show`, `path` and `verify`

```text title="Command syntax"
cherries show [--remote] [--json] RUN
cherries path RUN
cherries verify RUN
```

| Command | Result |
| --- | --- |
| `show` | The original manifest as YAML, or a JSON object with `--json` |
| `path` | Absolute path to the local run directory |
| `verify` | [Local integrity checks](run-format.md#what-verify-checks), silent on success |

If a run finishes while you're inspecting it, repeat `path` with the
same ID to find the published directory. Archive integrity checks use
[Restic directly](../how-to/archive.md#check-the-archive).

## Annotate and add reports

```text title="Command syntax"
cherries edit RUN [--name TEXT] [--description TEXT | --clear-description]
                  [--add-tag TAG]... [--remove-tag TAG]...
                  [--extra KEY=JSON]... [--unset-extra KEY]...
cherries add RUN SOURCE --as TARGET
```

Both commands require a completed local run.

- `edit` prints the run directory. It applies tag removals before additions,
  and extra assignments before removals. `--extra 'reviewed=true'` stores a
  Boolean in `extras`. Recorded `params` stay fixed.
- `add` copies a file or directory and prints the destination. `TARGET` must
  be a relative path below `assets/` or `reports/`, or a file named `README.md`
  or `README.html` at the run root. Existing files at matching paths are
  replaced. Recorded inputs, outputs, logs and source are outside this scope.

See [Add a report](../how-to/report.md) for examples.

## Restic archive and restore

### `push`

```text title="Command syntax"
cherries push [--tag TAG]... [RUN ...]
cherries push --all
```

`push` archives **only the selected runs**. Name one or more runs, select
by tag, or combine both. For example, `push --tag reviewed --tag final RUN`
selects RUN plus every finished run with both tags. When `--tag` is given, at
least one finished run in scope must match all supplied tags. `--all` selects
all finished runs in the project and must be used alone.

Each run includes its saved inputs. To archive the producers too,
[select them explicitly](../how-to/archive.md#include-upstream-runs).
Pushing a downstream result on its own leaves existing upstream reports
and tags untouched.

Cherries locks and verifies each selected run before backing up its
directory as a [Restic snapshot](configuration.md#restic-snapshots).
The first push initializes a missing repository.
[Re-pushing after an edit](../how-to/archive.md#publish-a-run) publishes
a new revision. A single explicit run without tags prints its snapshot ID.
A batch prints a tab-separated run ID and snapshot ID per run.

### `pull`

```text title="Command syntax"
cherries pull [--lineage] [--overwrite] [--tag TAG]... [RUN ...]
```

`pull` selects IDs and tags as for `push`. It [restores](../how-to/restore.md)
the latest published revision of each run under its original start date.
A single run can be restored even if the archive lacks its producers.
Without `--lineage` or `--overwrite`, an existing local copy is a conflict.

`--lineage` also restores upstream runs. A missing or inconsistent
explicit producer stops the command before the first restore.
Without `--overwrite`, Cherries reuses any existing local run in the
chain—including a requested run—after verifying it and matching its
project and artifact manifest, and restores only the missing runs. A
mismatch stops the pull before modifying local records.

`--overwrite` replaces existing copies, including any local edits.
Replacement requires a matching run ID and project. Cherries verifies
each staged record before installing it atomically. The filesystem must
support Linux `renameat2` with no-replace or exchange semantics.

Both `push` and `pull` operate one run at a time. Each snapshot ID or
restored path is printed as soon as that run completes. A later failure
leaves successful transfers in place.

## Cleanup

```text title="Command syntax"
cherries rm [--remote] RUN
cherries prune [--remote] [--keep RUN ...] [--tag TAG]... [--dry-run] [--json]
cherries gc [--remote] [--dry-run]
```

| Command | What it removes |
| --- | --- |
| `rm RUN` | One local record and empty date directories |
| `rm --remote RUN` | All published snapshots of that run |
| `prune --keep RUN` | Other finished runs in scope, except protected dependencies |
| `gc` | Identifiable failed runs and empty date directories |
| `gc --remote` | Older published revisions of each archived run in scope and unreferenced Restic data |

`rm` has no preview or dependency check. To protect results and their
dependencies, [preview cleanup](../how-to/cleanup.md) with `prune --dry-run`.

### `prune`

Use `--keep` to name the runs to retain, `--tag` to retain runs matching
every given tag, or both. When `--tag` is given, at least one finished
run in scope must match all supplied tags.
Cherries also keeps their upstream runs. **Every other finished run
in scope is eligible for deletion.** A missing or inconsistent explicit
producer in a protected chain stops pruning before any deletion.

The output lists `keep` and `remove` as YAML or, with `--json`, as JSON.
`--dry-run` shows the same plan without applying it.

- Local pruning also protects upstream runs for inputs already registered
  by `RUNNING` jobs in scope, across all worktrees. `FAILED` runs provide
  no protection. Both states stay out of the two lists.
- Remote pruning uses only archived records. It forgets all published
  revisions of dropped runs and prunes unreferenced Restic data.

### `gc`

Local `gc --dry-run` prints the IDs of failed runs that would be removed.
Cherries checks the manifest, run ID and date partition while holding the
lock. It reports invalid records on standard error and leaves them in place.

`gc --remote --dry-run` previews Restic operations. Use `--project` to
narrow snapshot selection. Restic reclaims unreferenced space across the
entire repository. Cherries ignores unpublished `cherries-incomplete`
snapshots. See [Preview archive cleanup](../how-to/cleanup.md#preview-archive-cleanup).
