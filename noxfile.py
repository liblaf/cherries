# Copyright (c) 2026 liblaf
import os

import nox

nox.options.default_venv_backend = "uv"
nox.options.reuse_existing_virtualenvs = True
PYTHON_VERSIONS = nox.project.python_versions(nox.project.load_toml())


def _pytest(s: nox.Session, *args: str, resolution: str) -> None:
    s.install(
        "--exact",
        "--strict",
        "--editable",
        ".",
        "--group",
        "test",
        env={"UV_RESOLUTION": resolution},
    )
    # Keep --cov last so it cannot consume a positional test path as its source.
    s.run("pytest", *s.posargs, *args)


@nox.session(tags=["bench"], default=False)
def bench(s: nox.Session) -> None:
    _pytest(s, "--codspeed", resolution="highest")


@nox.session(python=PYTHON_VERSIONS, tags=["test"])
@nox.parametrize(
    "resolution",
    [
        nox.param("highest", id="highest", tags=["highest"]),
        nox.param("lowest-direct", id="lowest-direct", tags=["lowest-direct"]),
    ],
)
def test(s: nox.Session, resolution: str) -> None:
    # Exercise the minimum supported Restic in one CI job. Other environments
    # can run the local-only suite without Go or Restic.
    if (
        os.getenv("GITHUB_ACTIONS") == "true"
        and s.python == PYTHON_VERSIONS[-1]
        and resolution == "highest"
    ):
        s.run_install(
            "go",
            "install",
            "github.com/restic/restic/cmd/restic@v0.17.0",
            env={"GOBIN": s.bin},
            external=True,
        )
        s.run("restic", "version")
    _pytest(s, "--cov", resolution=resolution)
