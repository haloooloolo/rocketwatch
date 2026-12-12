import logging
import sys
import traceback
from functools import cached_property
from pathlib import Path
from typing import Any

from discord import Guild, Intents, Interaction, Member, Role, Thread, User
from discord.abc import GuildChannel, Messageable, PrivateChannel
from discord.ext.commands import Bot
from pymongo import AsyncMongoClient
from pymongo.asynchronous.database import AsyncDatabase

from rocketwatch.utils.command_tree import RWCommandTree
from rocketwatch.utils.config import cfg
from rocketwatch.utils.file import TextFile
from rocketwatch.utils.retry import retry
from rocketwatch.utils.rocketpool import rp
from rocketwatch.utils.views import DeleteMessageButton

log = logging.getLogger("rocketwatch.bot")


class RocketWatch(Bot):
    def __init__(self, intents: Intents) -> None:
        super().__init__(command_prefix=(), tree_cls=RWCommandTree, intents=intents)

    @cached_property
    def db(self) -> AsyncDatabase[dict[str, Any]]:
        return AsyncMongoClient(cfg.mongodb.uri, tz_aware=True).rocketwatch

    @staticmethod
    def should_load_plugin(plugin: str, include: set[str], exclude: set[str]) -> bool:
        # inclusion takes precedence in case of collision
        if plugin in include:
            log.debug(f"Plugin {plugin} explicitly included")
            return True
        if plugin in exclude:
            log.debug(f"Plugin {plugin} explicitly excluded")
            return False
        if include:
            log.debug(f"Plugin {plugin} implicitly excluded")
            return False
        log.debug(f"Plugin {plugin} implicitly included")
        return True

    async def _load_plugins(self) -> None:
        chain = cfg.rocketpool.chain
        storage = cfg.rocketpool.manual_addresses["rocketStorage"]
        log.info(f"Running using storage contract {storage} (Chain: {chain})")

        log.info("Loading plugins...")
        included_modules = set(cfg.modules.include or [])
        excluded_modules = set(cfg.modules.exclude or [])

        for path in Path("plugins").iterdir():
            if not path.is_dir() or not (path / f"{path.name}.py").exists():
                continue
            plugin_name = path.name
            if not self.should_load_plugin(
                plugin_name, included_modules, excluded_modules
            ):
                log.warning(f"Skipping plugin {plugin_name}")
                continue

            log.info(f'Loading plugin "{plugin_name}"')
            try:
                extension_name = f"plugins.{plugin_name}.{plugin_name}"
                await self.load_extension(extension_name)
            except Exception as e:
                log.exception(f'Failed to load plugin "{plugin_name}"')
                await self.report_error(e)

        log.info("Finished loading plugins")

    async def setup_hook(self) -> None:
        await rp.async_init()
        # works on messages from before a restart, whichever plugin sent them
        self.add_dynamic_items(DeleteMessageButton)
        await self._load_plugins()

    async def sync_commands(self) -> None:
        log.info("Syncing command tree...")
        await self.tree.sync()
        for guild in self.guilds:
            await self.tree.sync(guild=guild)

    def clear_commands(self) -> None:
        self.tree.clear_commands(guild=None)
        for guild in self.guilds:
            self.tree.clear_commands(guild=guild)

    async def on_error(self, event_method: str, /, *args: Any, **kwargs: Any) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, Exception):
            log.exception(f"Error in listener {event_method}")
            await self.report_error(exc)
        else:
            log.exception("Ignoring BaseException in error handler")

    async def on_ready(self) -> None:
        assert self.user is not None
        log.info(f"Logged in as {self.user.name} ({self.user.id})")
        commands_enabled = cfg.modules.enable_commands
        if not commands_enabled:
            log.info("Commands disabled, clearing local tree...")
            self.clear_commands()
            if commands_enabled is None:
                log.info("Sync behavior unspecified, skipping")
                return

        await self.sync_commands()

    async def get_or_fetch_guild(self, guild_id: int) -> Guild:
        return self.get_guild(guild_id) or await self.fetch_guild(guild_id)

    async def get_or_fetch_channel(
        self, channel_id: int
    ) -> GuildChannel | PrivateChannel | Thread:
        return self.get_channel(channel_id) or await self.fetch_channel(channel_id)

    async def get_or_fetch_user(self, user_id: int) -> User:
        return self.get_user(user_id) or await self.fetch_user(user_id)

    async def get_or_fetch_member(self, guild_id: int, user_id: int) -> Member:
        guild: Guild = await self.get_or_fetch_guild(guild_id)
        return guild.get_member(user_id) or await guild.fetch_member(user_id)

    async def get_or_fetch_role(self, guild_id: int, role_id: int) -> Role:
        guild = await self.get_or_fetch_guild(guild_id)
        return guild.get_role(role_id) or await guild.fetch_role(role_id)

    async def report_error(
        self, exception: Exception, interaction: Interaction | None = None, *args: Any
    ) -> None:
        err_description = f"`{repr(exception)[:150]}`"

        if args:
            args_fmt = "\n".join(f"args[{i}] = {arg}" for i, arg in enumerate(args))
            err_description += f"\n```{args_fmt}```"

        if interaction:
            if interaction.command:
                cmd_name = interaction.command.name
            else:
                cmd_name = getattr(interaction, "data", {}).get("name", "unknown")
            cmd_options: Any = (
                interaction.namespace.__dict__
                if interaction.namespace
                else (interaction.data.get("options", []) if interaction.data else [])
            )
            err_description += (
                f"\n```"
                f"command = {cmd_name}\n"
                f"command.params = {cmd_options}\n"
                f"channel = {interaction.channel}\n"
                f"user = {interaction.user}"
                f"```"
            )

        error = getattr(exception, "original", exception)
        err_trace = "".join(
            traceback.format_exception(type(error), error, error.__traceback__)
        )
        log.error(err_trace)

        try:
            channel = await self.get_or_fetch_channel(cfg.discord.channels["errors"])
            file = TextFile(err_trace, "exception.txt")
            assert isinstance(channel, Messageable), (
                f"Error channel {channel} is not messageable"
            )
            await retry(tries=5, delay=5)(channel.send)(err_description, file=file)
        except Exception:
            log.exception("Failed to send message.")
