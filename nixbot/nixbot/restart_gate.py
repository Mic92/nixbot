"""Sections that a restart for a reload (SIGHUP) must not cut short."""

from __future__ import annotations

import asyncio
import contextlib
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


class RestartPending(Exception):  # noqa: N818 (a state, not a fault)
    """nixbot waits for its running effects and then restarts."""


class RestartGate:
    def __init__(self) -> None:
        self._holders = 0
        self._free = asyncio.Event()
        self._free.set()
        self._shut = False

    @contextlib.asynccontextmanager
    async def hold(self) -> AsyncIterator[None]:
        if self._shut:
            # The shutdown cancels this task before the section starts,
            # so the work stays resumable.
            await asyncio.Event().wait()
        self._holders += 1
        self._free.clear()
        try:
            yield
        finally:
            self._holders -= 1
            if not self._holders:
                self._free.set()

    async def shut(self) -> None:
        """Wait for the open sections, then let no new one start."""
        while self._holders:
            await self._free.wait()
        self._shut = True
