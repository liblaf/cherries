# Copyright (c) 2026 liblaf
"""Experiment signatures and configuration before recording starts."""

from collections.abc import AsyncIterator, Callable, Iterator
from functools import partial

import pytest

from liblaf import cherries


class Config(cherries.BaseConfig):
    scale: int = 3


def test_explicit_config_must_match_the_callback() -> None:
    def main(cfg: Config) -> int:
        return cfg.scale

    with pytest.raises(TypeError, match="Expected Config"):
        cherries.run(main, config=cherries.BaseConfig())
    with pytest.raises(TypeError, match="does not accept a config"):
        cherries.run(lambda: None, config=Config())


def test_debug_run_resolves_callable_and_partial(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DEBUG", "1")
    monkeypatch.setattr("sys.argv", ["study.py", "--scale", "4"])

    def multiply(cfg: Config, factor: int) -> int:
        return cfg.scale * factor

    class Runner:
        def __call__(self, cfg: Config) -> int:
            return cfg.scale + 1

    def optional(*, flag: bool = False) -> bool:
        return flag

    assert cherries.run(partial(multiply, factor=3)) == 12
    assert cherries.run(Runner()) == 5
    assert cherries.run(optional) is False


def test_debug_run_cannot_nest(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEBUG", "1")
    with cherries.start(), pytest.raises(RuntimeError, match="already active"):
        cherries.start()


def test_config_parameter_must_be_positional_and_annotated() -> None:
    def wrong_type(cfg: int) -> int:
        return cfg

    def keyword_only(*, cfg: Config) -> Config:
        return cfg

    def missing_argument(cfg: Config | None = None, *, required: int) -> int:
        return required if cfg is None else required * cfg.scale

    with pytest.raises(TypeError, match="must be annotated"):
        cherries.run(lambda cfg: cfg)
    with pytest.raises(TypeError, match="must be annotated"):
        cherries.run(wrong_type)
    with pytest.raises(TypeError, match="at most one"):
        cherries.run(lambda a, b: (a, b))
    with pytest.raises(TypeError, match="must be positional"):
        cherries.run(keyword_only)
    with pytest.raises(TypeError, match="must be positional"):
        cherries.run(missing_argument)


async def _async_main() -> None:
    pass


def _generator() -> Iterator[int]:
    yield 1


async def _async_generator() -> AsyncIterator[int]:
    yield 1


class _AsyncTask:
    async def __call__(self) -> None:
        pass


class _GeneratorTask:
    def __call__(self, cfg: Config) -> Iterator[int]:
        yield cfg.scale


class _AsyncGeneratorTask:
    async def __call__(self) -> AsyncIterator[int]:
        yield 1


@pytest.mark.parametrize(
    "task",
    [
        _async_main,
        _generator,
        _async_generator,
        _AsyncTask(),
        _GeneratorTask(),
        _AsyncGeneratorTask(),
        partial(_AsyncTask()),
    ],
)
def test_deferred_callbacks_are_rejected_before_start(
    task: Callable[..., object],
) -> None:
    with pytest.raises(TypeError, match="synchronous experiment"):
        cherries.run(task)
