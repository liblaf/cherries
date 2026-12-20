# Configuration

Recording and local queries work without an archive. Cherries reads
Restic settings only for `push`, `pull` and commands that select
`--remote`. Configuring a default archive leaves `list`, `show`, `lineage`,
`prune`, `remove` and `gc` local by default.

## Repository selection

The first source that specifies a repository wins. Cherries takes the
entire setting from that source. It never merges password settings
from a lower priority file.

| Priority | Repository source | Base for a relative local path |
| --- | --- | --- |
| 1 | `--remote REPOSITORY` | Working directory of the CLI |
| 2 | `CHERRIES_REMOTE` | Working directory of the CLI |
| 3 | `cherries.toml` in the selected checkout | That checkout's root |
| 4 | `cherries.toml` in the main checkout, for a linked worktree | Main checkout's root |
| 5 | User `config.toml` | Directory containing `config.toml` |

`--repo DIR` selects the Git checkout. Otherwise lookup starts from the
current directory. Outside Git, remote queries require an explicit
`--project NAME`. `gc` can run with just a repository.

A blank `CHERRIES_REMOTE` is invalid when selected. Local paths support
`~` expansion. Cherries passes the resolved repository to Restic with `-r`.

| Command | Repository and password file |
| --- | --- |
| `cherries list` | Local store. No archive settings are read. |
| `cherries --remote list` | First configured repository. The user password file applies if the user setting wins and no password environment variable takes precedence. |
| `cherries --remote /mnt/archive list` | Explicit repository. Both configuration files are skipped. |
| `cherries push RUN` | Same lookup as a bare `--remote`. |

## User settings

The user file is `$XDG_CONFIG_HOME/cherries/config.toml`. If
`XDG_CONFIG_HOME` is unset or empty, the path is
`~/.config/cherries/config.toml`.

```toml title="~/.config/cherries/config.toml"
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

A `cherries.toml` at the Git checkout root accepts just one key under
`[restic]`.

```toml title="cherries.toml"
[restic]
remote = "../shared-archive"
```

This places the archive beside the checkout. A project file cannot set
a password file on the reader's machine. A protected project archive
requires a [Restic password variable](#password-sources).

Both configuration files accept only `[restic]`. A top-level `remote`,
a missing `remote` inside `[restic]`, unknown keys and blank values are
errors. An empty file supplies no setting. Invalid configuration stops
lookup when Cherries reaches that file.

## Password sources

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
a run](../design/cherries/storage.md#how-restic-identifies-a-run).

Because Restic snapshot IDs are content-addressed and immutable, Cherries
caches fetched `run.yaml` files under `$XDG_CACHE_HOME/cherries/restic/`
(default `~/.cache/cherries/restic/`) and fetches cache misses concurrently
with `restic dump --no-lock`. Deleting the cache directory is always safe.

## Recording mode

[`run`][liblaf.cherries.run] returns the value from `main` in both modes.
By default, Cherries also records the experiment. The `Cherries saved`
message gives the ID to use with [`cherries path`](../design/cherries/cli.md#show-path-and-verify).

Only the exact value `DEBUG=1` at startup disables recording. In debug
mode Cherries skips Git checks, log capture, metric files and the run
directory. Path helpers and step tracking remain active, so the script
can still overwrite [working files](../design/cherries/storage.md#when-files-are-saved).
