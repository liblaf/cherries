# Copyright (c) 2026 liblaf
"""Record Python experiments as ordinary local files and portable remote archives.

[`run`][liblaf.cherries.run] returns the value produced by `main`.
Recorded experiments save their files under
`<main-repo>/cherries/runs/YYYY/mm/dd/<UUIDv7>/` shared across linked Git
worktrees. The date comes from the original local `time.start` in `run.yaml`.
Finishing after midnight or transferring across time zones keeps the same
partition. See the [storage design](../../../design/cherries/storage.md).
"""

from ._runtime import (
    ActiveRun,
    BaseConfig,
    active_run,
    end,
    get_step,
    input,  # noqa: A004
    log_metric,
    log_metrics,
    output,
    run,
    set_step,
    start,
    tmp,
)
from ._storage import Run, get_run
from ._version import __commit_id__, __version__, __version_tuple__

__all__ = [
    "ActiveRun",
    "BaseConfig",
    "Run",
    "__commit_id__",
    "__version__",
    "__version_tuple__",
    "active_run",
    "end",
    "get_run",
    "get_step",
    "input",
    "log_metric",
    "log_metrics",
    "output",
    "run",
    "set_step",
    "start",
    "tmp",
]
