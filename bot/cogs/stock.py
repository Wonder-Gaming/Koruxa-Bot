"""Experimental: clan bank stock-target board + target management.

Officers set targets with /stock-set; /stock compares them to live bank
quantities. Registers ONLY in DEMO_GUILD_ID. Targets live in bot_state
"stock_targets" as {guild_id: [{item_key, name, target, category}]}.

Each target belongs to a category (default DEFAULT_CATEGORY, e.g. "Daily
Firestoking", "Institute Prep", ...), set via /stock-set's or
/stock-set-batch's category:. In a forum-channel board, each category gets
its own thread listing all its items' status, instead of one thread per item.
"""

from __future__ import annotations

import logging
import re

import discord
from discord import app_commands
from discord.ext import commands, tasks

from .. import access
from ..stock import _norm, build_rows_from_targets, demo_rows, resolve_item
from ..wiki_cache import WikiCache

log = logging.getLogger(__name__)

BANK_LIMIT = 2000  # share the cached clan-bank response with potions/loans
STATE_KEY = "stock_targets"
MEMBERS_KEY = "stock_members"  # {guild: count} — default character count for per-character targets
BOARD_KEY = "stock_board"  # {guild: {channel_id, message_id?, posts: {category_key: {thread_id, message_id}}}}
MAX_BATCH_LINES = 25
DEFAULT_CATEGORY = "General"

# /stock-set-batch lines, same keyword syntax /stock-set itself uses (an optional
# leading "/stock-set" lets people paste whole command lines straight off a
# previous reply or message, as-is).
_BATCH_PREFIX = re.compile(r"^/?stock-set\s+", re.IGNORECASE)
_BATCH_LINE = re.compile(
    r"item\s*:\s*(?P<item>.+?)\s+target\s*:\s*(?P<target>[\d,]+)"
    r"(?:\s+characters\s*:\s*(?P<characters>[\d,]+))?"
    r"(?:\s+category\s*:\s*(?P<category>.+?))?\s*$",
    re.IGNORECASE,
)


def _n(value: int) -> str:
    return f"{int(value):,}"


def _row_field(r) -> dict:
    """Matches the reference bot's stockRowField."""
    capped = min(100.0, max(0.0, r.percent))
    tgt = f"{_n(r.target)} ({r.breakdown})" if r.breakdown else _n(r.target)
    details = [f"**{_n(r.current)} / {tgt}** ({capped:.1f}%)"]
    if r.needed > 0:
        details.append(f"Need **{_n(r.needed)} more**")
    elif r.over > 0:
        details.append(f"✅ **{_n(r.over)} over**")
    else:
        details.append("✅ Target met")
    return {"name": f"{r.status[0]} {discord.utils.escape_markdown(r.name)}"[:256],
            "value": "\n".join(details)[:1024], "inline": False}


def build_stock_embed(rows, clan_name: str, is_demo: bool = False) -> discord.Embed:
    embed = discord.Embed(title=f"{clan_name} — General Stock")
    if not rows:
        embed.description = "No stock targets set yet. Add one with `/stock-set`."
    for r in rows[:20]:
        embed.add_field(**_row_field(r))
    if is_demo:
        embed.set_footer(text="Demo data — link a clan with /link-clan for live figures")
    return embed


def category_embed(category: str, rows, clan_name: str) -> discord.Embed:
    """A category's items in one forum post, replacing the old one-thread-per-item layout."""
    embed = discord.Embed(title=f"📁 {category}", colour=discord.Colour.blurple())
    if not rows:
        embed.description = "No stock targets in this category right now."
    for r in rows[:20]:
        embed.add_field(**_row_field(r))
    embed.set_footer(text=f"{clan_name} · updates ~every 10 min")
    return embed


class Stock(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        # Read-only lookups against the shared wiki_items cache so any real game
        # item can be targeted, even one the bank has never held (e.g. Worldtree Log).
        self.wiki = WikiCache(bot.db)

    async def cog_load(self) -> None:
        self.refresh.start()

    async def cog_unload(self) -> None:
        self.refresh.cancel()

    # ---- persistent board ----
    async def _stock_channel(self, guild_id: int | None):
        cfg = await self.bot.db.get_feature(guild_id, "stock")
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

    async def _publish_board(self, guild_id: int, channel) -> None:
        targets = await self._targets(guild_id)
        data = await self._bank_data(guild_id)
        rows = build_rows_from_targets(targets, data.get("items") or [])
        cat_of = {_norm(t.get("name")): str(t.get("category") or DEFAULT_CATEGORY) for t in targets}
        clan = self.bot.clan_tag(guild_id) or "Your clan"  # type: ignore[attr-defined]
        state = await self.bot.db.get_state(BOARD_KEY) or {}
        gstate = state.setdefault(str(guild_id), {})
        gstate["channel_id"] = channel.id

        if isinstance(channel, discord.ForumChannel):
            posts = gstate.setdefault("posts", {})
            by_category: dict[str, list] = {}
            for r in rows:
                by_category.setdefault(cat_of.get(_norm(r.name), DEFAULT_CATEGORY), []).append(r)
            seen = set()
            for category, cat_rows in by_category.items():
                ckey = _norm(category)
                seen.add(ckey)
                title = f"📁 {category}"[:100]
                embed = category_embed(category, cat_rows, clan)
                info = posts.get(ckey)
                thread = await self._fetch(info["thread_id"]) if info else None
                if isinstance(thread, discord.Thread):
                    if thread.archived:
                        await thread.edit(archived=False)
                    try:
                        msg = await thread.fetch_message(info["message_id"])
                        await msg.edit(embed=embed)
                        continue
                    except discord.HTTPException:
                        pass
                created = await channel.create_thread(name=title, embed=embed)
                posts[ckey] = {"thread_id": created.thread.id, "message_id": created.message.id}
            for ckey in [k for k in posts if k not in seen]:  # categories with no targets left
                info = posts.pop(ckey)
                thread = await self._fetch(info["thread_id"])
                if isinstance(thread, discord.Thread):
                    try:
                        await thread.delete()
                    except discord.HTTPException:
                        pass
        else:
            embed = build_stock_embed(rows, clan)
            mid = gstate.get("message_id")
            if mid:
                try:
                    await (await channel.fetch_message(mid)).edit(embed=embed)
                    await self.bot.db.set_state(BOARD_KEY, state)
                    return
                except discord.HTTPException:
                    pass
            gstate["message_id"] = (await channel.send(embed=embed)).id
        await self.bot.db.set_state(BOARD_KEY, state)

    async def _refresh_board(self, guild_id: int) -> None:
        channel = await self._stock_channel(guild_id)
        if channel is not None:
            try:
                await self._publish_board(guild_id, channel)
            except discord.HTTPException as e:
                log.warning("stock board refresh failed for guild %s: %s", guild_id, e)

    @tasks.loop(minutes=10)
    async def refresh(self) -> None:
        state = await self.bot.db.get_state(BOARD_KEY) or {}
        for gid in list(state):
            await self._refresh_board(int(gid))

    @refresh.before_loop
    async def _before(self) -> None:
        await self.bot.wait_until_ready()

    def _tracker(self, guild_id: int | None):
        cog = self.bot.get_cog("Clan")
        return cog.tracker_for(guild_id) if cog else None  # type: ignore[attr-defined]

    async def _bank_data(self, guild_id: int | None) -> dict:
        tracker = self._tracker(guild_id)
        if tracker is None:
            return {}
        return await tracker.fetch("clan-bank", {"limit": BANK_LIMIT}) or {}

    async def _bank_items(self, guild_id: int | None) -> list[dict]:
        return (await self._bank_data(guild_id)).get("items") or []

    @staticmethod
    def _catalog(data: dict) -> list[dict]:
        """Distinct (item_key, name) from current items AND the log, so items that
        are temporarily out of stock can still be targeted."""
        seen: dict[str, dict] = {}
        for e in (data.get("items") or []) + (data.get("log") or []):
            key = str(e.get("item_key") or "")
            name = e.get("name")
            if name and key and key not in seen:
                seen[key] = {"item_key": key, "name": str(name)}
        return list(seen.values())

    async def _targets(self, guild_id: int | None) -> list[dict]:
        return (await self.bot.db.get_state(STATE_KEY) or {}).get(str(guild_id), [])

    async def _save_targets(self, guild_id: int | None, targets: list[dict]) -> None:
        state = await self.bot.db.get_state(STATE_KEY) or {}
        state[str(guild_id)] = targets
        await self.bot.db.set_state(STATE_KEY, state)

    async def _members(self, guild_id: int | None) -> int:
        """The guild's default character count for per-character targets (≥1)."""
        count = int((await self.bot.db.get_state(MEMBERS_KEY) or {}).get(str(guild_id), 0))
        return max(1, count)

    async def _set_members(self, guild_id: int | None, count: int) -> None:
        state = await self.bot.db.get_state(MEMBERS_KEY) or {}
        state[str(guild_id)] = int(count)
        await self.bot.db.set_state(MEMBERS_KEY, state)

    @staticmethod
    def _is_admin(interaction: discord.Interaction) -> bool:
        return interaction.guild is not None and interaction.user.guild_permissions.manage_guild

    # ---- autocomplete ----
    async def _bank_item_ac(self, interaction: discord.Interaction, current: str):
        catalog = self._catalog(await self._bank_data(interaction.guild_id))
        cur = _norm(current)
        # Bank items first (what's actually in stock / has moved), then any other
        # real game item from the wiki cache so never-banked items are targetable.
        names: list[str] = sorted({c["name"] for c in catalog if cur in _norm(c["name"])})
        seen = {_norm(n) for n in names}
        if cur:
            try:
                for hit in await self.wiki.search(current, limit=25):
                    name = str(hit.get("name") or "")
                    if name and _norm(name) not in seen:
                        seen.add(_norm(name))
                        names.append(name)
            except Exception as e:  # cache miss / empty cache must never break autocomplete
                log.debug("stock autocomplete wiki lookup failed: %s", e)
        return [app_commands.Choice(name=n[:100], value=n[:100]) for n in names[:25]]

    async def _target_ac(self, interaction: discord.Interaction, current: str):
        targets = await self._targets(interaction.guild_id)
        cur = _norm(current)
        names = [t.get("name") for t in targets if cur in _norm(t.get("name"))]
        return [app_commands.Choice(name=n[:100], value=n[:100]) for n in names[:25]]

    async def _category_ac(self, interaction: discord.Interaction, current: str):
        targets = await self._targets(interaction.guild_id)
        cur = _norm(current)
        cats = sorted({t.get("category") or DEFAULT_CATEGORY for t in targets}, key=_norm)
        names = [c for c in cats if cur in _norm(c)]
        return [app_commands.Choice(name=n[:100], value=n[:100]) for n in names[:25]]

    # ---- commands ----
    @app_commands.command(name="stock", description="Clan bank stock-target board")
    async def stock(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        clan = self.bot.clan_tag(interaction.guild_id) or "Your clan"  # type: ignore[attr-defined]
        tracker = self._tracker(interaction.guild_id)
        if tracker is None:
            await interaction.followup.send(embed=build_stock_embed(demo_rows(), f"{clan} (demo)", is_demo=True))
            return
        targets = await self._targets(interaction.guild_id)
        items = await self._bank_items(interaction.guild_id)
        rows = build_rows_from_targets(targets, items)
        await interaction.followup.send(embed=build_stock_embed(rows, clan))

    async def _resolve_and_set(self, guild_id: int | None, item: str, target: int,
                               characters: int | None, category: str | None = None) -> tuple[bool, str]:
        """Resolves `item` (bank catalog, then wiki cache, then the typed name as a
        last resort) and stores its stock target. Shared by /stock-set and
        /stock-set-batch. Returns (ok, message) — the message is a ready-to-send
        success detail, or an error to surface for just that one item.

        category omitted → keeps the item's current category if it already had
        one, else DEFAULT_CATEGORY; given explicitly → moves it there."""
        catalog = self._catalog(await self._bank_data(guild_id))
        match, candidates = resolve_item(catalog, item)
        if match:
            item_key, name = str(match.get("item_key") or ""), str(match.get("name") or item)
        elif len(candidates) > 1:
            names = ", ".join(c.get("name") for c in candidates[:8])
            return False, f"Several items match **{item}** — be more specific: {names}"
        else:
            # Not in the bank now — resolve against the wiki item cache so a real
            # game item (e.g. Worldtree Log) gets its canonical key and its live
            # quantity matches once it's deposited, instead of a loose name.
            wiki_hits: list[dict] = []
            try:
                wiki_hits = await self.wiki.search(item, limit=25)
            except Exception as e:
                log.debug("stock-set wiki lookup failed: %s", e)
            wmatch, wcandidates = resolve_item(wiki_hits, item)
            if wmatch:
                item_key, name = str(wmatch.get("item_key") or ""), str(wmatch.get("name") or item)
            elif len(wcandidates) > 1:
                names = ", ".join(c.get("name") for c in wcandidates[:8])
                return False, f"Several items match **{item}** — be more specific: {names}"
            else:
                item_key, name = "", item.strip()  # unknown item; track by the typed name

        # characters omitted → follow the guild-wide count from /stock-members (so it
        # rescales when that changes); given explicitly → fixed for this item.
        follow = characters is None
        count = await self._members(guild_id) if follow else int(characters)
        per = int(target)
        effective = per * count

        existing_targets = await self._targets(guild_id)
        prior = next((t for t in existing_targets
                      if (item_key and _norm(t.get("item_key")) == _norm(item_key))
                      or (not item_key and _norm(t.get("name")) == _norm(name))), None)
        cat = (category or "").strip() or (prior.get("category") if prior else "") or DEFAULT_CATEGORY

        targets = [t for t in existing_targets
                   if not ((item_key and _norm(t.get("item_key")) == _norm(item_key))
                           or (not item_key and _norm(t.get("name")) == _norm(name)))]
        targets.append({"item_key": item_key, "name": name, "target": effective,
                        "per_character": per, "characters": count, "follow_members": follow,
                        "category": cat})
        await self._save_targets(guild_id, targets)
        if count > 1:
            suffix = " (follows /stock-members)" if follow else ""
            detail = f"**{_n(per)} × {_n(count)} = {_n(effective)}**{suffix}"
        else:
            detail = f"**{_n(effective)}**"
        return True, f"Target set: **{name}** ({cat}) → keep {detail} stocked."

    @app_commands.command(name="stock-set", description="Set a clan bank stock target (admins)")
    @app_commands.describe(
        item="Bank item name",
        target="Quantity to keep stocked (per character when 'characters' is set)",
        characters="Multiply the target by this many characters (default: /stock-members count, else 1)",
        category="Group under this category (default: its current one, else General)",
    )
    @app_commands.autocomplete(item=_bank_item_ac, category=_category_ac)
    async def stock_set(self, interaction: discord.Interaction, item: str,
                        target: app_commands.Range[int, 1, 2_000_000_000],
                        characters: app_commands.Range[int, 1, 100_000] | None = None,
                        category: str | None = None) -> None:
        if not await access.can_use(self.bot, interaction, "bank"):
            await access.deny(interaction, "bank")
            return
        await interaction.response.defer(ephemeral=True)
        ok, message = await self._resolve_and_set(interaction.guild_id, item, int(target),
                                                  int(characters) if characters is not None else None, category)
        if ok:
            await self._refresh_board(interaction.guild_id)
        await interaction.followup.send(f"📦 {message}", ephemeral=True)

    @app_commands.command(name="stock-set-batch",
                          description="Set several clan bank stock targets at once, one per line (admins)")
    @app_commands.describe(lines="One per line: item:<name> target:<amount> [characters:<n>] [category:<name>]")
    async def stock_set_batch(self, interaction: discord.Interaction, lines: str) -> None:
        if not await access.can_use(self.bot, interaction, "bank"):
            await access.deny(interaction, "bank")
            return
        await interaction.response.defer(ephemeral=True)
        raw_lines = [ln.strip() for ln in lines.splitlines() if ln.strip()]
        if not raw_lines:
            await interaction.followup.send("Paste one target per line, e.g. `item:Aetherite Rune target:200000 "
                                            "characters:15 category:Institute`.", ephemeral=True)
            return
        if len(raw_lines) > MAX_BATCH_LINES:
            await interaction.followup.send(
                f"That's {len(raw_lines)} lines — split it into batches of {MAX_BATCH_LINES} or fewer.",
                ephemeral=True)
            return
        results: list[str] = []
        changed = False
        for raw in raw_lines:
            line = _BATCH_PREFIX.sub("", raw)
            m = _BATCH_LINE.match(line)
            if not m:
                results.append(f"❓ Couldn't parse `{raw[:80]}` — expected `item:<name> target:<amount> "
                               "[characters:<n>] [category:<name>]`")
                continue
            target = int(m["target"].replace(",", ""))
            characters = int(m["characters"].replace(",", "")) if m["characters"] else None
            category = m["category"].strip() if m["category"] else None
            if not (1 <= target <= 2_000_000_000):
                results.append(f"❓ Target out of range (1–2,000,000,000): `{raw[:80]}`")
                continue
            if characters is not None and not (1 <= characters <= 100_000):
                results.append(f"❓ Characters out of range (1–100,000): `{raw[:80]}`")
                continue
            ok, message = await self._resolve_and_set(interaction.guild_id, m["item"].strip(), target,
                                                       characters, category)
            results.append(("✅ " if ok else "⚠️ ") + message)
            changed = changed or ok
        if changed:
            await self._refresh_board(interaction.guild_id)
        body = "\n".join(results)[:1900]
        await interaction.followup.send(f"📦 Batch stock-set — {len(raw_lines)} line(s):\n{body}", ephemeral=True)

    @app_commands.command(name="stock-members",
                          description="Set how many characters per-character stock targets scale for (admins)")
    @app_commands.describe(count="Number of characters/people to multiply per-character targets by")
    async def stock_members(self, interaction: discord.Interaction,
                            count: app_commands.Range[int, 1, 100_000]) -> None:
        if not await access.can_use(self.bot, interaction, "bank"):
            await access.deny(interaction, "bank")
            return
        await interaction.response.defer(ephemeral=True)
        await self._set_members(interaction.guild_id, int(count))
        targets = await self._targets(interaction.guild_id)
        rescaled = 0
        for t in targets:
            if t.get("follow_members"):
                per = int(t.get("per_character") or t.get("target") or 1)
                t["per_character"] = per
                t["characters"] = int(count)
                t["target"] = per * int(count)
                rescaled += 1
        if rescaled:
            await self._save_targets(interaction.guild_id, targets)
        await self._refresh_board(interaction.guild_id)
        note = f" Rescaled **{rescaled}** per-character target(s)." if rescaled else ""
        await interaction.followup.send(
            f"👥 Stock targets now scale for **{_n(count)}** character(s).{note}", ephemeral=True)

    @app_commands.command(name="stock-remove", description="Remove a clan bank stock target (admins)")
    @app_commands.describe(item="Target to remove")
    @app_commands.autocomplete(item=_target_ac)
    async def stock_remove(self, interaction: discord.Interaction, item: str) -> None:
        if not await access.can_use(self.bot, interaction, "bank"):
            await access.deny(interaction, "bank")
            return
        await interaction.response.defer(ephemeral=True)
        needle = _norm(item)
        targets = await self._targets(interaction.guild_id)
        kept = [t for t in targets if _norm(t.get("name")) != needle and _norm(t.get("item_key")) != needle]
        if len(kept) == len(targets):
            await interaction.followup.send(f"No stock target matching **{item}**.", ephemeral=True)
            return
        await self._save_targets(interaction.guild_id, kept)
        await self._refresh_board(interaction.guild_id)
        await interaction.followup.send(f"Removed stock target **{item}**.", ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Stock(bot))
