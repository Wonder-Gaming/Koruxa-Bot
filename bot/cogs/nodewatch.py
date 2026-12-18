"""Personal node-event watch.

Koruxa's world node-spawn pings (Thieving Surge, Monster Surge, Potent Brew, ...)
come from a third-party announcement channel, not this bot — the API has no
node/event endpoint (see koruxa-discord-bot memory). An admin follows that
channel into one on a server this bot is in and points /nodewatch-channel at
it; members then add their own watch terms with /nodewatch-add and get
pinged (by @mention, as a reply under the original ping in that same
channel — not the broad role ping everyone else gets) only for the node
types/names/skills they chose. Everyone whose watch matches a given event is
mentioned together in one reply, not one message each; it self-deletes after
NOTIFY_TTL so the channel doesn't fill up with old pings. /nodewatch-add
autocompletes from two
sources: bot/node_catalog.py's static wiki-crawled catalogue (every skill's
targets + resource targets, every monster — seeded immediately, not item-only
like the regular wiki cache) and events actually seen live (freshest first).
A live event whose name isn't in the static catalogue gets DMed to whoever
ran /nodewatch-channel, so they can check whether it's new content, a
mislabelled skill, or something else worth a look.

/nodewatch-tier watches a whole skill at or above a level (e.g. Thieving
>=60), using the catalogue's per-node levels, instead of adding every
higher-tier node name one at a time with /nodewatch-add.

/nodewatch-auto watches a skill's *current* best node instead of a level you
pick: it reads the player's live level in that skill from the Player API
(needs /link) each time an event comes in, works out the highest node the
catalogue says they can train at, and only pings for that one — so as they
level up, the watch follows automatically without ever being re-run. Add one
per skill they're actively training; drop it from /nodewatch-remove like any
other watch once they move on.

/nodewatch-auto-focus does the same thing but for *all* the skills the member
already marked with /focus (bot/cogs/skillfocus.py's per-clan focus board),
instead of one fixed skill — so changing their focus list there changes what
they get pinged for here too, with nothing to keep in sync by hand.
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands, tasks

from .. import access, node_catalog
from ..api import KoruxaError
from ..crypto import TokenDecryptError
from ..skills import SKILL_SOURCE

log = logging.getLogger(__name__)

CHANNELS_KEY = "node_watch_channels"  # {guild_id: {channel_id, set_by}}
WATCHES_KEY = "node_watches"          # {discord_id: [{kind, label, ...}, ...]}
SEEN_KEY = "node_seen"                # {"type|name|skill": {type,name,skill,seen_at}} — for autocomplete
NOTIFY_GC_KEY = "node_notify_gc"      # [{channel_id, msg_id, delete_at}] — pings to clean up
MAX_WATCHES = 25
MAX_SEEN = 300
NOTIFY_TTL = 3600  # a match ping self-deletes after an hour

# "⚡ **Thieving Surge** — **Lumberyard** (Thieving) has appeared!"
_EVENT_RE = re.compile(
    r"\*\*(?P<type>[^*]+)\*\*\s*[—-]\s*\*\*(?P<name>[^*]+)\*\*\s*\((?P<skill>[^)]+)\)\s*has appeared",
    re.IGNORECASE,
)


def parse_node_event(content: str) -> dict[str, str] | None:
    m = _EVENT_RE.search(content or "")
    if not m:
        return None
    return {"type": m["type"].strip(), "name": m["name"].strip(), "skill": m["skill"].strip()}


def text_matches(query: str, event: dict[str, str]) -> bool:
    q = query.strip().casefold()
    if not q:
        return False
    haystack = f"{event['type']} {event['name']} {event['skill']}".casefold()
    return q in haystack


def watch_matches(watch: dict, event: dict[str, str], catalog: dict[str, list[dict]]) -> bool:
    """Matches the kinds that need no live data (not "auto" — see
    NodeWatch._matches_any, which needs a Player API call for that one)."""
    if watch["kind"] == "tier":
        if event["skill"].casefold() != watch["skill"].casefold():
            return False
        level = node_catalog.level_of(catalog, watch["skill"], event["name"])
        return level is not None and level >= watch["min_level"]
    return text_matches(watch["query"], event)


def player_skill_level(me: dict[str, Any], skill: str) -> int | None:
    """A linked character's current level in a catalogue skill, from /me.
    Combat isn't in the skills list (it's derived from attack/strength/...),
    and Alchemy's level is reported under Magic (see SKILL_SOURCE)."""
    key = skill.strip().casefold()
    if key == "combat":
        level = me.get("combat_level")
        return int(level) if isinstance(level, (int, float)) else None
    key = SKILL_SOURCE.get(key, key)
    for row in me.get("skills") or []:
        if isinstance(row, dict) and str(row.get("skill_key", "")).casefold() == key:
            level = row.get("level")
            return int(level) if isinstance(level, (int, float)) else None
    return None


class NodeWatch(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.syncing = False

    async def cog_load(self) -> None:
        if not await node_catalog.get(self.bot.db):
            log.info("node catalogue empty — starting initial crawl in the background")
            self.bot.loop.create_task(self._run_catalog_sync())
        self.gc_notify.start()

    async def cog_unload(self) -> None:
        self.gc_notify.cancel()

    @tasks.loop(minutes=2)
    async def gc_notify(self) -> None:
        entries = await self.bot.db.get_state(NOTIFY_GC_KEY) or []
        if not entries:
            return
        now = time.time()
        due, keep = [e for e in entries if e["delete_at"] <= now], [e for e in entries if e["delete_at"] > now]
        for e in due:
            channel = self.bot.get_channel(e["channel_id"]) or await self._fetch_channel(e["channel_id"])
            if channel is None:
                continue
            try:
                msg = channel.get_partial_message(e["msg_id"])
                await msg.delete()
            except discord.NotFound:
                pass
            except discord.HTTPException as err:
                log.warning("Couldn't delete node watch ping %s: %s", e["msg_id"], err)
                keep.append(e)  # retry next sweep
        if due:
            await self.bot.db.set_state(NOTIFY_GC_KEY, keep)

    @gc_notify.before_loop
    async def _before_gc(self) -> None:
        await self.bot.wait_until_ready()

    async def _fetch_channel(self, channel_id: int):
        try:
            return await self.bot.fetch_channel(channel_id)
        except discord.HTTPException:
            return None

    async def _channels(self) -> dict[str, dict]:
        raw = await self.bot.db.get_state(CHANNELS_KEY) or {}
        # Back-compat: earlier versions stored a bare channel id per guild.
        return {g: (v if isinstance(v, dict) else {"channel_id": v, "set_by": None}) for g, v in raw.items()}

    async def _watches(self) -> dict[str, list[dict]]:
        raw = await self.bot.db.get_state(WATCHES_KEY) or {}
        # Back-compat: earlier versions stored bare query strings per user.
        return {u: [(w if isinstance(w, dict) else {"kind": "text", "query": w, "label": w}) for w in lst]
                for u, lst in raw.items()}

    async def _seen(self) -> dict[str, dict]:
        return await self.bot.db.get_state(SEEN_KEY) or {}

    async def _remember(self, event: dict[str, str]) -> None:
        """Record a real node event so /nodewatch-add can autocomplete from events
        actually seen, since the wiki cache only has items (no monsters/locations)."""
        seen = await self._seen()
        key = f"{event['type']}|{event['name']}|{event['skill']}".casefold()
        seen[key] = {**event, "seen_at": time.time()}
        if len(seen) > MAX_SEEN:
            oldest = sorted(seen, key=lambda k: seen[k]["seen_at"])[: len(seen) - MAX_SEEN]
            for k in oldest:
                seen.pop(k, None)
        await self.bot.db.set_state(SEEN_KEY, seen)

    # ---- admin: pick the source channel ----

    @app_commands.command(name="nodewatch-channel",
                           description="Set the channel node-event pings are crossposted into (admin)")
    @app_commands.describe(channel="Channel receiving the followed node-event announcements (leave empty to turn off)")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    async def nodewatch_channel(self, interaction: discord.Interaction,
                                 channel: discord.TextChannel | None = None) -> None:
        guild = interaction.guild
        assert guild is not None
        channels = await self._channels()
        if channel is None:
            channels.pop(str(guild.id), None)
            await self.bot.db.set_state(CHANNELS_KEY, channels)
            await interaction.response.send_message("Node-event watching turned off for this server.", ephemeral=True)
            return
        channels[str(guild.id)] = {"channel_id": channel.id, "set_by": interaction.user.id}
        await self.bot.db.set_state(CHANNELS_KEY, channels)
        await interaction.response.send_message(
            f"Watching {channel.mention} for node-event pings. Members can run **/nodewatch-add**, "
            "**/nodewatch-tier** or **/nodewatch-auto** to get @mentioned right here for only the node types, "
            "names, skills or levels they choose.", ephemeral=True)

    async def _run_catalog_sync(self) -> dict:
        if self.syncing:
            return {"skipped": 1}
        self.syncing = True
        try:
            return await node_catalog.sync(self.bot.db)
        finally:
            self.syncing = False

    @app_commands.command(name="nodewatch-catalog-sync",
                           description="Crawl the wiki for every skill's targets + monsters, for autocomplete (admins)")
    async def nodewatch_catalog_sync(self, interaction: discord.Interaction) -> None:
        if not await access.can_use(self.bot, interaction, "wiki"):
            await access.deny(interaction, "wiki")
            return
        if self.syncing:
            await interaction.response.send_message("⏳ A catalogue crawl is already running.", ephemeral=True)
            return
        catalog = await node_catalog.get(self.bot.db)
        cached = sum(len(v) for v in catalog.values())
        await interaction.response.send_message(
            f"🔎 Starting a node catalogue crawl (~230 pages, a few minutes). {cached} names cached now.",
            ephemeral=True)
        self.bot.loop.create_task(self._run_catalog_sync())

    # ---- personal watch list ----

    async def _autocomplete_candidates(self) -> dict[str, tuple[str, str, float]]:
        """value.casefold() -> (value, display, rank). The static catalogue is seeded
        at rank 0 (lowest priority); live-seen events override it with their real
        seen_at timestamp, so freshly observed events always sort first."""
        candidates: dict[str, tuple[str, str, float]] = {}
        catalog = await node_catalog.get(self.bot.db)
        for skill, rows in catalog.items():
            candidates.setdefault(skill.casefold(), (skill, f"{skill} (skill)", 0.0))
            for row in rows:
                dedupe_key = row["name"].casefold()
                if dedupe_key not in candidates:
                    candidates[dedupe_key] = (row["name"], f"{row['name']} ({skill})", 0.0)
        seen = await self._seen()
        for row in seen.values():
            for kind, value in (("type", row["type"]), ("name", row["name"]), ("skill", row["skill"])):
                dedupe_key = value.casefold()
                prior = candidates.get(dedupe_key)
                if prior is None or row["seen_at"] > prior[2]:
                    candidates[dedupe_key] = (value, f"{value} ({kind})", row["seen_at"])
        return candidates

    async def _seen_ac(self, interaction: discord.Interaction, current: str):
        candidates = await self._autocomplete_candidates()
        cur = current.casefold()
        matches = [c for c in candidates.values() if cur in c[0].casefold()]
        matches.sort(key=lambda c: -c[2])
        return [app_commands.Choice(name=display[:100], value=value[:100]) for value, display, _ in matches[:25]]

    async def _add_watch(self, interaction: discord.Interaction, watch: dict) -> bool:
        """Appends `watch` (must carry a "label") to the user's list. Returns False
        (and replies) if it's a duplicate or the list is full."""
        watches = await self._watches()
        mine = watches.setdefault(str(interaction.user.id), [])
        if any(w["label"].casefold() == watch["label"].casefold() for w in mine):
            await interaction.response.send_message(f"Already watching **{watch['label']}**.", ephemeral=True)
            return False
        if len(mine) >= MAX_WATCHES:
            await interaction.response.send_message(
                f"You can only watch up to {MAX_WATCHES} — remove one first with **/nodewatch-remove**.",
                ephemeral=True)
            return False
        mine.append(watch)
        await self.bot.db.set_state(WATCHES_KEY, watches)
        return True

    @app_commands.command(name="nodewatch-add", description="Get pinged when a node matching this appears")
    @app_commands.describe(query="Text to match against the node type, name or skill (e.g. 'dragon', 'herblore', 'potent brew')")
    @app_commands.autocomplete(query=_seen_ac)
    async def nodewatch_add(self, interaction: discord.Interaction, query: str) -> None:
        query = query.strip()
        if not query:
            await interaction.response.send_message("Give me something to match on.", ephemeral=True)
            return
        if await self._add_watch(interaction, {"kind": "text", "query": query, "label": query}):
            await interaction.response.send_message(
                f"🔔 Watching for node events matching **{query}** — I'll @mention you in the node channel.",
                ephemeral=True)

    async def _skill_ac(self, interaction: discord.Interaction, current: str):
        catalog = await node_catalog.get(self.bot.db)
        cur = current.casefold()
        return [app_commands.Choice(name=s, value=s) for s in sorted(catalog) if cur in s.casefold()][:25]

    @app_commands.command(name="nodewatch-tier",
                           description="Get pinged for any node in a skill at or above a level, without listing them one by one")
    @app_commands.describe(skill="Which skill (e.g. Thieving, Mining, Combat)",
                            min_level="Minimum node/monster level to ping for")
    @app_commands.autocomplete(skill=_skill_ac)
    async def nodewatch_tier(self, interaction: discord.Interaction, skill: str,
                              min_level: app_commands.Range[int, 1, 200]) -> None:
        catalog = await node_catalog.get(self.bot.db)
        match = next((s for s in catalog if s.casefold() == skill.strip().casefold()), None)
        if match is None:
            known = ", ".join(sorted(catalog)) if catalog else "none cached yet — try **/nodewatch-catalog-sync**"
            await interaction.response.send_message(f"Unknown skill **{skill}**. Known skills: {known}", ephemeral=True)
            return
        label = f"{match} ≥{min_level}"
        if await self._add_watch(interaction, {"kind": "tier", "skill": match, "min_level": min_level, "label": label}):
            await interaction.response.send_message(
                f"🔔 Watching for **{match}** nodes level **{min_level}+** — I'll @mention you in the node channel.",
                ephemeral=True)

    @app_commands.command(name="nodewatch-auto",
                           description="Get pinged for the highest node you can train in a skill — follows your level automatically")
    @app_commands.describe(skill="Which skill to auto-track (e.g. Thieving, Mining, Combat)")
    @app_commands.autocomplete(skill=_skill_ac)
    async def nodewatch_auto(self, interaction: discord.Interaction, skill: str) -> None:
        if not await self.bot.db.user_links(interaction.user.id):
            await interaction.response.send_message(
                "You need a linked Koruxa account for this one — use **/link** first so I can check your skill "
                "level each time an event comes in.", ephemeral=True)
            return
        catalog = await node_catalog.get(self.bot.db)
        match = next((s for s in catalog if s.casefold() == skill.strip().casefold()), None)
        if match is None:
            known = ", ".join(sorted(catalog)) if catalog else "none cached yet — try **/nodewatch-catalog-sync**"
            await interaction.response.send_message(f"Unknown skill **{skill}**. Known skills: {known}", ephemeral=True)
            return
        label = f"{match} (auto)"
        if await self._add_watch(interaction, {"kind": "auto", "skill": match, "label": label}):
            await interaction.response.send_message(
                f"🔔 Watching for the highest **{match}** node you can currently train at — this follows your "
                "level automatically, no need to update it as you progress.", ephemeral=True)

    @app_commands.command(name="nodewatch-auto-focus",
                           description="Get pinged for the highest node in every skill you've set with /focus")
    async def nodewatch_auto_focus(self, interaction: discord.Interaction) -> None:
        if not await self.bot.db.user_links(interaction.user.id):
            await interaction.response.send_message(
                "You need a linked Koruxa account for this one — use **/link** first so I can check your skill "
                "levels each time an event comes in.", ephemeral=True)
            return
        if self.bot.get_cog("SkillFocus") is None:
            await interaction.response.send_message("The focus board isn't available right now.", ephemeral=True)
            return
        label = "My focus skills (auto)"
        if await self._add_watch(interaction, {"kind": "auto_focus", "label": label}):
            await interaction.response.send_message(
                "🔔 Watching for the highest node in every skill you've set with **/focus** — add, drop or swap "
                "skills there and this follows along automatically.", ephemeral=True)

    async def _watch_ac(self, interaction: discord.Interaction, current: str):
        watches = await self._watches()
        mine = watches.get(str(interaction.user.id), [])
        cur = current.casefold()
        return [app_commands.Choice(name=w["label"][:100], value=w["label"][:100])
                for w in mine if cur in w["label"].casefold()][:25]

    @app_commands.command(name="nodewatch-remove", description="Stop watching for a node match")
    @app_commands.describe(query="Which watch to remove")
    @app_commands.autocomplete(query=_watch_ac)
    async def nodewatch_remove(self, interaction: discord.Interaction, query: str) -> None:
        watches = await self._watches()
        mine = watches.get(str(interaction.user.id), [])
        before = len(mine)
        mine[:] = [w for w in mine if w["label"].casefold() != query.casefold()]
        if len(mine) == before:
            await interaction.response.send_message(f"You weren't watching **{query}**.", ephemeral=True)
            return
        if mine:
            watches[str(interaction.user.id)] = mine
        else:
            watches.pop(str(interaction.user.id), None)
        await self.bot.db.set_state(WATCHES_KEY, watches)
        await interaction.response.send_message(f"Removed **{query}**.", ephemeral=True)

    @app_commands.command(name="nodewatch-list", description="Show what node events you're watching for")
    async def nodewatch_list(self, interaction: discord.Interaction) -> None:
        watches = await self._watches()
        mine = watches.get(str(interaction.user.id), [])
        if not mine:
            await interaction.response.send_message(
                "You're not watching for anything yet — add one with **/nodewatch-add**, **/nodewatch-tier** or "
                "**/nodewatch-auto**.",
                ephemeral=True)
            return
        lines = "\n".join(f"• {w['label']}" for w in mine)
        await interaction.response.send_message(f"🔔 Watching for:\n{lines}", ephemeral=True)

    # ---- the watcher ----

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.guild is None or (self.bot.user and message.author.id == self.bot.user.id):
            return
        channels = await self._channels()
        cfg = channels.get(str(message.guild.id))
        if not cfg or cfg.get("channel_id") != message.channel.id:
            return
        event = parse_node_event(message.content)
        if event is None:
            return
        await self._remember(event)
        catalog = await node_catalog.get(self.bot.db)
        watches = await self._watches()
        matched = []
        for discord_id, mine in watches.items():
            if await self._matches_any(int(discord_id), mine, event, catalog, message.guild.id):
                matched.append(int(discord_id))
        if matched:
            await self._notify_channel(message, matched, event)
        if cfg.get("set_by") and not self._in_catalog(event, catalog):
            await self._flag_unknown(cfg["set_by"], event, message.jump_url)

    async def _matches_any(self, discord_id: int, mine: list[dict], event: dict[str, str],
                            catalog: dict[str, list[dict]], guild_id: int) -> bool:
        """Like `any(watch_matches(...) for w in mine)`, but also handles "auto"
        and "auto_focus" watches, which need live data (a Player API call, and
        for auto_focus the current /focus list too) — fetched at most once here
        regardless of how many auto-style watches the user has, and skipped
        entirely unless the event's skill is actually one of them."""
        auto_skills: set[str] = set()
        for w in mine:
            if w["kind"] == "auto":
                auto_skills.add(w["skill"].casefold())
            elif w["kind"] == "auto_focus":
                auto_skills |= {s.casefold() for s in await self._focus_skills(guild_id, discord_id)}
            elif watch_matches(w, event, catalog):
                return True
        if event["skill"].casefold() not in auto_skills:
            return False
        level = node_catalog.level_of(catalog, event["skill"], event["name"])
        if level is None:
            return False
        me = await self._player_profile(discord_id)
        if me is None:
            return False
        current = player_skill_level(me, event["skill"])
        return current is not None and level == node_catalog.best_node_level(catalog, event["skill"], current)

    async def _focus_skills(self, guild_id: int, discord_id: int) -> set[str]:
        """The member's current /focus skills in this guild, as catalogue-style
        skill names (node_catalog titlecases the wiki's URL slugs; SkillFocus's
        keys are the same slugs, so .title() lines them up)."""
        sf = self.bot.get_cog("SkillFocus")
        if sf is None:
            return set()
        keys = await sf.focus_skills(guild_id, discord_id)  # type: ignore[attr-defined]
        return {k.title() for k in keys}

    async def _player_profile(self, discord_id: int) -> dict[str, Any] | None:
        """The linked default character's /me data, for resolving "auto" watches.
        None (quietly skipping that watch) if unlinked, undecryptable or the API
        call fails — never lets a profile hiccup block other users' pings."""
        links = await self.bot.db.user_links(discord_id)
        if not links:
            return None
        try:
            token = self.bot.cipher.decrypt(links[0].token_enc)
        except TokenDecryptError:
            return None
        try:
            return await self.bot.api.get(token, "me", max_wait=5)
        except KoruxaError as e:
            log.warning("Node watch: couldn't fetch profile for auto-tier (user %s): %s", discord_id, e)
            return None

    def _in_catalog(self, event: dict[str, str], catalog: dict[str, list[dict]]) -> bool:
        name = event["name"].casefold()
        return any(name == row["name"].casefold() for rows in catalog.values() for row in rows)

    async def _flag_unknown(self, discord_id: int, event: dict[str, str], jump_url: str) -> None:
        """A node name the wiki-crawled catalogue doesn't recognise — surface it to
        whoever set up /nodewatch-channel to check (new content, a typo, etc)."""
        user = self.bot.get_user(discord_id) or await self._fetch_user(discord_id)
        if user is None:
            return
        try:
            await user.send(
                f"🔍 Node watch: **{event['name']}** ({event['skill']}) isn't in the wiki catalogue — "
                f"might be new, or worth a look.\n{jump_url}")
        except discord.Forbidden:
            log.info("Can't DM %s about unrecognised node %s (DMs closed)", discord_id, event["name"])

    async def _notify_channel(self, message: discord.Message, discord_ids: list[int], event: dict[str, str]) -> None:
        """One ping for everyone whose watch matched this event (not one DM each),
        posted as a reply in the same channel; self-deletes after NOTIFY_TTL."""
        mentions = " ".join(f"<@{d}>" for d in discord_ids)
        try:
            reply = await message.reply(
                f"{mentions} 🔔 matches your node watch — **{event['type']}** ({event['skill']})",
                allowed_mentions=discord.AllowedMentions(users=True), mention_author=False)
        except discord.HTTPException as e:
            log.warning("Couldn't post node watch ping: %s", e)
            return
        gc = await self.bot.db.get_state(NOTIFY_GC_KEY) or []
        gc.append({"channel_id": reply.channel.id, "msg_id": reply.id, "delete_at": time.time() + NOTIFY_TTL})
        await self.bot.db.set_state(NOTIFY_GC_KEY, gc)

    async def _fetch_user(self, discord_id: int) -> discord.User | None:
        try:
            return await self.bot.fetch_user(discord_id)
        except discord.HTTPException:
            return None


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(NodeWatch(bot))
