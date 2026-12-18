"""The Discord client: owns shared services, loads cogs and syncs slash commands."""

import datetime
import hashlib
import json
import logging
import os
import time

import discord
from discord import app_commands
from discord.ext import commands

from .api import KoruxaAPI
from .config import Config
from .crypto import TokenCipher
from .db import Database

log = logging.getLogger(__name__)

# The bot never joins voice, so skip the "voice will NOT be supported" warnings.
discord.VoiceClient.warn_nacl = False
discord.VoiceClient.warn_dave = False

EXTENSIONS = [
    "bot.cogs.general",
    "bot.cogs.account",
    "bot.cogs.selfping",
    "bot.cogs.setup",
    "bot.cogs.worldboss",
    "bot.cogs.highscores",
    "bot.cogs.feed",
    "bot.cogs.rates",
    "bot.cogs.clan",
    "bot.cogs.updates",
    "bot.cogs.potions",  # experimental; only active when DEMO_GUILD_ID is set
    "bot.cogs.stock",    # experimental
    "bot.cogs.loans",    # experimental
    "bot.cogs.wiki",     # experimental
    "bot.cogs.contributions",  # experimental
    "bot.cogs.bankrequests",  # experimental
    "bot.cogs.skillfocus",
    "bot.cogs.access",
    "bot.cogs.guides",
    "bot.cogs.nodewatch",
]


class KoruxaBot(commands.Bot):
    def __init__(self, config: Config):
        # Slash commands need no privileged intents, but NodeWatch reads plain
        # messages in a watched channel to filter node-event pings, which needs
        # the privileged Message Content intent enabled for this bot in the
        # Discord Developer Portal (Bot tab) as well as here.
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(
            command_prefix=commands.when_mentioned,
            intents=intents,
            allowed_mentions=discord.AllowedMentions.none(),
            # Sent on every (re)connect, so it survives reconnects without re-setting it.
            activity=discord.CustomActivity(name=config.bot_status) if config.bot_status else None,
        )
        self.config = config
        self.db = Database(os.path.join(config.data_dir, "bot.db"))
        self.api = KoruxaAPI()
        self.cipher = TokenCipher(config.encryption_key)
        self._membership: dict[tuple[int, int], tuple[bool, float]] = {}

    async def setup_hook(self) -> None:
        await self.db.connect()
        await self.api.start()
        self.tree.error(self.on_app_command_error)

        for ext in EXTENSIONS:
            await self.load_extension(ext)
            log.info("Loaded extension %s", ext)

        await self._sync_commands()

    async def _sync_commands(self) -> None:
        """Register slash commands with Discord, but only when they changed:
        Discord rate-limits syncing, which slows down back-to-back restarts."""
        guild = discord.Object(id=self.config.guild_id) if self.config.guild_id else None
        if guild:
            self.tree.copy_global_to(guild=guild)
        payload = [cmd.to_dict(self.tree) for cmd in self.tree.get_commands(guild=guild)]
        digest = hashlib.sha256(json.dumps([payload, self.config.guild_id], sort_keys=True).encode()).hexdigest()

        if (await self.db.get_state("command_sync") or {}).get("digest") == digest:
            log.info("Slash commands unchanged; skipping sync")
            return
        synced = await self.tree.sync(guild=guild)
        await self.db.set_state("command_sync", {"digest": digest})
        log.info("Synced %d command(s) %s", len(synced), f"to guild {self.config.guild_id}" if guild else "globally")

    async def close(self) -> None:
        await super().close()
        await self.api.close()
        await self.db.close()

    async def is_member(self, guild: discord.Guild, user_id: int, ttl: float = 3600) -> bool:
        """Whether a user is in `guild`. Cached, since without the members intent it's a REST call."""
        cached = self._membership.get((guild.id, user_id))
        if cached and time.monotonic() - cached[1] < ttl:
            return cached[0]
        if guild.get_member(user_id) is not None:
            result = True
        else:
            try:
                await guild.fetch_member(user_id)
                result = True
            except discord.NotFound:
                result = False
            except discord.HTTPException:
                return cached[0] if cached else False
        self._membership[(guild.id, user_id)] = (result, time.monotonic())
        return result

    def clan_tag(self, guild_id: int | None) -> str:
        """The clan a server's highscores, feed and /topgains count: the clan of the token that server
        linked, else CLAN_TAG from .env ("" = everyone)."""
        cog = self.get_cog("Clan")
        return (cog.clan_tag_for(guild_id) if cog else "") or self.config.clan_tag  # type: ignore[attr-defined]

    async def clan_snapshots(self, guild: discord.Guild) -> list:
        """Linked characters shown on this server's highscores and feed: in the clan (see clan_tag),
        and linked by someone who is a member of the server."""
        tag = self.clan_tag(guild.id).lower()
        result = []
        for snap in await self.db.list_snapshots():
            if tag and (snap.clan_tag or "").lower() != tag:
                continue
            if await self.is_member(guild, snap.discord_id):
                result.append(snap)
        return result

    async def on_ready(self) -> None:
        log.info("Logged in as %s (id %s) in %d server(s)", self.user, self.user.id, len(self.guilds))
        for guild in list(self.guilds):
            await self.leave_if_not_allowed(guild)
        await self.enforce_guild_cap()

    async def on_guild_join(self, guild: discord.Guild) -> None:
        log.info("Added to server %s (%s)", guild.id, guild.name)
        if await self.leave_if_not_allowed(guild):
            return
        await self.enforce_guild_cap(joined=guild)

    async def leave_if_not_allowed(self, guild: discord.Guild) -> bool:
        """With ALLOWED_GUILDS set, this copy of the bot only serves those servers."""
        allowed = self.config.allowed_guilds
        if allowed and guild.id not in allowed:
            log.warning("Leaving server %s (%s): not in ALLOWED_GUILDS", guild.id, guild.name)
            await self._leave(guild)
            return True
        return False

    async def enforce_guild_cap(self, joined: discord.Guild | None = None) -> None:
        """Keep the bot in at most MAX_GUILDS servers (0 = unlimited)."""
        cap = self.config.max_guilds
        if not cap or len(self.guilds) <= cap:
            return
        if joined is not None:
            # A fresh invite tipped us over the cap: turn the newcomer away, keep the rest.
            log.warning("Leaving server %s (%s): already in %d server(s), the max", joined.id, joined.name, cap)
            await self._leave(joined)
            return
        # Startup and already over the cap (e.g. it was lowered): keep the earliest joiners.
        for guild in sorted(self.guilds, key=self._joined_at)[cap:]:
            log.warning("Leaving server %s (%s): over the max of %d server(s)", guild.id, guild.name, cap)
            await self._leave(guild)

    @staticmethod
    def _joined_at(guild: discord.Guild) -> tuple:
        me = guild.me
        when = me.joined_at if me and me.joined_at else datetime.datetime.min.replace(tzinfo=datetime.timezone.utc)
        return (when, guild.id)

    async def _leave(self, guild: discord.Guild) -> None:
        try:
            await guild.leave()
        except discord.HTTPException as e:
            log.warning("Couldn't leave server %s: %s", guild.id, e)

    async def on_interaction(self, interaction: discord.Interaction) -> None:
        # Only the command name: modal submissions carry the user's token in their data.
        if interaction.type is discord.InteractionType.application_command:
            log.info("User %s ran /%s", interaction.user.id, (interaction.data or {}).get("name"))

    async def on_app_command_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
        name = interaction.command.qualified_name if interaction.command else "?"
        log.error("Command /%s failed for user %s", name, interaction.user.id, exc_info=error)
        message = "Something went wrong running that command. The error has been logged."
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
