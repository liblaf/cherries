# Configuration

Recording and local queries work without an archive. Cherries reads
Restic settings only for `push`, `pull` and commands that select
`--remote`. Configuring a default archive leaves `log`, `show`, `rm`,
`prune` and `gc` local by default.

## Repository selection

The first source that specifies a repository wins. Cherries takes the
entire setting from that source. It never merges password settings
from a lower priority file.

| Priority | Repository source | Base for a relative local path |
| --- | --- | --- |
| 1 | `CHERRIES_REMOTE` | Working directory of the CLI |
| 2 | `<worktree>/.config/cherries.toml` | Selected worktree's `.config/` |
| 3 | `<main-worktree>/.config/cherries.toml` for a linked worktree | Main worktree's `.config/` |
| 4 | User `config.toml` | Directory containing `config.toml` |

`cherries -C DIR` uses DIR as the working directory for the whole command.
Outside Git, remote queries require an explicit `--project NAME`.
`gc --remote` can run with just a repository.

A blank `CHERRIES_REMOTE` is invalid when selected. Local paths support
`~` expansion. Cherries passes the resolved repository to Restic with `-r`.

| Command | Repository and password file |
| --- | --- |
| `cherries log` | Local store. No archive settings are read. |
| `cherries log --remote` | First configured repository. The user password file applies if the user setting wins and no password environment variable takes precedence. |
| `CHERRIES_REMOTE=/mnt/archive cherries log --remote` | Explicit repository. Both configuration files are skipped. |
| `cherries push RUN` | Same lookup as `cherries log --remote`. |

## User settings

The user file is `$XDG_CONFIG_HOME/liblaf/cherries/config.toml`. If
`XDG_CONFIG_HOME` is unset or empty, the path is
`~/.config/liblaf/cherries/config.toml`.

```toml title="~/.config/liblaf/cherries/config.toml"
[restic]
remote = "~/cherries-archive"
password-file = "restic-password"
```

| Key in `[restic]` | Type | Meaning |
| --- | --- | --- |
| `remote` | Required nonempty string | Restic repository, such as a local directory, `sftp:nas:/archive/cherries` or `rclone:storage:backups/cherries` |
| `password-file` | Optional nonempty string | Path to a separate file containing the password for this repository |

A relative password path resolves against the directory containing
`config.toml`. In this example, the file `restic-password` sits next to
`config.toml`. The [archive guide](../how-to/archive.md#set-up-a-protected-archive)
uses the same paths with environment variables.

## Project settings

Create `.config/cherries.toml` at the root of the Git worktree. The
project file accepts only `remote` under `[restic]`.

```toml title=".config/cherries.toml"
[restic]
remote = "../../shared-archive"
```

Relative paths start in `.config/`, so this example places the archive
beside the worktree. A project file cannot set a password file on the
reader's machine. A protected project archive requires a
[Restic password variable](#password-sources).

Both configuration files accept only `[restic]`. A top-level `remote`,
a missing `remote` inside `[restic]`, unknown keys and blank values are
errors. An empty file supplies no setting. Invalid configuration stops
lookup when Cherries reaches that file.

## Password sources

Use an **absolute path** for `RESTIC_PASSWORD_FILE`. Restic runs some
commands in the CLI's working directory and backs up each run from its
own directory. A relative environment value can point to different files
between commands. In [user settings](#user-settings), a relative
`password-file` always resolves from the directory containing `config.toml`.

| Priority | Condition | Result |
| --- | --- | --- |
| 1 | Any of `RESTIC_PASSWORD_FILE`, `RESTIC_PASSWORD_COMMAND` or `RESTIC_PASSWORD` is nonempty | Restic handles the credentials. Set one variable at a time. |
| 2 | The user file supplied the repository and specifies `password-file` | Cherries passes the resolved path with `--password-file`. An unreadable file fails the command. |
| 3 | No password source | Cherries passes no password flag and closes stdin; Restic fails fast instead of creating an unprotected archive. |

An explicit repository override skips the user password file even when
the repository string matches the user setting exactly.

## Restic snapshots

Each snapshot contains one run directory's contents at the snapshot root,
including `/run.yaml`. Cherries runs `restic backup .` from that directory.

| Restic field | Value |
| --- | --- |
| Host | `cherries` |
| Published tags | `cherries`, `project:<project>`, `run:<id>` |
| Pending tags | `cherries-incomplete`, `project:<project>`, `run:<id>` |
| Latest revision | Greatest snapshot timestamp per project and run ID, breaking ties by greatest snapshot ID |

Experiment tags such as `reviewed` live in `run.yaml`. Cherries publishes
a snapshot only after a successful backup. See [how Restic identifies
a run](../explanation/storage.md#how-restic-identifies-a-run).

Because Restic snapshot IDs are content-addressed and immutable, Cherries
caches fetched `run.yaml` files under `$XDG_CACHE_HOME/liblaf/cherries/restic/`
(default `~/.cache/liblaf/cherries/restic/`) and fetches cache misses concurrently
with `restic dump --no-lock`. Deleting the cache directory is always safe.

## Recording mode

[`run`][liblaf.cherries.run] returns the value from `main` in both modes.
By default, Cherries also records the experiment. The `Cherries saved`
message gives the ID to use with [`cherries path`](cli.md#show-path-and-verify).

Only the exact value `DEBUG=1` at startup disables recording. In debug
mode Cherries skips source capture, log capture, metric files and the run
directory. Path helpers and step tracking remain active, so the script
can still overwrite [working files](../explanation/storage.md#when-files-are-saved).
Using `input_from` still requires the upstream run in the local Git
checkout's store and checks its selected outputs.
