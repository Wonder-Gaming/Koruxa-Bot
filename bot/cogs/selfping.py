"""/masteryping: DM yourself when a mastery reaches level 500 (ready to ascend).

The Player API doesn't expose which action you're *currently* training, but a
token that shares its **mastery** block lists every action's mastery level in
`/me private.mastery.actions`. So the default is to watch **all** of a
character's masteries: the bot polls `/me` and DMs you the moment any mastery
crosses 500 — so changing skill needs no update. Pass an `action` to narrow it
to a single mastery instead.

Polling is adaptive: every ~5 min normally, speeding up to once a minute once a
mastery is estimated (from recent XP/min) to be within ~6 min of 500, so it's
gentle on the API limit but still prompt at the finish. Masteries are often
ascended within a minute of hitting 500, so each watch also sends a one-level-
early heads-up at 499. Each tier (499 and 500) is announced once per climb;
ascending resets the mastery, which re-arms both.

One watch per character; running /masteryping again replaces it. State lives in
bot_state "selfping":
  {discord_id: {character_id: {mode, target, started_at,
                               # mode "all":
                               announced: ["skill:action", ...],
                               # mode "single":
                               skill, action, label, last_level}}}

ETA is only a hint: it uses each action's current mastery XP/hour (with today's
boosts) and the shared mastery XP curve, so it drifts if you change gear/wells
or stop training. The DM fires off the real level, not the estimate.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands, tasks

from ..api import KoruxaError, RateLimited, TokenRevoked
from ..crypto import TokenDecryptError
from ..fmt import bar, compact
from ..mastery import MAX_MASTERY_LEVEL, duration_text, threshold
from ..skills import skill_emoji, skill_label

if TYPE_CHECKING:
    from ..client import KoruxaBot
    from .account import Account

log = logging.getLogger(__name__)

STATE_KEY = "selfping"
GC_KEY = "selfping_dm_gc"  # [{user_id, msg_id, delete_at}] one-off DMs to auto-delete after DM_TTL
DM_TTL = 3600              # alert/notice DMs self-delete after 1 hour (the live tracker DM is exempt)
# The loop wakes every TICK_SECONDS but only actually polls /me for a character when its own schedule is due.
# Normally that's every SLOW_POLL (gentle on the 240/hour per-token limit); when a mastery is estimated to be within
# FAST_WINDOW of hitting 500 we poll it every FAST_POLL (= the /me cache TTL, the fastest useful rate) so we catch
# the 499 heads-up and the 500 ping promptly even if it's ascended seconds later. The time-to-500 estimate uses the
# XP gained between two polls (no extra API calls), so it tracks real in-game speed.
TICK_SECONDS = 60
SLOW_POLL = 300        # 5 min: the resting cadence
FAST_POLL = 60         # 1 min: once a mastery is close to 500
FAST_WINDOW = 360      # start fast polling when estimated time-to-500 drops under 6 min
TRACK_BAND = 470       # only bother estimating ETA for masteries this close to the cap (others are hours away)
NEAR_LEVEL = MAX_MASTERY_LEVEL - 1  # 499: a heads-up just before 500, in case it's ascended before the next poll.


def pretty_action(action_key: str) -> str:
    """A readable fallback name from a mastery action_key (e.g. 'basic_bow' -> 'Basic Bow')."""
    return str(action_key).replace("_", " ").title()


def mastery_rows_of(me: dict[str, Any]) -> list[dict[str, Any]] | None:
    rows = ((me.get("private") or {}).get("mastery") or {}).get("actions")
    return rows if isinstance(rows, list) else None


def live_snapshot(rows: list[dict[str, Any]]) -> dict[str, float]:
    """{skill:action -> xp} for every in-progress mastery, to detect which one is actively gaining XP."""
    return {f"{m['skill']}:{m['action_key']}": m.get("xp", 0)
            for m in rows if 0 < m.get("level", 0) < MAX_MASTERY_LEVEL}


def gen_epoch(me: dict[str, Any]) -> float | None:
    """Epoch seconds of the API's `generated_at` — the time the /me data actually represents. The API
    caches /me (~60 s), so two polls can return the same data; measuring the live rate against this
    instead of wall-clock keeps a cached read from distorting it."""
    g = me.get("generated_at")
    if not g:
        return None
    try:
        return datetime.fromisoformat(str(g).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def find_row(mastery_rows: list[dict[str, Any]], skill: str, action: str) -> dict[str, Any] | None:
    return next((m for m in mastery_rows if m.get("skill") == skill and m.get("action_key") == action), None)


def action_meta(actions: list[dict[str, Any]], skill: str, action: str) -> dict[str, Any] | None:
    """The /me/actions row for one mastery action."""
    for a in actions:
        if isinstance(a, dict) and a.get("skill") == skill and (
            a.get("action") == action or a.get("action_key") == f"{skill}:{action}"
        ):
            return a
    return None


def labels_for(actions: list[dict[str, Any]]) -> dict[tuple, str]:
    """(skill, action) -> label, from /me/actions."""
    return {(a.get("skill"), a.get("action")): a.get("label") for a in actions if isinstance(a, dict)}


def eta_hours(mastery_rows: list[dict[str, Any]], skill: str, action: str, meta: dict[str, Any] | None) -> float | None:
    """Rough hours left to reach level 500, using current mastery XP/hour. None if unknown."""
    if not meta:
        return None
    per_cycle = meta.get("mastery_xp_per_cycle") or 0
    duration_ms = meta.get("duration_ms") or 0
    if not per_cycle or not duration_ms:
        return None
    rate_per_hour = per_cycle * 3_600_000 / duration_ms
    known = {m["level"] + 1: m["xp_next_level"] for m in mastery_rows if m.get("xp_next_level")}
    row = find_row(mastery_rows, skill, action)
    xp = row.get("xp", 0) if row else 0
    remaining = threshold(MAX_MASTERY_LEVEL, known) - xp
    if remaining <= 0 or rate_per_hour <= 0:
        return 0.0
    return remaining / rate_per_hour


def estimate_eta(rows: list[dict[str, Any]], prev: dict[str, float] | None, prev_ts: float | None,
                 now: float) -> tuple[float | None, dict[str, float]]:
    """Seconds until the soonest near-cap mastery reaches 500, from the XP gained since the last poll.

    Returns (eta_seconds_or_None, new_xp_snapshot). Only masteries within TRACK_BAND of the cap are
    considered (anything lower is hours away); a mastery that isn't gaining XP is ignored.
    """
    known = {m["level"] + 1: m["xp_next_level"] for m in rows if m.get("xp_next_level")}
    cap_xp = threshold(MAX_MASTERY_LEVEL, known)
    snapshot: dict[str, float] = {}
    best: float | None = None
    for m in rows:
        level = m.get("level", 0)
        if level < TRACK_BAND or level >= MAX_MASTERY_LEVEL:
            continue
        key = f"{m['skill']}:{m['action_key']}"
        xp = m.get("xp", 0)
        snapshot[key] = xp
        if prev and prev_ts and now > prev_ts and key in prev:
            rate = (xp - prev[key]) / (now - prev_ts)  # XP per second
            if rate > 0:
                eta = max(cap_xp - xp, 0) / rate
                best = eta if best is None else min(best, eta)
    return best, snapshot


class SelfPing(commands.Cog):
    def __init__(self, bot: KoruxaBot):
        self.bot = bot
        self.poll.start()

    async def cog_unload(self) -> None:
        self.poll.cancel()

    # ---------- state ----------

    async def _all(self) -> dict[str, dict[str, dict]]:
        return await self.bot.db.get_state(STATE_KEY) or {}

    async def _save(self, state: dict) -> None:
        await self.bot.db.set_state(STATE_KEY, state)

    async def _set_watch(self, discord_id: int, character_id: int, watch: dict | None) -> None:
        state = await self._all()
        user = state.setdefault(str(discord_id), {})
        if watch is None:
            user.pop(str(character_id), None)
            if not user:
                state.pop(str(discord_id), None)
        else:
            user[str(character_id)] = watch
        await self._save(state)

    # ---------- autocomplete ----------

    async def _action_ac(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        """The chosen (or default) character's in-progress masteries, QUICKEST to reach 500 first (least
        time left at the action's own rate), so fast low-level / freshly-ascended ones surface too."""
        try:
            links = await self.bot.db.user_links(interaction.user.id)
            if not links:
                return []
            chosen = getattr(interaction.namespace, "character", None)
            link = next((l for l in links if str(l.character_id) == str(chosen)), None) or links[0]
            token = self.bot.cipher.decrypt(link.token_enc)
            me = await self.bot.api.get(token, "me", max_wait=2.5)
            rows = mastery_rows_of(me) or []
            try:
                actions = (await self.bot.api.get(token, "me/actions", {}, max_wait=2.5)).get("actions") or []
            except (KoruxaError, RateLimited):
                actions = []
            labels = labels_for(actions)
            entries = []
            for m in rows:
                if not (isinstance(m, dict) and 0 < m.get("level", 0) < MAX_MASTERY_LEVEL):
                    continue
                skill, action = m.get("skill"), m.get("action_key")
                eta = eta_hours(rows, skill, action, action_meta(actions, skill, action))
                label = labels.get((skill, action)) or pretty_action(action)
                suffix = f" · ~{duration_text(eta)} to 500" if eta else ""
                name = f"{label} — {skill_label(skill)} Lv {m.get('level')}{suffix}"[:100]
                entries.append((eta if eta is not None else float("inf"), name, f"{skill}:{action}"))
            entries.sort(key=lambda e: e[0])  # quickest to 500 first
            cur = current.lower()
            choices = [app_commands.Choice(name=n, value=v) for _, n, v in entries if cur in n.lower()]
            return choices[:25]
        except Exception:  # autocomplete must never raise (bad token, API down, rate limit…)
            return []

    async def _char_ac(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        links = await self.bot.db.user_links(interaction.user.id)
        cur = current.lower()
        out = []
        for i, l in enumerate(links):
            name = (l.username or f"Character {l.character_id}") + (" (default)" if i == 0 else "")
            if cur in name.lower():
                out.append(app_commands.Choice(name=name[:100], value=str(l.character_id)))
        return out[:25]

    # ---------- command ----------

    @app_commands.command(name="masteryping",
                          description="DM you when a mastery reaches 500. By default watches ALL of a character's masteries")
    @app_commands.describe(
        action="Only watch this one mastery (leave empty to watch all of them)",
        character="Which of your linked characters (default: your first)",
        channel="Also @mention you in this channel when a mastery lands (for a phone/watch push)",
        live="Live DM with time-left for the mastery you're training (True on / False off; leave blank to keep as-is)",
        stop="Stop watching this character",
    )
    @app_commands.autocomplete(action=_action_ac, character=_char_ac)
    async def masteryping(
        self,
        interaction: discord.Interaction,
        action: str | None = None,
        character: str | None = None,
        channel: discord.TextChannel | None = None,
        live: bool | None = None,
        stop: bool = False,
    ) -> None:
        account: Account | None = self.bot.get_cog("Account")  # type: ignore[assignment]
        linked = await account.resolve(interaction, character) if account else None
        if linked is None:
            return
        character_id = linked.link.character_id

        if stop:
            watches = (await self._all()).get(str(interaction.user.id), {})
            existing = watches.get(str(character_id))
            if existing is not None:
                if existing.get("live_msg_id"):  # close off the live DM, if any
                    await self._edit_live(interaction.user.id, existing["live_msg_id"],
                                          f"⏹ Live mastery tracking for **{linked.name}** stopped.")
                await self._set_watch(interaction.user.id, character_id, None)
                msg = f"🔕 Stopped watching **{linked.name}**. No mastery ping will be sent."
            else:
                msg = f"**{linked.name}** has no mastery watch running."
            await interaction.response.send_message(msg, ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        me = await account.fetch_me(interaction, linked)
        if me is None:
            return
        rows = mastery_rows_of(me)
        if rows is None:
            await interaction.followup.send(
                f"**{linked.name}**'s token doesn't share mastery data, so I can't track mastery levels. "
                "Enable **mastery** in the game's **Settings > Account > API access**, then try again."
            )
            return

        channel_note = self._channel_note(interaction, channel)
        prev = (await self._all()).get(str(interaction.user.id), {}).get(str(character_id))
        if action:
            await self._watch_single(interaction, account, linked, rows, action, channel, channel_note, live, prev)
        else:
            await self._watch_all(interaction, account, linked, rows, channel, channel_note, live, prev)

    async def _apply_settings(self, discord_id: int, linked, watch: dict, rows: list[dict],
                              channel: discord.TextChannel | None, live: bool | None, prev: dict | None) -> str:
        """Carry channel/live settings onto a (re)built watch, preserving the previous watch's unless the
        user changed them. live: True=on, False=off, None=keep as-is. Returns a confirmation-note suffix."""
        # Channel @mention: a new channel overrides; otherwise keep whatever was set before.
        watch["channel_id"] = channel.id if channel else (prev or {}).get("channel_id")

        want_live = (prev or {}).get("live", False) if live is None else live
        if want_live and prev and prev.get("live") and prev.get("live_msg_id"):
            for k in ("live", "live_msg_id", "live_xp", "live_ts", "live_gen", "live_key", "live_label"):
                if k in prev:
                    watch[k] = prev[k]
            watch["live"] = True
            return "\nLive progress DM is still on."
        if want_live:
            return await self._start_live(discord_id, linked, watch, rows)
        if prev and prev.get("live") and prev.get("live_msg_id"):
            await self._edit_live(discord_id, prev["live_msg_id"],
                                  f"⏹ Live mastery tracking for **{linked.name}** turned off.")
            return "\nLive progress DM turned off."
        return ""

    def _channel_note(self, interaction: discord.Interaction, channel: discord.TextChannel | None) -> str:
        """Confirmation suffix about channel @mentions, warning if the bot can't post there."""
        if channel is None:
            return ""
        me = channel.guild.me if channel.guild else None
        if me is None or not channel.permissions_for(me).send_messages:
            return (f"\n⚠️ I can't post in {channel.mention}, so I can't @mention you there — pick a channel I can "
                    "send to. (You'll still get the DM.)")
        return f"\nI'll also **@mention you in {channel.mention}** when it lands, so you get a push notification."

    async def _watch_all(self, interaction, account: Account, linked, rows: list[dict],
                         channel: discord.TextChannel | None, channel_note: str, live: bool | None,
                         prev: dict | None) -> None:
        existing = prev is not None
        now = datetime.now(timezone.utc)
        target = MAX_MASTERY_LEVEL
        already = [f"{m['skill']}:{m['action_key']}" for m in rows if m.get("level", 0) >= target]
        in_progress = sorted((m for m in rows if 0 < m.get("level", 0) < target), key=lambda m: -m["level"])
        watch = {
            "mode": "all",
            "target": target,
            "started_at": now.isoformat(timespec="seconds"),
            "announced": already,
        }
        channel_note += await self._apply_settings(interaction.user.id, linked, watch, rows, channel, live, prev)
        await self._set_watch(interaction.user.id, linked.link.character_id, watch)

        # Preview the few closest, with ETAs, from /me/actions (served from cache when fresh).
        meta = await account.api_call(interaction, linked, "me/actions", {})
        actions = (meta or {}).get("actions") or []
        labels = labels_for(actions)
        lines = []
        for m in in_progress[:5]:
            skill, act = m["skill"], m["action_key"]
            label = labels.get((skill, act)) or pretty_action(act)
            eta = eta_hours(rows, skill, act, action_meta(actions, skill, act))
            when = f" · ~{duration_text(eta)} left" if eta else ""
            lines.append(f"{skill_emoji(skill)} **{label}** — Lv {m['level']}{when}")

        confirm_id = None
        if existing:  # already watching this character — don't re-send the setup DM
            note = ""
        else:
            confirm_id = await self._dm(interaction.user,
                                        f"🔔 Watching **all** of **{linked.name}**'s masteries. "
                                        f"I'll DM you whenever any of them reaches {target}.")
            note = "" if confirm_id else ("\n\n⚠️ I couldn't DM you — your DMs look closed. Enable direct messages "
                                          "from server members (Privacy Settings) or the ping won't reach you.")
        # Clear the bot's earlier DMs (old trackers/alerts) so only the current ones show.
        await self._purge_dms(interaction.user.id, {watch.get("live_msg_id"), confirm_id} - {None})
        closest = ("\n\n**Closest to 500 right now:**\n" + "\n".join(lines)) if lines else ""
        maxed = len(already)
        maxed_note = f" ({maxed} already at {target} — those won't re-ping unless you ascend and re-grind them)" if maxed else ""
        await interaction.followup.send(
            f"🔔 Now watching **all {len(in_progress)}** of **{linked.name}**'s in-progress masteries{maxed_note}.\n"
            f"I'll DM you whenever any one hits **{target}** (ready to ascend) — so switching skill needs no update.\n"
            f"Use `action:` to watch just one, or `stop: True` to cancel.{channel_note}{closest}{note}"
        )

    async def _watch_single(self, interaction, account: Account, linked, rows: list[dict], action: str,
                            channel: discord.TextChannel | None, channel_note: str, live: bool | None,
                            prev: dict | None) -> None:
        existing = prev is not None
        if ":" not in action:
            await interaction.followup.send("Pick a mastery from the list the `action` option offers.")
            return
        skill, act = action.split(":", 1)
        row = find_row(rows, skill, act)
        if row is None:
            await interaction.followup.send(
                "I couldn't find that mastery for this character. Pick one from the `action` list — it shows the "
                "masteries you've trained that aren't at 500 yet."
            )
            return
        meta = await account.api_call(interaction, linked, "me/actions", {"skill": skill})
        actions = (meta or {}).get("actions") or []
        row_meta = action_meta(actions, skill, act)
        label = (row_meta or {}).get("label") or pretty_action(act)
        level = row.get("level", 0)
        if level >= MAX_MASTERY_LEVEL:
            await interaction.followup.send(
                f"{skill_emoji(skill)} **{label}** on **{linked.name}** is already at level {MAX_MASTERY_LEVEL} — "
                "you can ascend it now. 🎉"
            )
            return

        now = datetime.now(timezone.utc)
        watch = {
            "mode": "single",
            "skill": skill,
            "action": act,
            "label": label,
            "target": MAX_MASTERY_LEVEL,
            "last_level": level,
            "started_at": now.isoformat(timespec="seconds"),
        }
        channel_note += await self._apply_settings(interaction.user.id, linked, watch, rows, channel, live, prev)
        await self._set_watch(interaction.user.id, linked.link.character_id, watch)
        eta = eta_hours(rows, skill, act, row_meta)
        when = ""
        if eta:
            landing = now.timestamp() + eta * 3600
            when = (f"\nAt the current rate that's about **{duration_text(eta)}** "
                    f"(<t:{int(landing)}:R>). I poll every ~5 min, speeding up near the end, and warn you at 499 too.")
        confirm_id = None
        if existing:  # already watching this character — don't re-send the setup DM
            note = ""
        else:
            confirm_id = await self._dm(interaction.user,
                                        f"🔔 Watching {skill_emoji(skill)} **{label}** on **{linked.name}** "
                                        f"(Lv {level}). I'll DM you here when it reaches {MAX_MASTERY_LEVEL}.")
            note = "" if confirm_id else ("\n\n⚠️ I couldn't DM you — your DMs look closed. Enable direct messages "
                                          "from server members (Privacy Settings) or the ping won't reach you.")
        await self._purge_dms(interaction.user.id, {watch.get("live_msg_id"), confirm_id} - {None})
        await interaction.followup.send(
            f"🔔 Now watching only {skill_emoji(skill)} **{label}** on **{linked.name}** — currently level **{level}**.\n"
            f"I'll DM you when it hits **{MAX_MASTERY_LEVEL}** (ready to ascend).{when}{channel_note}{note}"
        )

    # ---------- DM ----------

    async def _dm(self, user: discord.abc.User | discord.Member, content: str) -> int | None:
        """Send a one-off DM (alert/notice) that self-deletes after DM_TTL. Returns the message id (truthy)
        or None if it couldn't send. The live tracker DM does NOT go through here — it's sent/edited by
        _edit_live and is kept."""
        try:
            msg = await user.send(content)
            await self._register_dm_gc(user.id, msg.id)
            return msg.id
        except (discord.Forbidden, discord.HTTPException) as e:
            log.info("Couldn't DM user %s: %s", getattr(user, "id", "?"), e)
            return None

    async def _register_dm_gc(self, user_id: int, msg_id: int) -> None:
        entries = await self.bot.db.get_state(GC_KEY) or []
        entries.append({"user_id": user_id, "msg_id": msg_id, "delete_at": time.time() + DM_TTL})
        await self.bot.db.set_state(GC_KEY, entries)

    async def _gc_dms(self) -> None:
        """Delete due one-off DMs (runs every tick)."""
        entries = await self.bot.db.get_state(GC_KEY) or []
        if not entries:
            return
        now = time.time()
        due = [e for e in entries if e.get("delete_at", 0) <= now]
        if not due:
            return
        for e in due:
            await self._delete_dm(e["user_id"], e["msg_id"])
        keep = [e for e in entries if e.get("delete_at", 0) > now]
        await self.bot.db.set_state(GC_KEY, keep)

    async def _purge_dms(self, user_id: int, keep_ids: set[int]) -> int:
        """Delete the bot's previous DMs to this user (so re-running doesn't leave old trackers/alerts),
        keeping only keep_ids (the current tracker and this run's confirmation). Returns how many removed."""
        user = self.bot.get_user(user_id) or await self._fetch_user(user_id)
        me = self.bot.user
        if user is None or me is None:
            return 0
        try:
            dm = user.dm_channel or await user.create_dm()
        except discord.HTTPException:
            return 0
        removed = 0
        try:
            async for msg in dm.history(limit=200):
                if msg.author.id != me.id or msg.id in keep_ids:
                    continue
                try:
                    await msg.delete()
                    removed += 1
                    await asyncio.sleep(0.3)  # gentle on the rate limit
                except discord.HTTPException:
                    pass
        except discord.HTTPException as e:
            log.info("masteryping couldn't read DM history for user %s: %s", user_id, e)
        return removed

    async def _delete_dm(self, user_id: int, msg_id: int) -> None:
        user = self.bot.get_user(user_id) or await self._fetch_user(user_id)
        if user is None:
            return
        try:
            dm = user.dm_channel or await user.create_dm()
            await dm.get_partial_message(msg_id).delete()
        except discord.NotFound:
            pass  # already gone
        except discord.HTTPException as e:
            log.info("Couldn't delete DM %s for user %s: %s", msg_id, user_id, e)

    async def _fetch_user(self, user_id: int) -> discord.User | None:
        try:
            return await self.bot.fetch_user(user_id)
        except discord.HTTPException:
            return None

    # ---------- live progress DM (edited in place) ----------

    async def _start_live(self, discord_id: int, linked, watch: dict, rows: list[dict]) -> str:
        """Turn on the live tracker for a watch and post the first DM. Returns a confirmation suffix."""
        watch["live"] = True
        watch["live_xp"] = live_snapshot(rows)  # baseline so the next poll can detect what's gaining
        watch["live_ts"] = time.time()
        msg_id = await self._edit_live(discord_id, None,
                                       f"📊 **Live mastery progress — {linked.name}**\n"
                                       "Starting up — I'll fill this in with your active grind after the next check "
                                       "(within ~5 min). Train something and it'll show level, XP and time left here.")
        if msg_id:
            watch["live_msg_id"] = msg_id
            return "\nI'll keep a **live DM** updated with time-left for whatever you're training."
        watch["live"] = False  # couldn't DM — don't pretend it's on
        return "\n⚠️ I couldn't open a live DM (your DMs look closed), so live tracking is off."

    async def _update_live(self, discord_id: int, link, watch: dict, rows: list[dict], now: float,
                           gen: float | None) -> None:
        """Detect the actively-trained mastery (biggest XP gain since last poll) and edit the live DM.

        The rate is measured over the API's `generated_at` span (gen), not wall-clock, because /me is
        cached (~60 s): wall-clock gaps don't match the real time the XP accrued over, which inflated it.
        A stale read (gen hasn't advanced) carries no new info, so the tracker is left untouched."""
        known = {m["level"] + 1: m["xp_next_level"] for m in rows if m.get("xp_next_level")}
        cap_xp = threshold(MAX_MASTERY_LEVEL, known)
        snap = live_snapshot(rows)
        prev = watch.get("live_xp") or {}
        t_prev = watch.get("live_gen")
        t_now = gen if gen is not None else now
        if t_prev is not None and t_now <= t_prev:
            return  # cached/stale read — no new data since last update
        dt = (t_now - t_prev) if t_prev is not None else None  # None on the very first (baseline) poll

        active, rate = None, 0.0
        if watch.get("mode") == "single":
            active = f"{watch['skill']}:{watch['action']}"
            if dt and active in prev and active in snap:
                rate = max(snap[active] - prev[active], 0) / dt
        elif dt:
            best = 0.0
            for key, xp in snap.items():
                delta = xp - prev.get(key, xp)
                if delta > best:
                    best, active, rate = delta, key, delta / dt
        first = dt is None
        if active is None and not first:
            active = watch.get("live_key")  # nothing gained this tick: keep showing the last one, paused
            rate = 0.0

        watch["live_xp"], watch["live_gen"], watch["live_ts"] = snap, t_now, now
        if first:
            content = (f"📊 **Live mastery progress — {link.username}**\n"
                       "Measuring your rate… this fills in on the next check (within a few minutes).")
        elif active is None or active not in snap:
            content = (f"📊 **Live mastery progress — {link.username}**\n"
                       "No mastery is gaining XP right now. Start training and it'll show up here.")
        else:
            if active != watch.get("live_key"):
                watch["live_key"] = active
                watch["live_label"] = await self._label_for(link, *active.split(":", 1))
            skill, act = active.split(":", 1)
            row = find_row(rows, skill, act) or {}
            content = self._live_render(link.username, skill, watch.get("live_label") or pretty_action(act),
                                        row.get("level", 0), row.get("xp", 0), cap_xp, rate, now)
        msg_id = await self._edit_live(discord_id, watch.get("live_msg_id"), content)
        if msg_id:
            watch["live_msg_id"] = msg_id

    @staticmethod
    def _live_render(char: str, skill: str, label: str, level: int, xp: float, cap_xp: float,
                     rate_per_s: float, now: float) -> str:
        frac = xp / cap_xp if cap_xp else 0
        head = (f"📊 **Live mastery progress — {char}**\n"
                f"{skill_emoji(skill)} **{label}** ({skill_label(skill).split(' ', 1)[-1]}) · Lv **{level}**/500\n"
                f"{bar(frac)} {frac * 100:.1f}%\n"
                f"XP {compact(xp)} / {compact(cap_xp)}")
        if rate_per_s > 0:
            eta_h = max(cap_xp - xp, 0) / (rate_per_s * 3600)
            landing = int(now + eta_h * 3600)
            # <t:…:f> renders in each viewer's own timezone; :R is the relative "in 7h".
            head += (f"\n⏳ **~{duration_text(eta_h)}** left · {compact(rate_per_s * 3600)} mastery XP/h"
                     f"\n🏁 Done <t:{landing}:f> (<t:{landing}:R>)")
        else:
            head += "\n⏸ Not gaining XP right now (paused)"
        return head + f"\n_Updated <t:{int(now)}:R>_"

    async def _label_for(self, link, skill: str, action: str) -> str:
        try:
            token = self.bot.cipher.decrypt(link.token_enc)
            actions = (await self.bot.api.get(token, "me/actions", {}, max_wait=5)).get("actions") or []
            return (action_meta(actions, skill, action) or {}).get("label") or pretty_action(action)
        except (TokenDecryptError, KoruxaError, RateLimited):
            return pretty_action(action)

    async def _edit_live(self, discord_id: int, msg_id: int | None, content: str) -> int | None:
        """Edit the live DM in place, or send it if there's none yet. Returns the message id (unchanged on
        transient failure, None if the DM can't be reached)."""
        user = self.bot.get_user(discord_id) or await self._fetch_user(discord_id)
        if user is None:
            return msg_id
        try:
            dm = user.dm_channel or await user.create_dm()
        except discord.HTTPException:
            return msg_id
        if msg_id:
            try:
                await dm.get_partial_message(msg_id).edit(content=content)
                return msg_id
            except discord.NotFound:
                pass  # was deleted; fall through and send a fresh one
            except discord.HTTPException as e:
                log.info("live DM edit failed for user %s: %s", discord_id, e)
                return msg_id
        try:
            return (await dm.send(content)).id
        except (discord.Forbidden, discord.HTTPException) as e:
            log.info("live DM send failed for user %s: %s", discord_id, e)
            return None

    # ---------- poll loop ----------

    @tasks.loop(seconds=TICK_SECONDS)
    async def poll(self) -> None:
        try:
            await self._gc_dms()  # expire one-off DMs even when there are no active watches
        except Exception:
            log.exception("masteryping DM gc failed")
        try:
            await self._check_all()
        except Exception:
            log.exception("masteryping poll failed")

    @poll.before_loop
    async def _wait_ready(self) -> None:
        await self.bot.wait_until_ready()

    async def _check_all(self) -> None:
        state = await self._all()
        if not state:
            return
        links = {(l.discord_id, l.character_id): l for l in await self.bot.db.list_links()}
        now = time.time()
        changed = False
        for discord_id_s, watches in list(state.items()):
            discord_id = int(discord_id_s)
            for character_id_s, watch in list(watches.items()):
                character_id = int(character_id_s)
                if now < watch.get("next_poll_ts", 0):
                    continue  # not due yet (adaptive cadence set below)
                link = links.get((discord_id, character_id))
                if link is None:  # character was unlinked
                    watches.pop(character_id_s, None); changed = True
                    continue
                try:
                    token = self.bot.cipher.decrypt(link.token_enc)
                    me = await self.bot.api.get(token, "me", fresh=True, max_wait=5)
                except TokenDecryptError:
                    watches.pop(character_id_s, None); changed = True
                    continue
                except TokenRevoked:
                    watches.pop(character_id_s, None); changed = True
                    user = self.bot.get_user(discord_id) or await self._fetch_user(discord_id)
                    if user:
                        await self._dm(user, f"🔒 I stopped watching **{link.username}**'s mastery — "
                                             "Koruxa rejected its token (it was probably revoked).")
                    continue
                except (RateLimited, KoruxaError):
                    continue  # transient: leave next_poll_ts, so we retry next tick

                rows = mastery_rows_of(me)
                if rows is None:
                    watch["next_poll_ts"] = now + SLOW_POLL; changed = True
                    continue  # token stopped sharing mastery; leave the watch, it may come back
                result = await self._apply(discord_id, link, watch, rows)
                if result == "remove":
                    if watch.get("live_msg_id"):
                        await self._edit_live(discord_id, watch["live_msg_id"],
                                              f"🎉 **Live mastery progress — {link.username}**\n"
                                              "That mastery hit **500** — ascend it! Live tracking for it has ended.")
                    watches.pop(character_id_s, None); changed = True
                    continue
                if watch.get("live"):
                    await self._update_live(discord_id, link, watch, rows, now, gen_epoch(me))
                # Adaptive cadence: speed up once a mastery is estimated to be within FAST_WINDOW of 500.
                eta, snapshot = estimate_eta(rows, watch.get("eta_xp"), watch.get("eta_ts"), now)
                watch["eta_xp"], watch["eta_ts"] = snapshot, now
                watch["next_poll_ts"] = now + (FAST_POLL if eta is not None and eta <= FAST_WINDOW else SLOW_POLL)
                changed = True
            if not watches:
                state.pop(discord_id_s, None); changed = True
        if changed:
            await self._save(state)

    async def _apply(self, discord_id: int, link, watch: dict, rows: list[dict]) -> str:
        """Check one watch against fresh mastery rows, DMing on newly-reached levels.

        Two tiers, each fired at most once per time a mastery climbs there (ascending resets the
        mastery, which re-arms both): NEAR_LEVEL (499) a heads-up, and the target (500) "ascend now".
        Returns "remove" (drop the watch), "changed" (state updated) or "unchanged"."""
        target = watch.get("target", MAX_MASTERY_LEVEL)
        channel_id = watch.get("channel_id")
        levels = {f"{m['skill']}:{m['action_key']}": m.get("level", 0) for m in rows}

        if watch.get("mode") == "single":
            row = find_row(rows, watch["skill"], watch["action"])
            if row is None:
                return "unchanged"
            level = row.get("level", 0)
            label = watch.get("label")
            if level >= target:
                await self._notify(discord_id, link, [(watch["skill"], watch["action"], label)], rows, "ready", channel_id)
                return "remove"  # one-shot: done once it lands
            if level >= NEAR_LEVEL and not watch.get("near_sent"):
                watch["near_sent"] = True
                await self._notify(discord_id, link, [(watch["skill"], watch["action"], label)], rows, "almost", channel_id)
                return "changed"
            if level != watch.get("last_level"):
                watch["last_level"] = level
                return "changed"
            return "unchanged"

        # mode "all": track the set already announced at each tier; forget any that dropped back
        # below it (e.g. after ascending) so re-grinding to 500 pings again.
        done = set(watch.get("announced") or [])
        near = set(watch.get("near") or [])
        at_target = {k for k, lv in levels.items() if lv >= target}
        at_near = {k for k, lv in levels.items() if lv >= NEAR_LEVEL}
        done &= at_target  # re-arm ascended ones
        near &= at_near
        new_done = sorted(at_target - done)
        new_near = sorted((at_near - at_target) - near - done)  # at 499 but not yet 500, not already warned
        if not new_done and not new_near and done == set(watch.get("announced") or []) \
                and near == set(watch.get("near") or []):
            return "unchanged"
        if new_done:
            await self._notify(discord_id, link, [(k.split(":", 1)[0], k.split(":", 1)[1], None) for k in new_done],
                               rows, "ready", channel_id)
        if new_near:
            await self._notify(discord_id, link, [(k.split(":", 1)[0], k.split(":", 1)[1], None) for k in new_near],
                               rows, "almost", channel_id)
        watch["announced"] = sorted(done | set(new_done))
        watch["near"] = sorted((near | set(new_near)) - at_target)  # once at 500, drop from the near set
        return "changed"

    async def _notify(self, discord_id: int, link, items: list[tuple], rows: list[dict], kind: str,
                      channel_id: int | None = None) -> None:
        """DM the user (and @mention them in channel_id if set). kind "ready" = hit 500; "almost" = at 499.
        items = [(skill, action, label|None)]."""
        labels: dict[tuple, str] = {}
        if any(lbl is None for _, _, lbl in items):  # fetch labels lazily, only when something fired
            try:
                token = self.bot.cipher.decrypt(link.token_enc)
                actions = (await self.bot.api.get(token, "me/actions", {}, max_wait=5)).get("actions") or []
                labels = labels_for(actions)
            except (TokenDecryptError, KoruxaError, RateLimited):
                labels = {}
        lines = []
        for skill, act, lbl in items:
            name = lbl or labels.get((skill, act)) or pretty_action(act)
            lv = (find_row(rows, skill, act) or {}).get("level", "?")
            if kind == "ready":
                lines.append(f"🎉 {skill_emoji(skill)} **{name}** hit mastery level **{lv}** — ascend it now!")
            else:
                lines.append(f"⏳ {skill_emoji(skill)} **{name}** is at mastery level **{lv}** — almost at 500, "
                             "get ready to ascend.")
        if not lines:
            return
        if len(lines) == 1:
            body = f"On **{link.username}**: {lines[0]}"
        else:
            body = f"On **{link.username}**:\n" + "\n".join(lines)
        user = self.bot.get_user(discord_id) or await self._fetch_user(discord_id)
        dm_ok = bool(user) and await self._dm(user, body)
        mention_ok = await self._mention(channel_id, discord_id, body) if channel_id else False
        if dm_ok or mention_ok:
            log.info("masteryping %s for user %s on %s: %s (dm=%s channel=%s)",
                     kind, discord_id, link.username, [i[1] for i in items], dm_ok, mention_ok)
        else:
            log.warning("masteryping %s for user %s %s but no alert reached them (dm=%s channel=%s)",
                        kind, discord_id, [i[1] for i in items], dm_ok, mention_ok)

    async def _mention(self, channel_id: int, discord_id: int, body: str) -> bool:
        """Post an @mention alert in a channel, so the user gets a mobile/watch push. The bot suppresses
        mentions globally, so this send re-enables just the user ping."""
        channel = self.bot.get_channel(channel_id)
        if not isinstance(channel, (discord.TextChannel, discord.Thread)):
            return False
        try:
            await channel.send(f"<@{discord_id}> {body}",
                               allowed_mentions=discord.AllowedMentions(users=True))
            return True
        except (discord.Forbidden, discord.HTTPException) as e:
            log.info("masteryping couldn't post in channel %s: %s", channel_id, e)
            return False


async def setup(bot: KoruxaBot) -> None:
    await bot.add_cog(SelfPing(bot))
