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
config_dir="${XDG_CONFIG_HOME:-$HOME/.config}/cherries"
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

```bash
export CHERRIES_REMOTE="$HOME/cherries-archive"
export RESTIC_PASSWORD_FILE="${XDG_CONFIG_HOME:-$HOME/.config}/cherries/restic-password"
```

Keep both settings together. `CHERRIES_REMOTE` bypasses the password file
in user configuration. **Without a password source, a first push can
initialize an archive with an empty password.** To reuse this pair across
shells, see [User settings](../reference/configuration.md#user-settings).

## Publish a run

Replace `RUN_ID` with the ID of the [local run](review.md) you want to
archive. Look for `project` in its manifest.

```bash
cherries show RUN_ID
```

Use that name for `PROJECT` to verify the saved files and see which
earlier runs supplied the inputs.

```bash
cherries --project PROJECT verify RUN_ID
cherries --project PROJECT lineage RUN_ID
```

If verification succeeds, you can archive the result together with
those [upstream runs](lineage.md). Omit `--lineage` to archive just the
selected run. The first push creates the archive if needed.

```bash
cherries --project PROJECT push RUN_ID --lineage
```

With `--lineage` each output row pairs a **run ID** with a **snapshot ID**.
Keep the project and **run ID** for recovery.

Check the archived `id`, `project` and `artifacts` against the local record.

```bash
cherries --project PROJECT --remote show RUN_ID
```

Pushing an unchanged run reuses its snapshot. If you
[attach a report](report.md) and push again, the new snapshot has
the same run ID.

## Test recovery in an empty repository

To try a restore without touching your original runs, run `git init`
in an empty directory outside your project. This gives you a separate
run store. A linked worktree would share your existing runs.

Keep Cherries active and [restore the run](restore.md) using the project
and run ID you saved. The archive settings exported above still apply.
If you used a project configuration file, select the same archive in the
new repository.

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
