import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from rocketwatch.utils.agent import ToolError

MAX_NODE_CALLS = 8
MAX_SWEEP_CALLS = 2
SWEEP_BUDGET = 1000


class NodeSlots:
    """Bounds the tool calls that use the nodes at once, across all answers.
    Sweep calls read old data, which adds up over long ranges, so they get
    fewer slots of their own."""

    def __init__(self) -> None:
        self.regular = asyncio.Semaphore(MAX_NODE_CALLS)
        self.sweep = asyncio.Semaphore(MAX_SWEEP_CALLS)


class NodeLimit:
    """One answer's use of the shared slots, with a budget for sweep calls."""

    def __init__(self, slots: NodeSlots) -> None:
        self.slots = slots
        self.sweep_calls = 0

    @asynccontextmanager
    async def slot(self, *, sweep: bool) -> AsyncGenerator[None]:
        if not sweep:
            async with self.slots.regular:
                yield
            return
        if self.sweep_calls >= SWEEP_BUDGET:
            raise ToolError(
                f"All {SWEEP_BUDGET} calls for receipts, traces and old blocks are "
                "used up for this answer. Don't retry; answer with the data you "
                "have, and say what it doesn't cover."
            )
        self.sweep_calls += 1
        try:
            await self.slots.sweep.acquire()
        except asyncio.CancelledError:
            # timed out in the queue, so the node never saw it
            self.sweep_calls -= 1
            raise
        try:
            yield
        finally:
            self.slots.sweep.release()
