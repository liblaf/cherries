# Archive a run

Keep a second copy of a completed run, including its registered files,
logs and source patch. You also need the project's Git history to
[rerun the code](reproduce.md). Back up that history separately.

Use Bash at the root of your experiment project with Cherries active and
[Restic](https://restic.net/) 0.17 or newer on your path.

If you already have a [configured archive](../reference/configuration.md),
check its location and credentials, then skip to [Publish a run](#publish-a-run).

## Set up a protected archive

This example uses `~/cherries-archive` for a local recovery test.
Choose separate storage for protection against disk failure.
Use a new archive path outside your checkout. Start in a shell without
other [Restic password variables](../reference/configuration.md#password-sources)
set. Create the Cherries configuration directory.

```bash
config_dir="${XDG_CONFIG_HOME:-$HOME/.config}/liblaf/cherries"
mkdir -p "$config_dir"
```

Generate a password in a private file. The settings inside the parentheses
prevent overwriting an existing file and apply only to this command.

```bash
(
    umask 077
    set -C
    python -c 'import secrets; print(secrets.token_urlsafe(32))' > "$config_dir/restic-password"
)
```

If the file exists, stop. Keep the existing password and choose a different
filename for the new archive. Store a secure copy of the password separately
so you can recover the archive on another machine.

Select both the repository and the password file for this shell.
Use an absolute path for `RESTIC_PASSWORD_FILE` so Restic can find it
from inside each run directory.

```bash
export CHERRIES_REMOTE="$HOME/cherries-archive"
export RESTIC_PASSWORD_FILE="$config_dir/restic-password"
```

Keep both settings together. `CHERRIES_REMOTE` bypasses the password file
in user configuration, and Cherries fails fast if no password source is set.
To reuse this pair across shells, see
[User settings](../reference/configuration.md#user-settings).

## Publish a run

Replace `RUN_ID` with the ID of the [local run](review.md) you want to
archive. Inspect the manifest and verify the saved files.

```bash
cherries show RUN_ID
cherries verify RUN_ID
```

Publish this run, including the copies of its inputs. The first push
creates the archive if needed.

```bash
cherries push RUN_ID
```

The command prints the **snapshot ID** of this revision. Keep the
**run ID** and project name for recovery. Compare the archived `id`,
`project` and `artifacts` with the local record.

```bash
cherries show --remote RUN_ID
```

If you [attach a report](report.md), push the run again to publish
the report under the same run ID.

## Include upstream runs

To rerun a script that calls `input_from` on another machine, you also
need the [runs that supplied its inputs](lineage.md). Inspect the local
history and compare it with the archive.

```bash
cherries log RUN_ID
cherries log --remote RUN_ID
```

If the archive reports a missing upstream run, push that ID from a
checkout that has it. Replace `UPSTREAM_ID` with the missing ID.

```bash
cherries push UPSTREAM_ID
```

Repeat until the archive has the full history. For a first upload, you
can name both runs at once with `cherries push UPSTREAM_ID RUN_ID`.
Each row then pairs a run ID with a snapshot ID. When the upstream run
is already archived, pushing just the new result leaves its reports and
tags untouched.

## Test recovery in an empty repository

To try a restore without touching your original runs, run `git init`
in an empty directory outside your project. This gives you a separate
run store. A linked worktree would share your existing runs.

Keep Cherries active and select the same archive. The settings exported
above still apply. An empty repository has no Git `origin`, so supply the
original project name from the manifest as `PROJECT`.

```bash
cherries --project PROJECT pull RUN_ID
cherries verify RUN_ID
```

## Check the archive

For an integrity check of the entire archive, run Restic directly. It
doesn't read Cherries configuration. For the local example, use the
following commands in a shell with `RESTIC_PASSWORD_FILE` set as above.

```bash
restic -r "$HOME/cherries-archive" check --read-data
```

This [reads all stored data](https://restic.readthedocs.io/en/stable/045_working_with_repos.html#checking-integrity-and-consistency).
After an interrupted push, inspect any unpublished snapshots separately.

```bash
restic -r "$HOME/cherries-archive" snapshots --host cherries --tag cherries-incomplete
```

Cherries excludes these snapshots from restores and [cleanup](cleanup.md#preview-archive-cleanup).
