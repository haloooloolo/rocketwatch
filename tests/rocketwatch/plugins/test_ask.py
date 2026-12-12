import asyncio
import re
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from discord import ui
from pymongo.errors import PyMongoError

from rocketwatch.plugins.ask import ask as ask_module
from rocketwatch.plugins.ask.ask import (
    FULL_ANSWER_FILE,
    MAX_MESSAGE_TEXT,
    Answer,
    Ask,
    ChoiceButton,
    ConfirmView,
    ImagesBlock,
    TextBlock,
    render_answer,
    setup,
    usage_footer,
)
from rocketwatch.plugins.ask.budget import Spending
from rocketwatch.plugins.ask.tools import PUBLIC_COLLECTIONS, FileInput
from rocketwatch.utils.agent import AgentResult, AgentTool, ToolCall, Turn, Usage
from rocketwatch.utils.config import LLMConfig, cfg
from rocketwatch.utils.embeds import CustomColors
from rocketwatch.utils.llm import AnthropicProvider
from tests.lib.discord_harness import make_bot, make_interaction, run_command
from tests.lib.images import jpeg, png

PNG = png()
JPEG = jpeg()

BOT_ID = 999
OWNER_ID = 1  # make_cfg's owner
STRANGER_ID = 7
ASKER_ID = 5
SERVER_ID = 1  # make_cfg's Rocket Pool server


def _answer(*blocks: TextBlock | ImagesBlock, **overrides: Any) -> Answer:
    values: dict[str, Any] = {
        "blocks": list(blocks) or [TextBlock(text="There are **4,000** nodes.")],
        "attachments": [],
    }
    values.update(overrides)
    return Answer.model_validate(values)


def _components(view: discord.ui.LayoutView) -> list[dict[str, Any]]:
    """Every component in the view, flattened depth-first."""
    flat: list[dict[str, Any]] = []
    stack: list[Any] = list(reversed(view.to_components()))
    while stack:
        node = stack.pop()
        flat.append(node)
        children = [*node.get("components", []), *filter(None, [node.get("accessory")])]
        stack.extend(reversed(children))
    return flat


def _texts(view: discord.ui.LayoutView) -> list[str]:
    text_display = discord.ComponentType.text_display.value
    return [c["content"] for c in _components(view) if c["type"] == text_display]


@pytest.fixture
def cog() -> Ask:
    bot = make_bot()
    bot.user.id = BOT_ID
    cog = Ask(bot, AnthropicProvider(api_key="k", model="m"))
    cog.budget.collection = MagicMock()
    cog.budget.collection.find_one = AsyncMock(return_value=None)
    cog.budget.collection.update_one = AsyncMock()
    cog.traces.collection = MagicMock()
    cog.traces.collection.find_one = AsyncMock(return_value=None)
    cog.traces.collection.insert_one = AsyncMock()
    return cog


def _message(
    content: str = "",
    *,
    message_id: int = 100,
    author_id: int = OWNER_ID,
    author_name: str = "owner",
    is_bot: bool = False,
    in_guild: bool = True,
    parent: MagicMock | None = None,
    attachments: list[MagicMock] | None = None,
    embeds: list[discord.Embed] | None = None,
    clean_content: str | None = None,
    mentions: list[MagicMock] | None = None,
) -> MagicMock:
    message = MagicMock(spec=discord.Message)
    message.id = message_id
    message.content = content
    message.clean_content = content if clean_content is None else clean_content
    message.poll = None
    message.reactions = []
    message.stickers = []
    message.message_snapshots = []
    message.author.id = author_id
    message.author.display_name = author_name
    message.author.bot = is_bot
    message.raw_mentions = [BOT_ID] if f"<@{BOT_ID}>" in content else []
    message.mentions = (
        mentions
        if mentions is not None
        else [_user(BOT_ID, "Rocket Watch")]
        if message.raw_mentions
        else []
    )
    message.guild = MagicMock(id=SERVER_ID) if in_guild else None
    message.created_at = datetime(2026, 1, 1, tzinfo=UTC)
    message.attachments = attachments or []
    message.embeds = embeds or []
    message.components = []
    message.channel.id = 5
    message.reply = AsyncMock(
        return_value=MagicMock(id=message_id + 1000, delete=AsyncMock())
    )
    message.add_reaction = AsyncMock()
    if parent is None:
        message.reference = None
    else:
        message.reference.message_id = parent.id
        message.reference.channel_id = 5
        message.reference.resolved = None
        message.channel.fetch_message = AsyncMock(return_value=parent)
    return message


def _user(user_id: int, name: str) -> MagicMock:
    user = MagicMock(id=user_id)
    user.display_name = name
    return user


def _attachment(content_type: str, data: bytes, filename: str = "f") -> MagicMock:
    att = MagicMock()
    att.content_type = content_type
    att.size = len(data)
    att.filename = filename
    att.description = None
    att.url = f"https://cdn.discordapp.com/attachments/1/2/{filename}"
    att.proxy_url = f"https://media.discordapp.net/attachments/1/2/{filename}"
    att.is_spoiler = MagicMock(return_value=False)
    att.is_voice_message = MagicMock(return_value=False)
    att.read = AsyncMock(return_value=data)
    return att


def _answer_message(
    message_id: int,
    text: str = "4,000 nodes",
    *,
    parent: MagicMock | None = None,
    attachments: list[MagicMock] | None = None,
) -> MagicMock:
    """One of the bot's answers, as Discord hands it back."""
    message = _message(
        message_id=message_id,
        author_id=BOT_ID,
        parent=parent,
        attachments=attachments,
    )
    message.components = [
        discord.components._component_factory(
            {
                "type": 17,
                "components": [
                    {"type": 10, "content": text},
                    {"type": 10, "content": "-# 3 tool calls · 20k tokens · ≈$0.12"},
                ],
            }
        )
    ]
    return message


def _reply_to(
    parent: MagicMock, content: str, message_id: int = 200, *, ping: bool = True
) -> MagicMock:
    """A reply as it arrives from the gateway, with the parent resolved."""
    message = _message(content, message_id=message_id, parent=parent)
    message.reference.resolved = parent
    if ping:
        message.mentions = [*message.mentions, parent.author]
    return message


def _interaction(user_id: int) -> MagicMock:
    interaction = MagicMock()
    interaction.user.id = user_id
    interaction.response.defer = AsyncMock()
    interaction.response.send_message = AsyncMock()
    interaction.message.delete = AsyncMock()
    return interaction


async def _turns(cog: Ask, message: MagicMock) -> list[Turn]:
    turns, _ = await cog._build_turns(message)
    return turns


class TestBuildTurns:
    async def test_question_strips_mention_and_has_time(self, cog: Ask) -> None:
        turns = await _turns(cog, _message(f"<@{BOT_ID}> how many nodes?"))
        [turn] = turns
        assert turn.role == "user"
        assert turn.text.startswith("Current time: ")
        assert turn.text.endswith("how many nodes?")
        assert f"<@{BOT_ID}>" not in turn.text

    async def test_quoted_message_with_image_and_text_file(self, cog: Ask) -> None:
        quoted = _message(
            "rETH depegged!",
            message_id=10,
            author_id=STRANGER_ID,
            author_name="alice",
            attachments=[
                _attachment("image/png", PNG),
                _attachment("text/csv; charset=utf-8", b"a,b\n1,2", "data.csv"),
                _attachment("application/zip", b"PK"),
            ],
        )
        question = _message(f"<@{BOT_ID}> is this true?", parent=quoted)

        context, asked = await _turns(cog, question)

        assert context.role == "user"
        assert "alice" in context.text
        assert "rETH depegged!" in context.text
        assert "[Attachment data.csv]\na,b\n1,2" in context.text
        assert [img.media_type for img in context.images] == ["image/png"]
        assert asked.text.endswith("is this true?")

    async def test_follow_up_includes_previous_answer(self, cog: Ask) -> None:
        first = _message(f"<@{BOT_ID}> how many nodes?", message_id=10)
        answer = _answer_message(11, parent=first)
        follow_up = _message("and last year?", message_id=12, parent=answer)

        turns = await _turns(cog, follow_up)

        assert [t.role for t in turns] == ["user", "assistant", "user", "user"]
        # without the usage line, which the model would otherwise copy
        assert turns[1].text == "4,000 nodes"
        assert f"sent at <t:{int(answer.created_at.timestamp())}>" in turns[2].text
        assert turns[3].text.endswith("and last year?")

    async def test_every_message_says_who_wrote_it(self, cog: Ask) -> None:
        first = _message(
            f"<@{BOT_ID}> how many nodes?",
            message_id=10,
            author_id=STRANGER_ID,
            author_name="alice",
        )
        answer = _answer_message(11, parent=first)
        second = _message(
            f"<@{BOT_ID}> and mine?", message_id=12, author_name="bob", parent=answer
        )
        answer2 = _answer_message(13, "3", parent=second)
        last = _message(
            f"<@{BOT_ID}> and mine?",
            message_id=14,
            author_id=STRANGER_ID,
            author_name="alice",
            parent=answer2,
        )

        turns = await _turns(cog, last)

        assert turns[0].text.startswith("[Earlier message from alice at <t:")
        assert turns[0].text.endswith("how many nodes?")
        assert turns[3].text.startswith("[Earlier message from bob at <t:")
        assert "[Question from alice]\nand mine?" in turns[-1].text

    async def test_mentions_of_others_are_names(self, cog: Ask) -> None:
        question = _message(
            f"<@{BOT_ID}> what did <@42> mean?",
            clean_content="@Rocket Watch what did @carol mean?",
            mentions=[_user(BOT_ID, "Rocket Watch"), _user(42, "carol")],
        )
        [turn] = await _turns(cog, question)
        assert turn.text.endswith("[Question from owner]\nwhat did @carol mean?")

    async def test_a_cut_off_conversation_still_opens_with_a_user_turn(
        self, cog: Ask, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(ask_module, "MAX_CHAIN", 2)
        question = _message(message_id=10)
        answer = _answer_message(11, parent=question)
        turns = await _turns(cog, _message("more", message_id=12, parent=answer))

        assert [t.role for t in turns] == ["user", "assistant", "user", "user"]
        assert turns[0].text == "[Earlier messages here are no longer available]"
        assert turns[1].text == "4,000 nodes"

    async def test_previous_answer_brings_its_files(self, cog: Ask) -> None:
        first = _message(f"<@{BOT_ID}> top nodes?", message_id=10)
        answer = _answer_message(
            11,
            "cut short…",
            parent=first,
            attachments=[
                _attachment("text/csv", b"node,stake\n0x1,5", "nodes.csv"),
                _attachment("text/markdown", b"the full answer", "answer.md"),
                _attachment("image/png", PNG, "chart.png"),
            ],
        )
        follow_up = _message("sort by stake", message_id=12, parent=answer)

        (_, previous, _, charts, _), files = await cog._build_turns(follow_up)

        # the full text replaces the clipped one
        assert previous.text == (
            "the full answer\n\n[Attachment nodes.csv]\nnode,stake\n0x1,5"
            "\n\n[Attachment chart.png]"
        )
        # assistant turns can't hold images, so the chart follows in a user turn
        assert charts.role == "user"
        assert "chart.png" in charts.text
        assert [i.data for i in charts.images] == [PNG]
        assert files == {"nodes.csv": b"node,stake\n0x1,5", "chart.png": PNG}

    async def test_question_images_come_before_older_ones(self, cog: Ask) -> None:
        first = _message(f"<@{BOT_ID}> chart it", message_id=10)
        charts = [
            _attachment("image/png", PNG, f"c{i}.png")
            for i in range(ask_module.MAX_IMAGES)
        ]
        answer = _answer_message(11, parent=first, attachments=charts)
        photo = _attachment("image/jpeg", JPEG, "photo.jpg")
        follow_up = _message(
            "like this one", message_id=12, parent=answer, attachments=[photo]
        )

        turns, files = await cog._build_turns(follow_up)

        assert [i.data for i in turns[-1].images] == [JPEG]
        assert sum(len(t.images) for t in turns) == ask_module.MAX_IMAGES
        # charts past the budget still reach the sandbox
        assert len(files) == ask_module.MAX_IMAGES

    async def test_newer_answer_files_win_a_shared_name(self, cog: Ask) -> None:
        first = _message(f"<@{BOT_ID}> chart it", message_id=10)
        old = _answer_message(
            11, parent=first, attachments=[_attachment("image/png", png(1), "c.png")]
        )
        again = _message("redo it", message_id=12, parent=old)
        new = _answer_message(
            13, parent=again, attachments=[_attachment("image/png", png(2), "c.png")]
        )
        follow_up = _message("thanks", message_id=14, parent=new)

        _, files = await cog._build_turns(follow_up)

        assert files == {"c.png": png(2)}

    async def test_linked_messages_are_context(self, cog: Ask) -> None:
        linked = _message("my earlier take", message_id=70, author_id=OWNER_ID)
        channel = MagicMock(spec=discord.TextChannel)
        channel.fetch_message = AsyncMock(return_value=linked)
        cog.bot.get_channel = MagicMock(return_value=channel)
        link = "https://discord.com/channels/1/2/70"

        turns = await _turns(
            cog, _message(f"<@{BOT_ID}> is {link} still right? {link}")
        )

        # quoted even when it's the owner's own message, and each link once
        assert [t.role for t in turns] == ["user", "user"]
        # names the link, so the model knows this is the message it points to
        assert turns[0].text.startswith(f"[Linked message {link} from owner")
        assert turns[0].text.endswith("my earlier take")
        cog.bot.get_channel.assert_called_once_with(2)
        channel.fetch_message.assert_awaited_once_with(70)
        assert turns[1].text.endswith(f"is {link} still right? {link}")

    async def test_link_the_asker_cant_read_is_opened(self, cog: Ask) -> None:
        linked = _message("staff notes", message_id=70)
        channel = MagicMock(spec=discord.TextChannel)
        channel.permissions_for.return_value = discord.Permissions.none()
        channel.fetch_message = AsyncMock(return_value=linked)
        cog.bot.get_channel = MagicMock(return_value=channel)
        link = "https://discord.com/channels/1/2/70"

        turns = await _turns(cog, _message(f"<@{BOT_ID}> what about {link}"))

        assert turns[0].text.endswith("staff notes")

    async def test_dm_link_is_not_opened(self, cog: Ask) -> None:
        channel = MagicMock(spec=discord.DMChannel)
        channel.fetch_message = AsyncMock()
        cog.bot.get_channel = MagicMock(return_value=channel)
        link = "https://discord.com/channels/@me/2/70"

        turns = await _turns(cog, _message(f"<@{BOT_ID}> what about {link}"))

        assert turns[0].text == f"[Linked message {link} couldn't be opened]"
        channel.fetch_message.assert_not_awaited()

    async def test_unreadable_link_is_noted(self, cog: Ask) -> None:
        cog.bot.get_channel = MagicMock(return_value=None)
        cog.bot.fetch_channel = AsyncMock(
            side_effect=discord.Forbidden(MagicMock(status=403), "no access")
        )
        turns = await _turns(
            cog,
            _message(f"<@{BOT_ID}> what about https://ptb.discord.com/channels/1/2/70"),
        )
        assert turns[0].text == (
            "[Linked message https://ptb.discord.com/channels/1/2/70 couldn't be opened]"
        )

    async def test_quoted_bot_embed_is_context(self, cog: Ask) -> None:
        event = _message(
            message_id=10,
            author_id=BOT_ID,
            author_name="Rocket Watch",
            embeds=[discord.Embed(title="Megapool deployed", description="node 0x1")],
        )
        [context, _] = await _turns(cog, _message(f"<@{BOT_ID}> who?", parent=event))
        assert context.role == "user"
        assert "**Megapool deployed**\nnode 0x1" in context.text

    async def test_images_are_capped(self, cog: Ask) -> None:
        images = [_attachment("image/jpeg", JPEG) for _ in range(6)]
        turns = await _turns(cog, _message(f"<@{BOT_ID}> compare", attachments=images))
        assert len(turns[0].images) == ask_module.MAX_IMAGES

    async def test_deleted_parent_ends_chain(self, cog: Ask) -> None:
        parent = _message(message_id=10)
        question = _message(f"<@{BOT_ID}> hm", parent=parent)
        question.channel.fetch_message.side_effect = discord.NotFound(
            MagicMock(status=404), "gone"
        )
        assert len(await _turns(cog, question)) == 1


class TestRenderAnswer:
    def test_reply_is_one_card(self) -> None:
        view, files = render_answer(
            _answer(), {}, footer_text="3 tool calls", asker_id=ASKER_ID
        )
        [card] = view.to_components()
        assert card["type"] == discord.ComponentType.container.value
        assert card["accent_color"] == CustomColors.ORANGE.value
        assert _texts(view) == ["There are **4,000** nodes.", "-# 3 tool calls"]
        assert files == []

    def test_asker_can_delete_the_answer(self) -> None:
        view, _ = render_answer(
            _answer(), {}, footer_text="3 tool calls", asker_id=ASKER_ID
        )
        [button] = [
            c
            for c in _components(view)
            if c["type"] == discord.ComponentType.button.value
        ]
        assert button["custom_id"] == f"button:delete:{ASKER_ID}"

    def test_choices_are_buttons_for_the_asker(self) -> None:
        choices = ["Megapools", "Minipools", " ", "Megapools", "x" * 100]
        view, _ = render_answer(
            _answer(asks_back=True, choices=choices),
            {},
            footer_text="1 tool calls",
            asker_id=ASKER_ID,
        )

        buttons = [
            c
            for c in _components(view)
            if c["type"] == discord.ComponentType.button.value and "label" in c
        ]
        assert [b["label"] for b in buttons] == ["Megapools", "Minipools", "x" * 80]
        assert [b["custom_id"] for b in buttons] == [
            f"ask:choice:{ASKER_ID}:{i}" for i in range(3)
        ]

    def test_at_most_five_choices(self) -> None:
        view, _ = render_answer(
            _answer(choices=[f"option {i}" for i in range(8)]),
            {},
            footer_text="1 tool calls",
            asker_id=ASKER_ID,
        )
        labels = [c.get("label") for c in _components(view) if c.get("label")]
        assert len(labels) == ask_module.MAX_CHOICES

    def test_gallery_and_downloads(self) -> None:
        files = {"a.png": PNG, "b.png": PNG, "nodes.csv": b"x"}
        view, attached = render_answer(
            _answer(
                TextBlock(text="Charts:"),
                ImagesBlock(images=["a.png", "b.png", "missing.png", "nodes.csv"]),
                attachments=["nodes.csv", "a.png", "missing.csv"],
            ),
            files,
            footer_text="1 tool calls",
            asker_id=ASKER_ID,
        )
        components = _components(view)
        [gallery] = [
            c
            for c in components
            if c["type"] == discord.ComponentType.media_gallery.value
        ]
        assert [i["media"]["url"] for i in gallery["items"]] == [
            "attachment://a.png",
            "attachment://b.png",
        ]
        downloads = [
            c["file"]["url"]
            for c in components
            if c["type"] == discord.ComponentType.file.value
        ]
        assert downloads == ["attachment://nodes.csv"]
        assert [f.filename for f in attached] == ["a.png", "b.png", "nodes.csv"]

    def test_blank_text_blocks_are_skipped(self) -> None:
        view, _ = render_answer(
            _answer(TextBlock(text="  "), TextBlock(text="hi")),
            {},
            footer_text="1 tool calls",
            asker_id=ASKER_ID,
        )
        assert _texts(view) == ["hi", "-# 1 tool calls"]

    def test_overlong_text_fits_and_full_text_is_attached(self) -> None:
        blocks = [TextBlock(text="x" * 3000), TextBlock(text="y" * 3000)]
        view, attached = render_answer(
            _answer(*blocks), {}, footer_text="1 tool calls", asker_id=ASKER_ID
        )

        assert sum(len(t) for t in _texts(view)) <= MAX_MESSAGE_TEXT
        assert _texts(view)[1].endswith("…")
        [full] = attached
        assert full.filename == FULL_ANSWER_FILE
        assert full.fp.read().decode() == "x" * 3000 + "\n\n" + "y" * 3000

    def test_attachments_fit_discords_limit_and_keep_the_full_text(self) -> None:
        charts = {f"c{i}.png": PNG for i in range(12)}
        csvs = {f"d{i}.csv": b"x" for i in range(3)}
        blocks = [
            TextBlock(text="x" * 5000),
            ImagesBlock(images=list(charts)[:6]),
            ImagesBlock(images=list(charts)[6:]),
        ]
        _, attached = render_answer(
            _answer(*blocks, attachments=list(csvs)),
            charts | csvs,
            footer_text="1 tool calls",
            asker_id=ASKER_ID,
        )

        names = [f.filename for f in attached]
        assert len(names) == 10
        assert FULL_ANSWER_FILE in names

    def test_gallery_takes_other_image_types(self) -> None:
        files = {"photo.JPG": b"jpg", "chart.svg": b"<svg/>"}
        view, _ = render_answer(
            _answer(ImagesBlock(images=list(files))),
            files,
            footer_text="1 tool calls",
            asker_id=ASKER_ID,
        )
        [gallery] = [
            c
            for c in _components(view)
            if c["type"] == discord.ComponentType.media_gallery.value
        ]
        assert [i["media"]["url"] for i in gallery["items"]] == [
            "attachment://photo.JPG"
        ]

    def test_short_answer_has_no_full_text_file(self) -> None:
        _, attached = render_answer(
            _answer(), {}, footer_text="1 tool calls", asker_id=ASKER_ID
        )
        assert attached == []


class TestUsageFooter:
    def test_tokens_and_cache_share(self) -> None:
        usage = Usage(
            tool_calls=26,
            input_tokens=40_000,
            cached_tokens=30_000,
            output_tokens=2_000,
        )
        assert usage_footer(usage).startswith("26 tool calls · 42k tokens · 75% cached")

    def test_cost(self) -> None:
        assert usage_footer(Usage(cost=0.0912)).endswith(" · ≈$0.09")

    def test_tiny_cost(self) -> None:
        assert usage_footer(Usage(cost=0.003)).endswith(" · <$0.01")

    def test_single_tool_call(self) -> None:
        footer = usage_footer(Usage(tool_calls=1))
        assert footer.startswith("1 tool call ·")

    def test_without_usage(self) -> None:
        assert usage_footer(Usage()) == "0 tool calls · 0 tokens · <$0.01"


class TestOnMessage:
    @pytest.fixture
    def run_agent(self, monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
        async def answer(
            _llm: AnthropicProvider,
            _system: str,
            _turns: list[Turn],
            tools: list[AgentTool],
            _schema: type[Answer],
            **_kwargs: Any,
        ) -> AgentResult[Answer]:
            save = next(t for t in tools if t.name == "save_file")
            await save.run(FileInput(filename="nodes.csv", content="a,b"))
            return AgentResult(
                _answer(
                    TextBlock(text="There are **4,000** nodes."),
                    ImagesBlock(images=["pie.png"]),
                    attachments=["nodes.csv"],
                ),
                Usage(tool_calls=2),
                files={"pie.png": PNG},
            )

        run_agent = AsyncMock(side_effect=answer)
        monkeypatch.setattr(ask_module, "run_agent", run_agent)
        return run_agent

    async def test_answers_with_layout_and_files(
        self, cog: Ask, run_agent: AsyncMock
    ) -> None:
        message = _message(f"<@{BOT_ID}> list nodes")
        await cog.on_message(message)

        run_agent.assert_awaited_once()
        web_tools = {t["name"] for t in run_agent.call_args.kwargs["server_tools"]}
        assert web_tools == {"web_search", "web_fetch"}
        assert run_agent.call_args.kwargs["code_execution"] is True
        [(style, _)] = run_agent.call_args.kwargs["container_files"]
        assert style.endswith(".mplstyle")
        # the agent wraps up before the hard timeout cuts it off
        assert run_agent.call_args.kwargs["time_limit"] < ask_module.ANSWER_TIMEOUT
        kwargs = message.reply.call_args.kwargs
        assert "There are **4,000** nodes." in _texts(kwargs["view"])
        # pie.png was drawn in the sandbox, nodes.csv by save_file
        assert [f.filename for f in kwargs["files"]] == ["pie.png", "nodes.csv"]
        assert kwargs["mention_author"] is False

    async def test_reply_to_answer_is_a_follow_up(
        self, cog: Ask, run_agent: AsyncMock
    ) -> None:
        message = _message(f"<@{BOT_ID}> list nodes")
        await cog.on_message(message)
        answer = _answer_message(
            message.reply.return_value.id,
            parent=message,
            attachments=[_attachment("image/png", PNG, "pie.png")],
        )

        follow_up = _reply_to(answer, "only active ones")
        await cog.on_message(follow_up)
        await follow_up.reply.call_args.kwargs["view"].yes.callback(
            _interaction(OWNER_ID)
        )

        assert run_agent.await_count == 2
        # the earlier chart goes to the sandbox next to the style file
        names = [n for n, _ in run_agent.call_args.kwargs["container_files"]]
        assert names == [ask_module.CHART_STYLE.name, "pie.png"]

    async def test_records_the_tool_calls_of_an_answer(
        self, cog: Ask, run_agent: AsyncMock
    ) -> None:
        calls = [ToolCall("mongo_find", {"collection": "minipools"})]
        run_agent.side_effect = None
        run_agent.return_value = AgentResult(_answer(), Usage(), calls=calls)
        message = _message(f"<@{BOT_ID}> list nodes")

        await cog.on_message(message)

        [saved] = [c.args[0] for c in cog.traces.collection.insert_one.call_args_list]
        assert saved["_id"] == message.reply.return_value.id
        assert saved["calls"][0]["tool"] == "mongo_find"

    async def test_records_a_question_back(
        self, cog: Ask, run_agent: AsyncMock
    ) -> None:
        run_agent.side_effect = None
        run_agent.return_value = AgentResult(
            _answer(TextBlock(text="Which pools?"), asks_back=True), Usage()
        )

        await cog.on_message(_message(f"<@{BOT_ID}> list pools"))

        [saved] = [c.args[0] for c in cog.traces.collection.insert_one.call_args_list]
        assert saved["asks_back"] is True

    @pytest.fixture
    def asked_owner_back(self, cog: Ask) -> None:
        async def find_one(query: dict[str, Any], *_: Any) -> dict[str, Any] | None:
            return {"asker": OWNER_ID} if query.get("asks_back") else None

        cog.traces.collection.find_one = AsyncMock(side_effect=find_one)

    @pytest.mark.usefixtures("asked_owner_back")
    async def test_reply_to_a_question_back_answers_right_away(
        self, cog: Ask, run_agent: AsyncMock
    ) -> None:
        message = _reply_to(_answer_message(50, "Which pools?"), "megapools")

        await cog.on_message(message)

        run_agent.assert_awaited_once()
        assert "Do you want me to respond?" not in message.reply.call_args.args

    @pytest.mark.usefixtures("asked_owner_back")
    async def test_others_replying_to_a_question_back_are_asked_first(
        self, cog: Ask, run_agent: AsyncMock
    ) -> None:
        message = _reply_to(_answer_message(50, "Which pools?"), "megapools")
        message.author.id = STRANGER_ID

        await cog.on_message(message)

        run_agent.assert_not_awaited()
        assert message.reply.call_args.args == ("Do you want me to respond?",)

    async def test_failing_to_record_doesnt_fail_the_answer(
        self, cog: Ask, run_agent: AsyncMock
    ) -> None:
        cog.traces.collection.insert_one.side_effect = PyMongoError("down")
        message = _message(f"<@{BOT_ID}> list nodes")

        await cog.on_message(message)

        message.reply.assert_awaited_once()
        cog.bot.report_error.assert_not_awaited()

    async def test_anyone_in_the_server_can_ask(
        self, cog: Ask, run_agent: AsyncMock
    ) -> None:
        message = _message(f"<@{BOT_ID}> how many nodes?", author_id=STRANGER_ID)
        await cog.on_message(message)
        run_agent.assert_awaited_once()

    async def test_mention_in_a_reply_answers_right_away(
        self, cog: Ask, run_agent: AsyncMock
    ) -> None:
        event = _message(message_id=50, author_id=BOT_ID)
        await cog.on_message(_reply_to(event, f"<@{BOT_ID}> what's this?"))
        run_agent.assert_awaited_once()

    async def test_reply_ping_asks_first(self, cog: Ask, run_agent: AsyncMock) -> None:
        event = _message(message_id=50, author_id=BOT_ID)
        message = _reply_to(event, "what's this?")

        await cog.on_message(message)

        run_agent.assert_not_awaited()
        assert message.reply.call_args.args == ("Do you want me to respond?",)
        view = message.reply.call_args.kwargs["view"]
        assert isinstance(view, ConfirmView)
        styles = {b.label: b.style for b in view.children if isinstance(b, ui.Button)}
        assert styles == {
            "Yes": discord.ButtonStyle.success,
            "Shut Up": discord.ButtonStyle.danger,
        }

    async def test_yes_answers_and_removes_the_prompt(
        self, cog: Ask, run_agent: AsyncMock
    ) -> None:
        message = _reply_to(_answer_message(50), "and megapools?")
        await cog.on_message(message)
        view = message.reply.call_args.kwargs["view"]
        interaction = _interaction(OWNER_ID)

        await view.yes.callback(interaction)

        interaction.message.delete.assert_awaited_once()
        run_agent.assert_awaited_once()

    async def test_shut_up_removes_the_prompt(
        self, cog: Ask, run_agent: AsyncMock
    ) -> None:
        message = _reply_to(_answer_message(50), "lol")
        await cog.on_message(message)
        view = message.reply.call_args.kwargs["view"]
        interaction = _interaction(OWNER_ID)

        await view.shut_up.callback(interaction)

        interaction.message.delete.assert_awaited_once()
        run_agent.assert_not_awaited()

    async def test_only_the_replier_can_choose(self, cog: Ask) -> None:
        message = _reply_to(_answer_message(50), "and megapools?")
        await cog.on_message(message)
        view = message.reply.call_args.kwargs["view"]
        other = _interaction(STRANGER_ID)

        assert not await view.interaction_check(other)
        other.response.send_message.assert_awaited_once()
        assert await view.interaction_check(_interaction(OWNER_ID))

    async def test_unanswered_prompt_goes_away(self, cog: Ask) -> None:
        message = _reply_to(_answer_message(50), "and megapools?")
        await cog.on_message(message)
        view = message.reply.call_args.kwargs["view"]

        await view.on_timeout()

        message.reply.return_value.delete.assert_awaited_once()

    @pytest.mark.parametrize(
        "message",
        [
            _message("just chatting"),
            _reply_to(_message(message_id=50, author_id=BOT_ID), "nice", ping=False),
            _reply_to(_message(message_id=50, author_id=STRANGER_ID), "true?"),
            _message(f"<@{BOT_ID}> hi", is_bot=True),
        ],
        ids=["no mention", "reply without ping", "reply to a person", "a bot"],
    )
    async def test_ignored(
        self, cog: Ask, run_agent: AsyncMock, message: MagicMock
    ) -> None:
        await cog.on_message(message)
        run_agent.assert_not_awaited()
        message.reply.assert_not_awaited()
        message.add_reaction.assert_not_awaited()

    @pytest.mark.parametrize("in_guild", [True, False], ids=["other server", "DM"])
    async def test_shrugs_outside_the_server(
        self, cog: Ask, run_agent: AsyncMock, in_guild: bool
    ) -> None:
        message = _message(f"<@{BOT_ID}> how many nodes?", in_guild=in_guild)
        if in_guild:
            message.guild.id = SERVER_ID + 1
        await cog.on_message(message)
        run_agent.assert_not_awaited()
        message.add_reaction.assert_awaited_once_with("\N{SHRUG}")

    async def test_failed_shrug_is_ignored(
        self, cog: Ask, run_agent: AsyncMock
    ) -> None:
        message = _message(f"<@{BOT_ID}> hi", in_guild=False)
        message.add_reaction.side_effect = discord.Forbidden(
            MagicMock(status=403), "no reactions"
        )
        await cog.on_message(message)
        cog.bot.report_error.assert_not_awaited()

    async def test_answers_ping_no_one(self, cog: Ask, run_agent: AsyncMock) -> None:
        message = _message(f"<@{BOT_ID}> list nodes")
        await cog.on_message(message)
        allowed = message.reply.call_args.kwargs["allowed_mentions"]
        assert allowed.to_dict()["parse"] == []

    async def test_strangers_get_public_collections_only(
        self, cog: Ask, run_agent: AsyncMock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        tools = MagicMock(side_effect=ask_module.AskTools)
        monkeypatch.setattr(ask_module, "AskTools", tools)
        await cog.on_message(_message(f"<@{BOT_ID}> hi", author_id=STRANGER_ID))
        await cog.on_message(_message(f"<@{BOT_ID}> hi"))
        stranger, owner = (c.kwargs for c in tools.call_args_list)
        assert stranger["collections"] == PUBLIC_COLLECTIONS
        assert owner["collections"] is None

    async def test_cost_is_capped_and_recorded(
        self, cog: Ask, run_agent: AsyncMock
    ) -> None:
        async def costly(*_a: Any, usage: Usage, **_k: Any) -> AgentResult[Answer]:
            usage.cost = 0.4
            return AgentResult(_answer(), usage)

        run_agent.side_effect = costly
        await cog.on_message(_message(f"<@{BOT_ID}> list nodes"))

        limit = cfg.ask.question_limit_cents / 100
        assert run_agent.call_args.kwargs["max_cost"] == limit
        [(_, update)] = [
            c.args for c in cog.budget.collection.update_one.call_args_list
        ]
        assert update["$inc"]["spent"] == 0.4

    async def test_refuses_once_the_budget_is_spent(
        self, cog: Ask, run_agent: AsyncMock
    ) -> None:
        cog.budget.collection.find_one.return_value = {"spent": 2.4}
        message = _message(f"<@{BOT_ID}> list nodes")

        await cog.on_message(message)

        run_agent.assert_not_awaited()
        message.reply.assert_not_awaited()
        message.add_reaction.assert_awaited_once_with(ask_module.BROKE)

    async def test_no_prompt_once_the_budget_is_spent(
        self, cog: Ask, run_agent: AsyncMock
    ) -> None:
        cog.budget.collection.find_one.return_value = {"spent": 2.4}
        message = _reply_to(_answer_message(50), "and megapools?")

        await cog.on_message(message)

        message.reply.assert_not_awaited()
        message.add_reaction.assert_awaited_once_with(ask_module.BROKE)

    async def test_no_prompt_while_the_replier_has_a_question_running(
        self, cog: Ask, run_agent: AsyncMock
    ) -> None:
        cog.running.add(OWNER_ID)
        message = _reply_to(_answer_message(50), "and megapools?")

        await cog.on_message(message)

        message.reply.assert_not_awaited()
        message.add_reaction.assert_awaited_once_with(ask_module.BUSY)

    async def test_one_question_at_a_time_per_person(
        self, cog: Ask, run_agent: AsyncMock
    ) -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow(*_a: Any, **_k: Any) -> AgentResult[Answer]:
            started.set()
            await release.wait()
            return AgentResult(_answer(), Usage())

        run_agent.side_effect = slow
        first = asyncio.create_task(cog.on_message(_message(f"<@{BOT_ID}> a")))
        await started.wait()
        second = _message(f"<@{BOT_ID}> b", message_id=101)

        await cog.on_message(second)
        release.set()
        await first

        assert run_agent.await_count == 1
        second.add_reaction.assert_awaited_once_with(ask_module.BUSY)

    async def test_slow_answer_times_out(
        self, cog: Ask, run_agent: AsyncMock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def stuck(*_a: Any, usage: Usage, **_k: Any) -> None:
            usage.tool_calls = 3
            await asyncio.sleep(60)

        run_agent.side_effect = stuck
        monkeypatch.setattr(ask_module, "ANSWER_TIMEOUT", 0.01)
        message = _message(f"<@{BOT_ID}> list nodes")

        await cog.on_message(message)

        embed = message.reply.call_args.kwargs["embed"]
        assert embed.title == "That took too long"
        # what the abandoned run used is still shown
        assert embed.footer.text.startswith("3 tool calls")
        cog.bot.report_error.assert_not_awaited()

    async def test_failure_is_reported(self, cog: Ask, run_agent: AsyncMock) -> None:
        async def fail(*_a: Any, usage: Usage, **_k: Any) -> None:
            usage.tool_calls = 4
            raise RuntimeError("node down")

        run_agent.side_effect = fail
        message = _message(f"<@{BOT_ID}> list nodes")

        await cog.on_message(message)

        cog.bot.report_error.assert_awaited_once()
        embed = message.reply.call_args.kwargs["embed"]
        # details stay with the owner, since they can hold endpoint URLs
        assert "node down" not in embed.description
        assert embed.footer.text.startswith("4 tool calls")
        # replying to an error doesn't continue a conversation
        assert not cog._is_answer(_message(author_id=BOT_ID, embeds=[embed]))

    async def test_rejected_reply_falls_back_to_error(
        self, cog: Ask, run_agent: AsyncMock
    ) -> None:
        message = _message(f"<@{BOT_ID}> list nodes")
        message.reply.side_effect = [
            discord.HTTPException(MagicMock(status=400), "invalid layout"),
            MagicMock(id=5000),
        ]

        await cog.on_message(message)

        cog.bot.report_error.assert_awaited_once()
        assert message.reply.call_args.kwargs["embed"].title == "Couldn't answer that"


class TestChoices:
    @pytest.fixture
    def run_agent(self, monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
        run_agent = AsyncMock(return_value=AgentResult(_answer(), Usage()))
        monkeypatch.setattr(ask_module, "run_agent", run_agent)
        return run_agent

    @pytest.fixture
    def answer(self) -> MagicMock:
        """An answer that asked back, with its buttons as Discord returns them."""
        question = _message(f"<@{BOT_ID}> list pools", message_id=10)
        answer = _answer_message(11, parent=question)
        view, _ = render_answer(
            _answer(TextBlock(text="Which pools?"), choices=["Megapools", "Minipools"]),
            {},
            footer_text="0 tool calls · 2k tokens · <$0.01",
            asker_id=OWNER_ID,
        )
        answer.components = [
            discord.components._component_factory(c) for c in view.to_components()
        ]

        async def reply(content: str, **_: Any) -> MagicMock:
            return _message(
                content,
                message_id=12,
                author_id=BOT_ID,
                parent=answer,
                mentions=[_user(OWNER_ID, "owner")],
            )

        answer.reply = AsyncMock(side_effect=reply)
        return answer

    @staticmethod
    def _click(cog: Ask, answer: MagicMock, user_id: int) -> MagicMock:
        interaction = _interaction(user_id)
        interaction.user.mention = f"<@{user_id}>"
        interaction.user.display_name = "owner"
        interaction.message = answer
        interaction.client.get_cog = MagicMock(return_value=cog)
        interaction.response.edit_message = AsyncMock()
        return interaction

    async def test_click_is_answered_as_the_askers_reply(
        self, cog: Ask, run_agent: AsyncMock, answer: MagicMock
    ) -> None:
        interaction = self._click(cog, answer, OWNER_ID)

        await ChoiceButton(OWNER_ID, 0, "Megapools").callback(interaction)

        assert answer.reply.call_args.args == (f"<@{OWNER_ID}> chose: Megapools",)
        assert answer.reply.call_args.kwargs["allowed_mentions"].users is False
        turns = run_agent.call_args.args[2]
        assert turns[-1].text.endswith(
            "[owner picked one of the answers you offered]\nMegapools"
        )
        assert any(t.role == "assistant" and "Which pools?" in t.text for t in turns)
        [saved] = [c.args[0] for c in cog.traces.collection.insert_one.call_args_list]
        assert saved["asker"] == OWNER_ID

    async def test_choices_close_once_one_is_clicked(
        self, cog: Ask, run_agent: AsyncMock, answer: MagicMock
    ) -> None:
        interaction = self._click(cog, answer, OWNER_ID)

        await ChoiceButton(OWNER_ID, 0, "Megapools").callback(interaction)

        view = interaction.response.edit_message.call_args.kwargs["view"]
        buttons = {
            b.custom_id: b.disabled
            for b in view.walk_children()
            if isinstance(b, ui.Button)
        }
        assert buttons == {
            f"ask:choice:{OWNER_ID}:0": True,
            f"ask:choice:{OWNER_ID}:1": True,
            f"button:delete:{OWNER_ID}": False,
        }

    async def test_only_the_asker_can_click(
        self, cog: Ask, run_agent: AsyncMock, answer: MagicMock
    ) -> None:
        interaction = self._click(cog, answer, STRANGER_ID)

        await ChoiceButton(OWNER_ID, 0, "Megapools").callback(interaction)

        interaction.response.send_message.assert_awaited_once()
        answer.reply.assert_not_awaited()
        run_agent.assert_not_awaited()

    async def test_busy_asker_waits(
        self, cog: Ask, run_agent: AsyncMock, answer: MagicMock
    ) -> None:
        cog.running.add(OWNER_ID)
        interaction = self._click(cog, answer, OWNER_ID)

        await ChoiceButton(OWNER_ID, 0, "Megapools").callback(interaction)

        interaction.response.send_message.assert_awaited_once()
        interaction.response.edit_message.assert_not_awaited()
        run_agent.assert_not_awaited()

    async def test_button_works_after_a_restart(self) -> None:
        match = re.fullmatch(
            ChoiceButton.__discord_ui_compiled_template__, "ask:choice:7:1"
        )
        assert match is not None

        button = await ChoiceButton.from_custom_id(
            MagicMock(), ui.Button(label="Minipools"), match
        )

        assert (button.asker_id, button.label) == (7, "Minipools")

    async def test_earlier_click_reads_as_the_askers_reply(
        self, cog: Ask, answer: MagicMock
    ) -> None:
        choice = await answer.reply(f"<@{OWNER_ID}> chose: Megapools")
        later = _answer_message(13, "There are 300 megapools.", parent=choice)
        follow_up = _reply_to(later, f"<@{BOT_ID}> and minipools?")

        turns = await _turns(cog, follow_up)

        [picked] = [t for t in turns if "picked one of the answers" in t.text]
        assert picked.role == "user"
        assert picked.text.endswith("Megapools")


class TestQuestionLimit:
    async def test_comes_from_the_config(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(cfg._instance.ask, "question_limit_cents", 40)
        bot = make_bot()
        cog = Ask(bot, AnthropicProvider(api_key="k", model="m"))
        cog.budget.collection = MagicMock()
        cog.budget.collection.find_one = AsyncMock(return_value=None)
        assert await cog.budget.hold("a") == pytest.approx(0.4)

    async def test_low_limit_still_lets_questions_start(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(cfg._instance.ask, "question_limit_cents", 10)
        cog = Ask(make_bot(), AnthropicProvider(api_key="k", model="m"))
        cog.budget.collection = MagicMock()
        cog.budget.collection.find_one = AsyncMock(return_value=None)
        assert await cog.budget.hold("a") == pytest.approx(0.1)


class TestAgentInfo:
    async def test_shows_model_and_spending(self, cog: Ask) -> None:
        cog.budget.today = AsyncMock(return_value=Spending(0.87, 2))
        cog.budget.this_week = AsyncMock(return_value=Spending(3.2, 1))
        cog.budget.this_month = AsyncMock(return_value=Spending(12.5, 30))

        embed = await run_command(cog, "agent_info", make_interaction())

        fields = {f.name: f.value for f in embed.fields}
        # two even rows of three
        assert list(fields) == [
            "Model",
            "Limit Per Question",
            "Budget Resets",
            "Today",
            "This Week",
            "This Month",
        ]
        assert fields["Model"] == "`m`"
        assert fields["Budget Resets"].startswith("<t:")
        assert fields["Today"] == "$0.87 of $2.50\n2 questions"
        assert fields["This Week"] == "$3.20\n1 question"
        assert fields["This Month"] == "$12.50\n30 questions"
        limit = cfg.ask.question_limit_cents / 100
        assert fields["Limit Per Question"] == f"${limit:.2f}"


class TestSetup:
    async def test_loads_with_anthropic(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            cfg._instance.ask,
            "llm",
            LLMConfig(provider="anthropic", api_key="k", model="m"),
        )
        bot = make_bot()
        bot.add_cog = AsyncMock()
        await setup(bot)
        bot.add_cog.assert_awaited_once()
        bot.add_dynamic_items.assert_called_once_with(ChoiceButton)

    @pytest.mark.parametrize(
        "llm",
        [LLMConfig(), LLMConfig(provider="openai", api_key="k", model="m")],
    )
    async def test_skips_without_anthropic(
        self, monkeypatch: pytest.MonkeyPatch, llm: LLMConfig
    ) -> None:
        monkeypatch.setattr(cfg._instance.ask, "llm", llm)
        bot = make_bot()
        bot.add_cog = AsyncMock()
        await setup(bot)
        bot.add_cog.assert_not_awaited()
