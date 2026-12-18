"""Clan bank item requests.

/request <item> <amount> opens a thread/post in the clan-bank channel that tracks
how much of the requested amount the bank currently holds (amount + %), updated as
stock changes. A button closes and deletes the request once the player collects.
State in bot_state "bank_requests" {guild: [{id, item_key, name, amount, requester_id, thread_id, message_id}]}.
"""

from __future__ import annotations

import logging
import re
import uuid

import discord
from discord import app_commands
from discord.ext import commands, tasks

log = logging.getLogger(__name__)

REQ_KEY = "bank_requests"
BANK_LIMIT = 2000


def _n(value) -> str:
    return f"{int(value):,}"


def _norm(value) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip().lower())


def _bar(frac: float, width: int = 16) -> str:
    filled = round(max(0.0, min(1.0, frac)) * width)
    return "█" * filled + "░" * (width - filled)


def request_embed(req: dict, current: int) -> discord.Embed:
    amount = int(req["amount"])
    frac = (current / amount) if amount else 1.0
    ready = current >= amount
    embed = discord.Embed(
        title=f"📋 {req['name']} ×{_n(amount)}",
        colour=discord.Colour.green() if ready else discord.Colour.gold(),
        description=(f"Requested by <@{req['requester_id']}>\n"
                     f"Bank has **{_n(current)} / {_n(amount)}**  `{_bar(frac)}`  {min(100, int(frac * 100))}%\n"
                     + ("✅ **Ready to collect!**" if ready else "⏳ Waiting for enough stock")),
    )
    embed.set_footer(text="Press the button once you've collected to close this request.")
    return embed


class RequestView(discord.ui.View):
    def __init__(self, bot: commands.Bot):
        super().__init__(timeout=None)
        self.bot = bot

    @discord.ui.button(label="Collected — close", style=discord.ButtonStyle.success, custom_id="koruxa:request:close")
    async def close(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        cog = self.bot.get_cog("BankRequests")
        if cog is not None:
            await cog.close_request(interaction)  # type: ignore[attr-defined]


class BankRequests(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def cog_load(self) -> None:
        self.bot.add_view(RequestView(self.bot))  # persistent button survives restarts
        self.refresh.start()

    async def cog_unload(self) -> None:
        self.refresh.cancel()

    def _tracker(self, guild_id: int | None):
        cog = self.bot.get_cog("Clan")
        return cog.tracker_for(guild_id) if cog else None  # type: ignore[attr-defined]

    async def _bank(self, guild_id: int | None) -> dict:
        tracker = self._tracker(guild_id)
        return (await tracker.fetch("clan-bank", {"limit": BANK_LIMIT}) or {}) if tracker else {}

    async def _clanbank_channel(self, guild_id: int | None):
        cfg = await self.bot.db.get_feature(guild_id, "clanbank")
        chan = self.bot.get_channel(cfg.channel_id) if cfg and cfg.channel_id else None
        return chan if isinstance(chan, (discord.TextChannel, discord.ForumChannel)) else None

    async def _fetch(self, cid: int):
        chan = self.bot.get_channel(cid)
        if chan is not None:
            return chan
        try:
            return await self.bot.fetch_channel(cid)
        except discord.HTTPException:
            return None

    @staticmethod
    def _current(items: list[dict], item_key: str, name: str) -> int:
        key, nm = _norm(item_key), _norm(name)
        total = 0
        for i in items or []:
            if (key and _norm(i.get("item_key")) == key) or (not key and nm and _norm(i.get("name")) == nm):
                total += int(i.get("quantity") or 0)
        return total

    @staticmethod
    def _catalog(data: dict) -> dict[str, tuple[str, str]]:
        out: dict[str, tuple[str, str]] = {}
        for e in (data.get("items") or []) + (data.get("log") or []):
            name = e.get("name")
            if name:
                out.setdefault(_norm(name), (str(e.get("item_key") or ""), str(name)))
        return out

    async def _item_ac(self, interaction: discord.Interaction, current: str):
        cat = self._catalog(await self._bank(interaction.guild_id))
        cur = _norm(current)
        names = sorted({n for _, n in cat.values() if cur in _norm(n)})
        return [app_commands.Choice(name=n[:100], value=n[:100]) for n in names[:25]]

    @app_commands.command(name="request", description="Request items from the clan bank")
    @app_commands.describe(item="Item to request", amount="How many you need")
    @app_commands.autocomplete(item=_item_ac)
    async def request(self, interaction: discord.Interaction, item: str,
                      amount: app_commands.Range[int, 1, 2_000_000_000]) -> None:
        await interaction.response.defer(ephemeral=True)
        channel = await self._clanbank_channel(interaction.guild_id)
        if channel is None:
            await interaction.followup.send(
                "Ask an admin to set a clan-bank channel first: `/setchannel clanbank #channel`.", ephemeral=True)
            return
        data = await self._bank(interaction.guild_id)
        item_key, name = self._catalog(data).get(_norm(item), ("", item.strip()))
        current = self._current(data.get("items") or [], item_key, name)
        req = {"id": uuid.uuid4().hex[:12], "item_key": item_key, "name": name,
               "amount": int(amount), "requester_id": interaction.user.id}

        embed = request_embed(req, current)
        title = f"📋 {name} ×{_n(amount)}"[:100]
        view = RequestView(self.bot)
        try:
            if isinstance(channel, discord.ForumChannel):
                created = await channel.create_thread(name=title, embed=embed, view=view)
                thread, msg_id = created.thread, created.message.id
            else:
                thread = await channel.create_thread(name=title, type=discord.ChannelType.public_thread)
                msg_id = (await thread.send(embed=embed, view=view)).id
        except discord.Forbidden:
            await interaction.followup.send("I need permission to create threads/posts in the clan-bank channel.", ephemeral=True)
            return

        req.update(thread_id=thread.id, message_id=msg_id)
        state = await self.bot.db.get_state(REQ_KEY) or {}
        state.setdefault(str(interaction.guild_id), []).append(req)
        await self.bot.db.set_state(REQ_KEY, state)
        await interaction.followup.send(f"📋 Request opened in {thread.mention}.", ephemeral=True)

    async def close_request(self, interaction: discord.Interaction) -> None:
        state = await self.bot.db.get_state(REQ_KEY) or {}
        gid = str(interaction.guild_id)
        req = next((r for r in state.get(gid, []) if r.get("thread_id") == interaction.channel_id), None)
        if req is None:
            await interaction.response.send_message("This request isn't being tracked anymore.", ephemeral=True)
            return
        if interaction.user.id != req["requester_id"] and not interaction.user.guild_permissions.manage_guild:
            await interaction.response.send_message("Only the requester or an admin can close this.", ephemeral=True)
            return
        state[gid] = [r for r in state[gid] if r is not req]
        await self.bot.db.set_state(REQ_KEY, state)
        await interaction.response.send_message("✅ Request closed.", ephemeral=True)
        thread = await self._fetch(req["thread_id"])
        if isinstance(thread, discord.Thread):
            try:
                await thread.delete()
            except discord.HTTPException:
                pass

    @tasks.loop(minutes=5)
    async def refresh(self) -> None:
        state = await self.bot.db.get_state(REQ_KEY) or {}
        changed = False
        for gid, reqs in list(state.items()):
            items = (await self._bank(int(gid))).get("items") or []
            for req in list(reqs):
                thread = await self._fetch(req["thread_id"])
                if not isinstance(thread, discord.Thread):
                    reqs.remove(req)
                    changed = True
                    continue
                try:
                    msg = await thread.fetch_message(req["message_id"])
                    await msg.edit(embed=request_embed(req, self._current(items, req.get("item_key", ""), req["name"])))
                except discord.HTTPException:
                    pass
        if changed:
            await self.bot.db.set_state(REQ_KEY, state)

    @refresh.before_loop
    async def _before(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(BankRequests(bot))
