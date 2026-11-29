"""Shared test helpers."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable


async def eventually(cond: Callable[[], bool], timeout: float = 2.0, poll: float = 0.005) -> None:
    """Wait until cond() is true, or fail after `timeout` s.

    Use instead of a fixed sleep followed by an assert: a loaded CI runner can be
    slow, and a generous timeout costs nothing when the condition is met quickly.
    """
    deadline = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > deadline:
            raise AssertionError(f"condition not met within {timeout}s")
        await asyncio.sleep(poll)
