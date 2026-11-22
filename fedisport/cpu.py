"""CPU-heavy, untrusted work (file parsing, photo re-encoding) in separate processes.

- The async worker's event loop stays responsive (jobs really run concurrently).
- All cores get used: parsing a long FIT file is seconds of pure-Python work.
- Each child process has a memory cap, and each call a timeout, so a hostile file
  can't take the worker down.
"""

import asyncio
import contextlib
import multiprocessing
import os
from concurrent.futures import ProcessPoolExecutor
from functools import lru_cache

from fedisport.config import get_settings

MEMORY_LIMIT_BYTES = 1536 * 1024 * 1024


def _limit_child() -> None:
    try:
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (MEMORY_LIMIT_BYTES, MEMORY_LIMIT_BYTES))
    except (ImportError, ValueError, OSError):  # not Linux, or not permitted
        pass
    with contextlib.suppress(OSError):
        os.nice(5)  # parsing yields to the web app on a shared machine


@lru_cache
def _pool() -> ProcessPoolExecutor | None:
    workers = get_settings().cpu_workers
    if workers == 0:
        return None  # run inline (debugging)
    if workers < 0:
        workers = max(1, (os.cpu_count() or 2) - 1)
    ctx = multiprocessing.get_context("forkserver")
    return ProcessPoolExecutor(max_workers=workers, mp_context=ctx, initializer=_limit_child)


class TooSlow(Exception):
    pass


async def run_cpu(fn, *args, timeout: float = 120.0):
    """Run fn(*args) in the process pool; exceptions raised there propagate here."""
    pool = _pool()
    if pool is None:
        return fn(*args)
    loop = asyncio.get_running_loop()
    try:
        return await asyncio.wait_for(loop.run_in_executor(pool, fn, *args), timeout)
    except TimeoutError as exc:
        raise TooSlow() from exc
