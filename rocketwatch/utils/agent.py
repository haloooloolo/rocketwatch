from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ValidationError

from rocketwatch.utils.llm import AnthropicProvider, DocumentInput, ImageInput

if TYPE_CHECKING:
    from anthropic.types.beta import (
        BetaContentBlock,
        BetaContentBlockParam,
        BetaMessageParam,
        BetaOutputConfigParam,
        BetaTextBlockParam,
        BetaToolChoiceParam,
        BetaToolParam,
        BetaToolResultBlockParam,
        BetaToolUnionParam,
        BetaToolUseBlock,
    )

log = logging.getLogger("rocketwatch.agent")

_called_from_code: ContextVar[bool] = ContextVar("called_from_code", default=False)


def called_from_code() -> bool:
    """Whether the running tool was called by a script in code execution, whose
    result goes back to the script rather than into the model's context."""
    return _called_from_code.get()


Effort = Literal["low", "medium", "high", "xhigh", "max"]


@dataclass(frozen=True)
class Turn:
    role: Literal["user", "assistant"]
    text: str
    images: list[ImageInput] = field(default_factory=list)
    documents: list[DocumentInput] = field(default_factory=list)


@dataclass(frozen=True)
class ToolOutput:
    """A tool result with images or PDFs next to its text."""

    text: str
    images: list[ImageInput] = field(default_factory=list)
    documents: list[DocumentInput] = field(default_factory=list)


class ToolError(Exception):
    """A tool failure whose message is reported back to the model."""


@dataclass(frozen=True)
class AgentTool:
    name: str
    description: str
    input_model: type[BaseModel]
    run: Callable[[Any], Awaitable[str | ToolOutput]]


@dataclass
class Usage:
    tool_calls: int = 0
    # input_tokens includes cache reads and writes
    input_tokens: int = 0
    cached_tokens: int = 0
    cache_write_tokens: int = 0
    output_tokens: int = 0
    web_searches: int = 0
    # USD, at list prices
    cost: float = 0.0


@dataclass(frozen=True)
class ToolCall:
    name: str
    input: Any
    from_code: bool = False


@dataclass(frozen=True)
class AgentResult[R: BaseModel]:
    output: R
    usage: Usage
    # files scripts saved to $OUTPUT_DIR, by name
    files: dict[str, bytes] = field(default_factory=dict)
    calls: list[ToolCall] = field(default_factory=list)


@dataclass(frozen=True)
class ModelPrice:
    """USD per million tokens."""

    input: float
    output: float
    cache_read: float
    cache_write: float  # 5-minute cache, 1.25x input
    # requests whose prompt is longer than long_prompt tokens cost long_rates
    long_prompt: int | None = None
    long_rates: ModelPrice | None = None


# Anthropic's list prices as of October 2026; update when they change
PRICES = {
    "claude-opus-5-5": ModelPrice(4.00, 20.00, 0.20, 5.00),
    "claude-sonnet-5-5": ModelPrice(2.00, 10.00, 0.20, 2.50),
    "claude-haiku-5-5": ModelPrice(
        0.10, 0.50, 0.01, 0.125, 100_000, ModelPrice(0.50, 2.50, 0.05, 0.625)
    ),
    "claude-fable-5-1": ModelPrice(10.00, 50.00, 0.25, 12.50),
}
# for models missing above, so limits on cost still hold
UNKNOWN_PRICE = max(PRICES.values(), key=lambda price: price.output)
WEB_SEARCH_PRICE = 0.01
_unpriced: set[str] = set()


def request_cost(
    model: str,
    uncached: int,
    cached: int,
    written: int,
    output: int,
    web_searches: int = 0,
) -> float:
    """Approximate USD cost of one request. A model without known prices is
    priced like the most expensive one."""
    if (price := PRICES.get(model)) is None:
        if model not in _unpriced:
            _unpriced.add(model)
            log.warning(
                "No prices for %s, so it's priced like the dearest model", model
            )
        price = UNKNOWN_PRICE
    long = (
        price.long_prompt is not None
        and uncached + cached + written > price.long_prompt
    )
    if long and price.long_rates is not None:
        price = price.long_rates
    tokens = (
        uncached * price.input
        + cached * price.cache_read
        + written * price.cache_write
        + output * price.output
    )
    return tokens / 1_000_000 + web_searches * WEB_SEARCH_PRICE


class AgentError(Exception):
    pass


def _build_message(turn: Turn) -> BetaMessageParam:
    content = AnthropicProvider._build_user_content(
        turn.text, turn.images, turn.documents
    )
    # each role has its own message type, so the role can't be a variable
    if turn.role == "user":
        return {"role": "user", "content": content}
    return {"role": "assistant", "content": content}


CODE_EXECUTION = "code_execution_20260120"
FILES_BETA = "files-api-2025-04-14"
MAX_EXPORT_BYTES = 8 * 1024 * 1024
# requests allowed past the budget for a script to stop and the model to answer
WIND_DOWN_REQUESTS = 10
STOP_SCRIPT = (
    "Out of time for tool calls, so this one didn't run. Stop the script and "
    "answer with the data you have."
)
CONTINUE: BetaTextBlockParam = {"type": "text", "text": "Continue."}
OUT_OF_TOOLS = (
    "No more tool calls are available. Answer now with the data you have, and "
    "say what you couldn't check."
)


def _without_titles(schema: Any) -> Any:
    """A JSON schema without the titles pydantic derives from field names, which
    only cost tokens."""
    if isinstance(schema, list):
        return [_without_titles(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    stripped: dict[str, Any] = {}
    for key, value in schema.items():
        if key in ("properties", "$defs"):
            # these map names to schemas, and a field can be called title
            stripped[key] = {n: _without_titles(v) for n, v in value.items()}
        elif key in ("default", "const", "enum", "examples"):
            stripped[key] = value
        elif key != "title":
            stripped[key] = _without_titles(value)
    return stripped


def _tool_param(tool: AgentTool, from_code: bool) -> BetaToolParam:
    # plain pydantic schema: the strict transform would forbid free-form
    # objects like Mongo filters
    param: BetaToolParam = {
        "name": tool.name,
        "description": tool.description,
        "input_schema": _without_titles(tool.input_model.model_json_schema()),
    }
    if from_code:
        param["allowed_callers"] = ["direct", CODE_EXECUTION]
    return param


def _from_code(block: BetaContentBlock) -> bool:
    return (
        block.type == "tool_use"
        and block.caller is not None
        and block.caller.type != "direct"
    )


def _awaits_server_tool(content: list[BetaContentBlock]) -> bool:
    """Whether a server tool call has no result yet. Called alongside client
    tools, it runs once their results are sent, and only if nothing else is."""
    called = {b.id for b in content if b.type in ("server_tool_use", "mcp_tool_use")}
    answered = {getattr(b, "tool_use_id", None) for b in content}
    return bool(called - answered)


def _exported_files(content: list[BetaContentBlock]) -> list[str]:
    """Ids of the files a sandbox run saved to $OUTPUT_DIR."""
    from anthropic.types.beta import (
        BetaBashCodeExecutionResultBlock,
        BetaBashCodeExecutionToolResultBlock,
        BetaCodeExecutionResultBlock,
        BetaCodeExecutionToolResultBlock,
        BetaEncryptedCodeExecutionResultBlock,
    )

    ids: list[str] = []
    for block in content:
        if not isinstance(
            block,
            (BetaCodeExecutionToolResultBlock, BetaBashCodeExecutionToolResultBlock),
        ):
            continue
        result = block.content
        if isinstance(
            result,
            (
                BetaCodeExecutionResultBlock,
                BetaEncryptedCodeExecutionResultBlock,
                BetaBashCodeExecutionResultBlock,
            ),
        ):
            ids += [output.file_id for output in result.content]
    return ids


async def _download_files(
    provider: AnthropicProvider, file_ids: list[str]
) -> dict[str, bytes]:
    """The newest file under each name, skipping oversized ones. A failed
    download only loses its files."""
    files = provider.client.beta.files
    try:
        metadata = await asyncio.gather(
            *(files.retrieve_metadata(i, betas=[FILES_BETA]) for i in file_ids)
        )
        # a script rerun exports a file again under the same name
        latest = {m.filename: m for m in metadata}
        wanted = [m for m in latest.values() if m.size_bytes <= MAX_EXPORT_BYTES]
        responses = await asyncio.gather(
            *(files.download(m.id, betas=[FILES_BETA]) for m in wanted)
        )
        return {
            m.filename: await response.read()
            for m, response in zip(wanted, responses, strict=True)
        }
    except Exception:
        log.warning("Couldn't download exported files", exc_info=True)
        return {}


def _with_uploads(message: BetaMessageParam, file_ids: list[str]) -> BetaMessageParam:
    content = message["content"]
    blocks: list[Any] = [{"type": "container_upload", "file_id": i} for i in file_ids]
    if isinstance(content, str):
        blocks.append({"type": "text", "text": content})
    else:
        blocks += content
    # the conversation opens with a user turn
    return {"role": "user", "content": blocks}


async def _delete_files(provider: AnthropicProvider, file_ids: list[str]) -> None:
    # uploads and exports are kept until deleted
    results = await asyncio.gather(
        *(provider.client.beta.files.delete(i, betas=[FILES_BETA]) for i in file_ids),
        return_exceptions=True,
    )
    if failed := sum(isinstance(r, BaseException) for r in results):
        log.warning("Couldn't delete %d files", failed)


def _tool_result(
    block: BetaToolUseBlock, content: str | list[Any], is_error: bool = False
) -> BetaToolResultBlockParam:
    return {
        "type": "tool_result",
        "tool_use_id": block.id,
        "content": content,
        "is_error": is_error,
    }


def _unreadable_media(err: Exception) -> list[str]:
    """Where in the request the images or PDFs the API couldn't process are,
    as paths like messages.8.content.0.content.1."""
    body = getattr(err, "body", None)
    error = body.get("error") if isinstance(body, dict) else None
    details = error.get("details") if isinstance(error, dict) else None
    if not isinstance(details, dict):
        return []
    if details.get("error_code") != "media_processing_failed":
        return []
    return [p for p in details.get("paths") or [] if isinstance(p, str)]


def _refused_resume(err: Exception, messages: list[BetaMessageParam]) -> bool:
    """Whether the API took a paused turn sent back for resuming as a prefill,
    which it does when the turn has no server tool call left to finish."""
    body = getattr(err, "body", None)
    error = body.get("error") if isinstance(body, dict) else None
    message = error.get("message") if isinstance(error, dict) else None
    return (
        messages[-1]["role"] == "assistant"
        and isinstance(message, str)
        and "prefill" in message
    )


def _drop_media(messages: list[BetaMessageParam], paths: list[str]) -> bool:
    """Replaces the media blocks at paths with a note saying so. False if none
    of the paths led to one."""
    dropped = False
    for path in paths:
        keys = path.split(".")
        if keys[0] != "messages" or len(keys) < 3:
            continue
        node: Any = messages
        try:
            for key in keys[1:-1]:
                node = node[int(key)] if key.isdigit() else node[key]
            index = int(keys[-1])
            block = node[index]
        except (LookupError, TypeError, ValueError):
            continue
        kind = block.get("type") if isinstance(block, dict) else None
        if kind in ("image", "document"):
            what = "Image" if kind == "image" else "PDF"
            node[index] = {
                "type": "text",
                "text": f"[{what} left out, the API couldn't process it]",
            }
            dropped = True
    return dropped


def _output_result(
    block: BetaToolUseBlock, output: str | ToolOutput, from_code: bool
) -> BetaToolResultBlockParam:
    if isinstance(output, str):
        return _tool_result(block, output)
    media = len(output.images) + len(output.documents)
    if from_code or not media:
        # results going back to a script can only be text
        note = f"\n({media} images or PDFs left out for the script)" if media else ""
        return _tool_result(block, output.text + note)
    blocks = AnthropicProvider.media_blocks(output.images, output.documents)
    return _tool_result(block, [{"type": "text", "text": output.text}, *blocks])


async def _run_tool(
    tools: dict[str, AgentTool], block: BetaToolUseBlock, timeout: float
) -> BetaToolResultBlockParam:
    def result(content: str, is_error: bool = False) -> BetaToolResultBlockParam:
        return _tool_result(block, content, is_error)

    if (tool := tools.get(block.name)) is None:
        return result(f"Unknown tool {block.name!r}", is_error=True)
    # each call runs in its own task, so this doesn't leak between calls
    _called_from_code.set(from_code := _from_code(block))
    try:
        args = tool.input_model.model_validate(block.input)
    except ValidationError as err:
        return result(f"Invalid input: {err}", is_error=True)
    loop = asyncio.get_running_loop()
    start = loop.time()
    try:
        async with asyncio.timeout(timeout):
            output = await tool.run(args)
    except TimeoutError:
        return result(
            f"Stopped after {timeout:.0f}s. Ask for less, e.g. a smaller block "
            "range or fewer items.",
            is_error=True,
        )
    except ToolError as err:
        return result(str(err), is_error=True)
    except Exception as err:
        log.warning("Tool %s failed", block.name, exc_info=True)
        return result(f"{type(err).__name__}: {err}", is_error=True)
    finally:
        log.log(
            logging.DEBUG if from_code else logging.INFO,
            "Tool %s took %.1fs",
            block.name,
            loop.time() - start,
        )
    return _output_result(block, output, from_code)


async def run_agent[T: BaseModel](
    provider: AnthropicProvider,
    system: str,
    turns: list[Turn],
    tools: list[AgentTool],
    schema: type[T],
    *,
    server_tools: Sequence[BetaToolUnionParam] = (),
    code_execution: bool = False,
    max_iterations: int = 25,
    max_requests: int = 200,
    time_limit: float | None = None,
    max_cost: float | None = None,
    tool_timeout: float = 30,
    effort: Effort = "high",
    max_tokens: int = 16000,
    usage: Usage | None = None,
    container_files: Sequence[tuple[str, bytes]] = (),
) -> AgentResult[T]:
    """Let the model call tools until it produces an answer matching schema.

    server_tools are tools Anthropic runs itself, such as web search. With
    code_execution, the model can also run Python in Anthropic's sandbox and
    call the tools from there.

    max_iterations counts the model's own turns. Each tool call round trip from
    a running script is a request too, so max_requests, time_limit (seconds)
    and max_cost (USD) bound those: past any of them, scripts get an error
    instead of tool results and the model has to answer. Wrapping up takes a
    few more requests, so the cost can end up slightly above max_cost. A tool
    call running past tool_timeout (seconds) is stopped and reported to the
    model as an error.

    Totals are added to usage as the run goes, so a caller that passes one in
    can still see what a failed or cancelled run used.

    container_files, as (name, content), are placed in the sandbox's $INPUT_DIR.
    Files that scripts save to $OUTPUT_DIR come back in the result's files.
    """
    from anthropic import BadRequestError, omit, transform_schema

    tools_by_name = {tool.name: tool for tool in tools}
    tool_params: list[BetaToolUnionParam] = [
        _tool_param(tool, code_execution) for tool in tools
    ]
    tool_params += server_tools
    if code_execution:
        tool_params.append({"type": CODE_EXECUTION, "name": "code_execution"})
    output_config: BetaOutputConfigParam = {
        "effort": effort,
        "format": {"type": "json_schema", "schema": transform_schema(schema)},
    }
    # out of iterations: make the model answer with what it has
    answer_now: BetaToolChoiceParam = {"type": "none"}
    messages = [_build_message(turn) for turn in turns]
    if usage is None:
        usage = Usage()
    model_turns = 0
    made: list[ToolCall] = []
    container: str | None = None
    script_waiting = False
    # the model's turn is still running (a paused turn, a script waiting on tool
    # results or a deferred server tool), so it can't be made to answer yet
    turn_open = False
    told = False
    loop = asyncio.get_running_loop()
    deadline = None if time_limit is None else loop.time() + time_limit

    uploads: list[str] = []
    exports: list[str] = []
    try:
        for name, data in container_files:
            uploaded = await provider.client.beta.files.upload(
                file=(name, data), betas=[FILES_BETA]
            )
            uploads.append(uploaded.id)
        if uploads:
            messages[0] = _with_uploads(messages[0], uploads)
        for request in range(max_requests + WIND_DOWN_REQUESTS):
            exhausted = (
                request >= max_requests
                or (deadline is not None and loop.time() >= deadline)
                or (max_cost is not None and usage.cost >= max_cost)
            )
            forced = (model_turns >= max_iterations or exhausted) and not turn_open
            # tell the model why it can't call tools, so a cut-short answer says so
            last = messages[-1]
            if (
                forced
                and not told
                and last["role"] == "user"
                and isinstance(last["content"], list)
            ):
                last["content"].append({"type": "text", "text": OUT_OF_TOOLS})
                told = True
            while True:
                try:
                    response = await provider.client.beta.messages.create(
                        model=provider.model,
                        max_tokens=max_tokens,
                        betas=["server-side-fallback-2026-07-01", FILES_BETA],
                        fallbacks="default",
                        cache_control={"type": "ephemeral"},
                        system=[
                            {
                                "type": "text",
                                "text": system,
                                "cache_control": {"type": "ephemeral"},
                            }
                        ],
                        messages=messages,
                        tools=tool_params,
                        tool_choice=answer_now if forced else omit,
                        output_config=output_config,
                        container=container or omit,
                    )
                    break
                except BadRequestError as err:
                    if _refused_resume(err, messages):
                        messages.append({"role": "user", "content": [CONTINUE]})
                        continue
                    # one unreadable image shouldn't sink the whole answer
                    paths = _unreadable_media(err)
                    if not _drop_media(messages, paths):
                        raise
                    log.warning("Dropped unreadable media at %s", ", ".join(paths))
            log.info(
                "Agent step %d: stop=%s in=%d cached=%d out=%d",
                request,
                response.stop_reason,
                response.usage.input_tokens,
                response.usage.cache_read_input_tokens or 0,
                response.usage.output_tokens,
            )
            messages.append({"role": "assistant", "content": response.content})
            cached = response.usage.cache_read_input_tokens or 0
            written = response.usage.cache_creation_input_tokens or 0
            usage.cached_tokens += cached
            usage.cache_write_tokens += written
            usage.input_tokens += response.usage.input_tokens + cached + written
            usage.output_tokens += response.usage.output_tokens
            server = response.usage.server_tool_use
            searches = server.web_search_requests if server is not None else 0
            usage.web_searches += searches
            # priced by the model that answered, which a fallback can change
            usage.cost += request_cost(
                response.model,
                response.usage.input_tokens,
                cached,
                written,
                response.usage.output_tokens,
                searches,
            )
            exports += _exported_files(response.content)
            calls_made = [
                ToolCall(b.name, b.input, _from_code(b))
                for b in response.content
                if b.type == "tool_use" or b.type == "server_tool_use"
            ]
            made += calls_made
            usage.tool_calls += len(calls_made)
            if response.container is not None:
                container = response.container.id
            # responses that only carry a running script's tool calls aren't model turns
            if not all(_from_code(b) for b in response.content):
                model_turns += 1

            match response.stop_reason:
                case "tool_use":
                    if forced:
                        raise AgentError(
                            "Model kept calling tools after being told to answer"
                        )
                    calls = [b for b in response.content if b.type == "tool_use"]
                    script_waiting = any(_from_code(b) for b in calls)
                    turn_open = script_waiting or _awaits_server_tool(response.content)
                    results: list[BetaContentBlockParam]
                    if script_waiting and exhausted:
                        results = [_tool_result(b, STOP_SCRIPT, True) for b in calls]
                    else:
                        results = list(
                            await asyncio.gather(
                                *(
                                    _run_tool(tools_by_name, b, tool_timeout)
                                    for b in calls
                                )
                            )
                        )
                    messages.append({"role": "user", "content": results})
                case "pause_turn":
                    turn_open = True
                case "end_turn" | "stop_sequence":
                    text = "".join(b.text for b in response.content if b.type == "text")
                    output = schema.model_validate_json(text)
                    files = await _download_files(provider, exports)
                    return AgentResult(output, usage, files, made)
                case _:
                    raise AgentError(f"Model stopped early ({response.stop_reason})")

        raise AgentError(f"No answer after {request + 1} requests")
    finally:
        await _delete_files(provider, uploads + exports)
