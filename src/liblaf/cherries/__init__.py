# Copyright (c) 2026 liblaf
"""Record Python experiments and read their saved results.

Start with [`run(main)`][liblaf.cherries.run]. Inside `main`, read the paths
returned by [`input`][liblaf.cherries.input] or [`input_from`][liblaf.cherries.input_from]
and write to [`output`][liblaf.cherries.output]. The return value of `main`
passes through unchanged.

| Task | API |
| --- | --- |
| [Record a script](../../../how-to/record.md) | [`run`][liblaf.cherries.run], [`BaseConfig`][liblaf.cherries.BaseConfig], [`input`][liblaf.cherries.input], [`input_from`][liblaf.cherries.input_from], [`output`][liblaf.cherries.output], [`tmp`][liblaf.cherries.tmp] |
| Record measurements | [`log_metric`][liblaf.cherries.log_metric], [`log_metrics`][liblaf.cherries.log_metrics], [`get_step`][liblaf.cherries.get_step], [`set_step`][liblaf.cherries.set_step] |
| Manage a run | [`start`][liblaf.cherries.start], [`active_run`][liblaf.cherries.active_run], [`ActiveRun`][liblaf.cherries.ActiveRun], [`end`][liblaf.cherries.end] |
| [Inspect a record](../../../how-to/review.md) | [`get_run`][liblaf.cherries.get_run], [`Run`][liblaf.cherries.Run], [`RunStatus`][liblaf.cherries.RunStatus] |

All worktrees of a Git repository share [the run store](../../../explanation/storage.md)
under `<main-worktree>/cherries/`. Each study keeps its working files in `data/`.
"""

from ._runtime import (
    ActiveRun,
    BaseConfig,
    active_run,
    end,
    get_step,
    input,  # noqa: A004
    input_from,
    log_metric,
    log_metrics,
    output,
    run,
    set_step,
    start,
    tmp,
)
from ._storage import Run, RunStatus, get_run
from ._version import __commit_id__, __version__, __version_tuple__

__all__ = [
    "ActiveRun",
    "BaseConfig",
    "Run",
    "RunStatus",
    "__commit_id__",
    "__version__",
    "__version_tuple__",
    "active_run",
    "end",
    "get_run",
    "get_step",
    "input",
    "input_from",
    "log_metric",
    "log_metrics",
    "output",
    "run",
    "set_step",
    "start",
    "tmp",
]
