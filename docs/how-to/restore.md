# Restore an archived run

Recover a run into your experiment project. You'll get a local run
directory with the saved files. Your working study stays as it is.

Start at the root of the destination Git repository in Bash. You need
Cherries, Restic 0.17 or newer, the project name and access to the archive.
To test recovery separately, use an [empty repository](archive.md#test-recovery-in-an-empty-repository).

## Locate the archived result

Check the [archive settings](../reference/configuration.md#repository-selection)
on this machine. If you already have a configured archive, skip the next
block. For the [local archive example](archive.md#set-up-a-protected-archive),
select the repository and its existing password file in the new shell.

```bash
export CHERRIES_REMOTE="$HOME/cherries-archive"
export RESTIC_PASSWORD_FILE="${XDG_CONFIG_HOME:-$HOME/.config}/cherries/restic-password"
```

Replace `PROJECT` with the project name recorded in the archive. By
default this is the name of the original Git repository, such as
`midpoint` in the [example manifest](../reference/run-format.md#example-manifest).

```bash
cherries --project PROJECT --remote list
```

Use the first column for `RUN_ID`. A Restic snapshot ID identifies a
particular revision and won't work here. For older runs, increase
`--limit` or [filter the list](../design/cherries/cli.md#query-and-locate).

```bash
cherries --project PROJECT --remote show RUN_ID
```

Check the script, start time and filenames in the manifest. Then list
the runs you would download if you included dependencies.

```bash
cherries --project PROJECT --remote lineage RUN_ID
```

## Restore and verify

Include `--lineage` to recover the matching upstream runs as well.
Omit it for just the selected record.

```bash
cherries --project PROJECT pull RUN_ID --lineage
```

`pull` prints the directories it restored. If the requested ID already
exists, stop and compare `cherries show` with `cherries --remote show`
for the same project and ID. Use a separate repository to inspect both copies.
`--overwrite` replaces local edits, including reports you have yet to push.

```bash
cherries --project PROJECT verify RUN_ID
cherries --project PROJECT lineage RUN_ID
```

Verification is silent on success. If you pulled dependencies into an
empty repository, compare the local lineage IDs with the remote list.

You can find the restored directory again with the run ID.

```bash
cherries --project PROJECT path RUN_ID
```

Look under `outputs/` for the files in `artifacts.outputs`. For the
midpoint example, open `outputs/centroid.csv`.

To [reproduce the result](reproduce.md), restore the run in a repository
that contains the original Git history.
