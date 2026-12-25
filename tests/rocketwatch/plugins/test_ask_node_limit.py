import asyncio
from typing import Any
from unittest.mock import MagicMock

import pytest

from rocketwatch.plugins.ask import node_limit
from rocketwatch.plugins.ask.node_limit import (
    MAX_NODE_CALLS,
    MAX_SWEEP_CALLS,
    NodeSlots,
)
from rocketwatch.plugins.ask.tools import AskTools
from rocketwatch.utils import shared_w3
from rocketwatch.utils.agent import ToolError

ADDRESS = "0x" + "11" * 20
TX = "0x" + "ab" * 32
RECEIPT = ("eth_getTransactionReceipt", [TX])
LATEST_BALANCE = ("eth_getBalance", [ADDRESS, "latest"])
BURST = MAX_NODE_CALLS * 3


class Node:
    """Counts the requests that reach the execution node."""

    def __init__(self) -> None:
        self.active = 0
        self.peak = 0
        self.total = 0
        self.delay = 0.001

    async def request(self, *_: Any) -> dict[str, Any]:
        self.active += 1
        self.total += 1
        self.peak = max(self.peak, self.active)
        try:
            await asyncio.sleep(self.delay)
        finally:
            self.active -= 1
        return {"result": "0x1"}


@pytest.fixture
def node(monkeypatch: pytest.MonkeyPatch) -> Node:
    node = Node()
    w3_stub = MagicMock()
    w3_stub.provider.make_request = node.request
    monkeypatch.setattr(shared_w3.w3, "_instance", w3_stub)
    return node


async def _rpc(tools: AskTools, method: str, params: list[Any]) -> Any:
    """Calls eth_rpc the way the agent does."""
    tool = next(t for t in tools.definitions() if t.name == "eth_rpc")
    return await tool.run(tool.input_model(method=method, params=params))


async def _burst(tools: AskTools, call: tuple[str, list[Any]]) -> None:
    await asyncio.gather(*(_rpc(tools, *call) for _ in range(BURST)))


@pytest.mark.parametrize(
    "call",
    [
        RECEIPT,
        ("eth_getBlockReceipts", ["0x10"]),
        ("debug_traceTransaction", [TX]),
        ("trace_block", ["0x10"]),
        ("eth_getBalance", [ADDRESS, "0x10"]),
        ("eth_call", [{"to": ADDRESS}, "earliest"]),
        ("eth_call", [{"to": ADDRESS}, {"blockNumber": "0x10"}]),
        ("eth_getStorageAt", [ADDRESS, "0x0", "0x10"]),
    ],
)
async def test_history_calls_get_few_slots(
    node: Node, call: tuple[str, list[Any]]
) -> None:
    await _burst(AskTools(MagicMock()), call)
    assert node.peak == MAX_SWEEP_CALLS


@pytest.mark.parametrize(
    "call",
    [
        LATEST_BALANCE,
        ("eth_call", [{"to": ADDRESS}]),
        ("eth_getStorageAt", [ADDRESS, "0x0", "finalized"]),
        ("eth_getBlockByNumber", ["0x10", False]),
    ],
)
async def test_other_calls_get_the_regular_slots(
    node: Node, call: tuple[str, list[Any]]
) -> None:
    await _burst(AskTools(MagicMock()), call)
    assert node.peak == MAX_NODE_CALLS


@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("contract_call", {"contract": "c", "function": "f"}),
        ("contract_call_many", {"calls": [{"contract": "c", "function": "f"}]}),
    ],
)
async def test_contract_calls_at_old_blocks_are_sweep_calls(
    monkeypatch: pytest.MonkeyPatch, name: str, args: dict[str, Any]
) -> None:
    node = Node()
    tools = AskTools(MagicMock())
    monkeypatch.setattr(tools, name, node.request)
    tool = next(t for t in tools.definitions() if t.name == name)

    async def burst(block: int | str) -> int:
        node.peak = 0
        call = tool.input_model(**args, block=block)
        await asyncio.gather(*(tool.run(call) for _ in range(BURST)))
        return node.peak

    assert await burst("latest") == MAX_NODE_CALLS
    assert await burst(20_000_000) == MAX_SWEEP_CALLS


async def test_answers_share_the_slots(node: Node) -> None:
    slots = NodeSlots()
    answers = [AskTools(MagicMock(), node_slots=slots) for _ in range(3)]
    await asyncio.gather(*(_burst(tools, RECEIPT) for tools in answers))
    assert node.peak == MAX_SWEEP_CALLS


async def test_a_sweep_does_not_hold_up_other_calls(node: Node) -> None:
    tools = AskTools(MagicMock())
    node.delay = 60
    sweep = asyncio.create_task(_burst(tools, RECEIPT))
    await asyncio.sleep(0)
    node.delay = 0
    async with asyncio.timeout(1):
        await _rpc(tools, *LATEST_BALANCE)
    sweep.cancel()


class TestBudget:
    @pytest.fixture(autouse=True)
    def budget(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(node_limit, "SWEEP_BUDGET", 5)

    async def test_stops_sweep_calls_only(self, node: Node) -> None:
        tools = AskTools(MagicMock())
        for _ in range(5):
            await _rpc(tools, *RECEIPT)
        with pytest.raises(ToolError, match="used up"):
            await _rpc(tools, *RECEIPT)
        assert node.total == 5
        await _rpc(tools, *LATEST_BALANCE)

    async def test_is_per_answer(self, node: Node) -> None:
        slots = NodeSlots()
        for _ in range(2):
            tools = AskTools(MagicMock(), node_slots=slots)
            for _ in range(5):
                await _rpc(tools, *RECEIPT)
        assert node.total == 10

    async def test_calls_that_never_ran_are_not_counted(self, node: Node) -> None:
        tools = AskTools(MagicMock())
        node.delay = 60
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.01):
                await asyncio.gather(*(_rpc(tools, *RECEIPT) for _ in range(5)))
        assert node.total == MAX_SWEEP_CALLS

        # the timed out calls gave their slots back too
        node.delay = 0
        async with asyncio.timeout(1):
            for _ in range(5 - MAX_SWEEP_CALLS):
                await _rpc(tools, *RECEIPT)
        with pytest.raises(ToolError):
            await _rpc(tools, *RECEIPT)
