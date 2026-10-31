"""Run a function over items in a thread pool WITH the caller's context.

A plain ThreadPoolExecutor starts threads with an empty context, so the job id in the logs and the job's
private-mode flag would silently disappear inside the pool. Each task here runs in a copy of the caller's context."""
import contextvars
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from typing import TypeVar

T = TypeVar("T")
R = TypeVar("R")


def pmap(fn: Callable[[T], R], items: Iterable[T], workers: int) -> list[R]:
    ctx = contextvars.copy_context()
    with ThreadPoolExecutor(max(1, workers)) as ex:
        # copy() per task: one Context cannot be entered by two threads at once
        return list(ex.map(lambda item: ctx.copy().run(fn, item), items))
