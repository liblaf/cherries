# Record an existing Python script

Keep the settings, inputs and outputs of each execution together. The
example filters a CSV by a cutoff and records how many rows pass. You
can apply the same changes to your own script.

## Install the package

Start at the root of your Git project on Linux, with Python 3.14+ and a
remote named `origin`. If the repository contains only standalone scripts,
run `uv init --bare --python 3.14` to start a Python project.

Install [Cherries](https://pypi.org/project/liblaf-cherries/) and activate
the environment in Bash. The example uses Polars to read the CSV.

```bash
uv add liblaf-cherries polars
source .venv/bin/activate
```

## Separate the script from its files

Put the entry script directly under `<study>/src/` and working files
under `<study>/data/`. Choose a new study path for this example.

```bash
mkdir -p exp/filter/src exp/filter/data
```

Save three readings in `readings.csv`.

```csv title="exp/filter/data/readings.csv"
value
2
4
8
```

Cherries [saves uncommitted changes](../design/cherries/storage.md#how-git-captures-the-source),
including untracked files that Git doesn't ignore. Keep private files
outside the checkout and [ignore generated files](../reference/run-format.md#directory-layout).

## Register the files and settings

Move the calculation into a synchronous `main` function and pass it
to [`cherries.run`][liblaf.cherries.run]. If your function returns a
value, you get that same value back from `cherries.run(main)`.

```python title="exp/filter/src/select-rows.py"
import polars as pl

from liblaf import cherries


class Config(cherries.BaseConfig):
    minimum: int = 4


def main(cfg: Config) -> None:
    readings = pl.read_csv(cherries.input("readings.csv"))
    selected = readings.filter(pl.col("value") >= cfg.minimum)
    selected.write_csv(cherries.output("selected.csv"))
    cherries.log_metric("rows", selected.height)


if __name__ == "__main__":
    cherries.run(main)
```

- Give the [configuration][liblaf.cherries.BaseConfig] fields defaults.
  `BaseConfig` inherits from `pydantic_settings.BaseSettings` (supporting
  kebab-case CLI flags with `--flag`/`--no-flag` booleans as well as standard
  `BaseSettings` environment-variable loading): `cherries.run(main)`
  parses CLI flags into it before recording starts and saves finite
  JSON-compatible values in `params`. Pass an explicit
  `config=` to skip CLI parsing, or use `def main() -> None:` when no config is
  needed.
- Read from `cherries.input` (relative to `<study>/data/` or any external path,
  with optional `name=`) and write inside `main` to `cherries.output` (which
  isolates outputs in `<run>.tmp/outputs/` and syncs them back to `<study>/data/`
  on completion). Keep inputs unchanged during the run and close all outputs
  before returning. Use `cherries.tmp("preview.csv")` for a scratch file you can
  discard.
- Call [`cherries.active_run`][liblaf.cherries.active_run] inside a run (or use
  `with cherries.start() as run:`) to access `run.id` and `run.dir`, and
  [`cherries.get_run`][liblaf.cherries.get_run] to inspect saved local runs in
  Python.
- Use [`log_metric`][liblaf.cherries.log_metric] for a measured number.
  For iterative calculations, pass `step=...` to identify the iteration.

## Check the recorded result

Run the script and look for the ID after `Cherries saved`.

```bash
python exp/filter/src/select-rows.py
```

Replace `RUN_ID` with that ID to find the saved files.

```bash
cherries path RUN_ID
```

In that directory, `outputs/selected.csv` contains the two readings
that met the cutoff, including the one equal to it.

```csv {.no-copy title="outputs/selected.csv"}
value
4
8
```

Open `metrics.parquet` in the run directory with `polars.read_parquet`.
The [metric](../reference/run-format.md#metrics) named `rows` has value
`2.0` at step `0`, matching the two rows in the CSV.

Later, you can find runs by their cutoff even if you don't remember
the run ID.

```bash
cherries list --param 'minimum=4'
```

Use `cherries show RUN_ID` to see the settings under `params`.

## Try a change without recording

Change the default `minimum` to `5` and run the script in
[debug mode](../reference/configuration.md#recording-mode).

```bash
DEBUG=1 python exp/filter/src/select-rows.py
```

Only `8` remains in `exp/filter/data/selected.csv`. The saved copy still
contains `4` and `8`, and `cherries list` shows no new run.

## Troubleshoot Git errors

Cherries uses the [history of your project](../design/cherries/storage.md#how-git-captures-the-source)
to record the code behind a run. A checkout of a repository with a first
commit on its default branch usually has everything Cherries needs.

**No HEAD commit.** Make the first commit in your project and push it
to `origin`.

**Missing `origin/HEAD`.** If you added `origin` by hand, Git may have
no local record of its default branch. Once the remote has at least one
commit, fetch from it to update your checkout.

```bash
git fetch origin
```

If the error persists, run `git remote set-head origin --auto`. This asks
the remote which branch is the default and updates your local pointer.

**No common ancestor.** Check that `origin` points to the right repository.
In a shallow checkout, use `git fetch --unshallow origin` to get the missing
history.
