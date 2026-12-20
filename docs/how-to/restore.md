# Restore an archived run

Recover a run into your experiment project. You'll get a local run
directory with the saved files. Your working study stays as it is.

Start at the root of your experiment project's Git checkout in Bash.
You need Cherries, Restic 0.17 or newer and access to the archive.
To test recovery separately, use an [empty repository](archive.md#test-recovery-in-an-empty-repository).

## Locate the archived result

Check the [archive settings](../reference/configuration.md#repository-selection)
on this machine. If you already have a configured archive, skip the next
block. For the [local archive example](archive.md#set-up-a-protected-archive),
select the repository and its existing password file in the new shell.

```bash
export CHERRIES_REMOTE="$HOME/cherries-archive"
export RESTIC_PASSWORD_FILE="${XDG_CONFIG_HOME:-$HOME/.config}/liblaf/cherries/restic-password"
```

Cherries uses the project's Git `origin` to find its archived runs.

```bash
cherries log --remote
```

Use the first column for `RUN_ID`. A Restic snapshot ID identifies a
particular revision and won't work here. For older runs, increase
`--limit` or [filter the list](../reference/cli.md#query-and-locate).

```bash
cherries show --remote RUN_ID
```

Check the script, start time and filenames in the manifest.

## Restore and verify

Choose one of the following two ways to restore the result.

**To recover the saved files**, pull the run on its own. Its inputs and
outputs are available even if the upstream runs were never archived.

```bash
cherries pull RUN_ID
```

**To recover the upstream runs too**, start by reviewing the archived
[dependencies](lineage.md).

```bash
cherries log --remote RUN_ID
```

If the command reports a missing upstream ID, [archive that run](archive.md#include-upstream-runs)
from a machine that has it. Once the chain is complete, download it.

```bash
cherries pull --lineage RUN_ID
```

`pull` prints each directory as it is restored. If the batch stops, the
printed paths are already installed. Retry only the missing runs.

With `--lineage` and no `--overwrite`, Cherries reuses any matching local
runs in the chain—including `RUN_ID` itself—and restores only the missing
runs, keeping local reports intact. Without `--lineage`, an existing run
is a conflict; compare `cherries show RUN_ID` with `cherries show --remote RUN_ID`,
and pass `--overwrite` only when you want to replace local edits and reports.

Verify the restored files and locate the run directory.

```bash
cherries verify RUN_ID
cherries path RUN_ID
```

Verification is silent on success. If you pulled dependencies, compare
`cherries log RUN_ID` with the remote list. Look under `outputs/`
for the files in `artifacts.outputs`. For the
midpoint example, open `outputs/centroid.csv`.

To [reproduce the result](reproduce.md), restore the run in a repository
that contains the original Git history.
