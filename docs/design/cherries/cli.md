# Cherries CLI

In the syntax below, replace uppercase names with your own values.
Brackets mark optional arguments. An ellipsis means you can repeat an argument.

```text title="Command syntax"
cherries [--repo DIR] [--project NAME] [--remote [REPOSITORY]] COMMAND ...
cherries --version
cherries COMMAND --help
```

Global options precede the command. Errors go to standard error and
produce a nonzero exit status.

## Scope and configuration

| Global option | Effect |
| --- | --- |
| `--repo DIR` | Select the Git checkout. Defaults to the current directory. |
| `--project NAME` | Restrict the operation to one project. |
| `--remote` | Use the [configured Restic archive](../../reference/configuration.md#repository-selection). |
| `--remote REPOSITORY` | Override the repository. This also bypasses the user configuration's password file. |

| Commands | Store | Default scope without `--project` |
| --- | --- | --- |
| `list`, `show`, `lineage`, `prune`, `remove`, `gc` | Local by default | All projects in the shared store |
| `list`, `show`, `lineage`, `prune`, `remove` with `--remote` | Archive | Project inferred from Git `origin` |
| `gc` with `--remote` | Archive | All Cherries projects in the archive |
| `path`, `verify`, `edit`, `add` | Local only | All projects in the shared store |
| `push`, `pull` | Between local store and archive | Project inferred from Git `origin` |

The inferred project is the last path component of the Git origin URL
with a trailing `.git` removed. Restic project names cannot contain
whitespace or commas.

A local `RUN` is a run ID or the path to a run directory in the selected
store. Remote commands and `pull` accept run IDs. A Restic snapshot ID
identifies a particular archived revision and cannot be used as `RUN`.

## Query and locate

### `list`

```text title="Command syntax"
cherries list [--tag TAG]... [--param KEY=JSON]... [--search TEXT]
              [--limit N] [--unfinished] [--json]
```

Returns up to 20 completed runs by default in descending run ID order.
For local runs (or `--remote list` with manifest filters or `--json`), each
text row contains the ID, name and description separated by tabs. All filters
must match.

For `--remote list` with no `--tag`, `--param`, `--search` or `--json`, Cherries
uses a single `restic snapshots --json` query without dumping `run.yaml` and
prints tab-separated columns: run ID, creation timestamp decoded from UUIDv7
(when applicable), project, short snapshot ID, archive time, file count and
total bytes.

| Option | Effect |
| --- | --- |
| `--tag TAG` | Require every supplied tag. |
| `--param KEY=JSON` | Match a top-level `params` value. Repeat for multiple keys. Strings require JSON quotes, as in `--param 'mode="fast"'`. |
| `--search TEXT` | Case-sensitive substring of name or description. [Finding an output by filename](../../how-to/review.md) uses the saved files. |
| `--limit N` | Maximum matches. Zero returns no records. Negative values are invalid. |
| `--unfinished` | Only active and failed local runs. The text ID includes `.tmp`. The JSON `id` omits the suffix. |
| `--json` | Array of complete [manifests](../../reference/run-format.md#runyaml). |

### `show`, `path` and `verify`

```text title="Command syntax"
cherries show RUN [--json]
cherries path RUN
cherries verify RUN
```

| Command | Result |
| --- | --- |
| `show` | One manifest as YAML, or a JSON object with `--json` |
| `path` | Absolute path to the local run directory |
| `verify` | [Local integrity checks](../../reference/run-format.md#what-verify-checks), silent on success |

For an unfinished run, `RUN` includes the `.tmp` suffix. Archive
integrity checks use [Restic directly](../../how-to/archive.md#check-the-archive).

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

See [Add a report](../../how-to/report.md) for examples.

## Artifact lineage and pruning

```text title="Command syntax"
cherries lineage [RUN ...] [--tag TAG]... [--json]
cherries prune [RUN ...] [--tag TAG]... [--dry-run] [--json]
```

At least one run or tag is required. Selection combines explicit runs
with every run matching **all** requested tags. For example, `lineage A
--tag reviewed --tag final` includes A even if A lacks those tags, plus
each run with both tags and the dependencies of the combined set.

`lineage` follows [matching inputs](storage.md#how-lineage-works)
transitively. Output includes the selected runs and all upstream matches
in the 3-column manifest format (`id`, `name`, `description`) without a limit.

`prune` keeps that set and **removes every other completed run in scope**.
It rejects an empty selection. Output is a mapping of `keep` and `remove`
lists in YAML or, with `--json`, JSON. [`--dry-run`](../../how-to/cleanup.md)
prints the plan without deletion.

- Local `prune` leaves `.tmp` directories untouched; use `cherries gc` to
  clean inactive local `.tmp` records.
- Remote pruning forgets all published revisions of dropped runs and
  prunes unreferenced Restic data.

## Restic archive and restore

### `push`

```text title="Command syntax"
cherries push [RUN ...] [--tag TAG]... [--lineage] [--all]
```

`push` locks and verifies each completed local run and backs up its
directory as a [Restic snapshot](../../reference/configuration.md#restic-snapshots).
A first push initializes a missing repository. An unchanged run reuses
its snapshot. [Re-pushing after an edit](../../how-to/archive.md#publish-a-run)
publishes a new revision.

- IDs and tags combine as for `lineage`. Upstream dependencies are included
  only with `--lineage`.
- `--all` selects every completed run in the project. It cannot be combined
  with IDs, tags or `--lineage`.
- A single explicit run without tags or `--lineage` prints its snapshot ID.
  A batch prints a tab-separated run ID and snapshot ID per run.

### `pull`

```text title="Command syntax"
cherries pull [RUN ...] [--tag TAG]... [--lineage] [--overwrite]
```

`pull` selects IDs and tags as for `push`. It [restores](../../how-to/restore.md)
the latest published revision of each run under its original start date
and prints the restored paths. Cherries verifies each staged record before
installing it atomically. The filesystem must support Linux `renameat2`
with no-replace or exchange semantics.

An existing requested run is a conflict unless `--overwrite` is set.
Replacement requires a matching run ID and project and discards local
edits. With `--lineage` and no `--overwrite`, Cherries can reuse an
existing upstream run after verifying it and matching its project and
artifact manifest. A mismatch stops the pull.

Both `push` and `pull` operate one run at a time. A failure later in a
batch leaves successful transfers in place.

## Cleanup

```text title="Command syntax"
cherries remove RUN
cherries gc [--dry-run]
cherries --remote [REPOSITORY] gc [--dry-run]
```

| Command | What it removes | What remains |
| --- | --- | --- |
| `remove RUN` | One local record and empty date directories | Archive copies |
| `--remote remove RUN` | All published snapshots of that run | Local copies and any unreferenced data until pruning |
| `prune RUN` | Other completed runs outside the selected dependency set, in the chosen store and scope | The run, its upstream dependencies, and any local `.tmp` runs |
| `gc` | Inactive (unlocked) local `.tmp` records and empty date directories | All completed runs and active locked `.tmp` runs |
| `--remote gc` | Older published revisions of each archived run in scope and unreferenced Restic data | Latest published revision of each run |

`remove` has no preview or dependency check. Local `gc --dry-run` prints the
inactive `.tmp` directories that would be removed. Remote `--remote gc --dry-run`
previews Restic operations; `--project` narrows snapshot selection, while Restic
reclaims unreferenced space across the entire repository. Cherries
ignores unpublished `cherries-incomplete` snapshots.
See [Preview archive cleanup](../../how-to/cleanup.md#preview-archive-cleanup).
