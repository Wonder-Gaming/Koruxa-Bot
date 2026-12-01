"""World boss tracker: polls the public /worldboss endpoint and posts alerts.

No event has run since the endpoint appeared, so its event shape is unknown
(the idle response is just {"event": null, "cache_seconds": 30, ...}). This
code therefore reads the event defensively: it looks for common field names for
the id, phase, boss and start/end times, shows every other field generically,
and logs the raw event when one first appears so the display can be refined.

Alerts (ping the World Boss role):
- an event starts
- a new phase opens
- daily strikes reset at 00:00 UTC while an event runs
An event ending is announced without a ping. Each server also gets a live
status message that is edited as the event progresses.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands, tasks

from ..alerts import post_alert, reset_status, update_status
from ..api import KoruxaError
from ..fmt import num, timestamp, title
from ..render import render_worldboss

if TYPE_CHECKING:
    from ..client import KoruxaBot

log = logging.getLogger(__name__)

FEATURE = "worldboss"
STATE_KEY = "worldboss"
POLL_SECONDS = 60
COLOUR = discord.Colour.purple()

ID_KEYS = ("id", "event_id", "key", "slug")
NAME_KEYS = ("name", "title", "event_name")
BOSS_KEYS = ("boss", "boss_name", "current_boss")
PHASE_KEYS = ("phase", "current_phase", "phase_number", "phase_index", "phase_no")
START_KEYS = ("starts_at", "start_at", "started_at", "start", "opens_at")
END_KEYS = ("ends_at", "end_at", "ended_at", "end", "closes_at")
ENDED_STATUSES = {"ended", "finished", "complete", "completed", "over", "closed", "expired"}


# ---------- reading the event ----------

def _first(event: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for k in keys:
        if event.get(k) not in (None, ""):
            return event[k]
    return None


def _name(value: Any) -> str | None:
    if isinstance(value, dict):
        value = _first(value, NAME_KEYS)
    return str(value) if isinstance(value, (str, int)) and value != "" else None


def event_key(event: dict[str, Any]) -> str:
    value = _first(event, ID_KEYS + START_KEYS + NAME_KEYS)
    return str(value) if value is not None else "event"


def event_phase(event: dict[str, Any]) -> int | None:
    value = _first(event, PHASE_KEYS)
    if isinstance(value, dict):
        value = _first(value, ("number", "index", "phase", "id"))
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return None


def event_stage(event: dict[str, Any], now: datetime) -> str:
    """'upcoming', 'running' or 'ended'."""
    status = str(event.get("status") or event.get("state") or "").lower()
    if status in ENDED_STATUSES:
        return "ended"
    for flag in ("active", "is_active", "running", "is_running"):
        if event.get(flag) is False:
            return "ended" if (ts := timestamp(_first(event, END_KEYS))) and ts <= now else "upcoming"
    start, end = timestamp(_first(event, START_KEYS)), timestamp(_first(event, END_KEYS))
    if end and end <= now:
        return "ended"
    if start and start > now:
        return "upcoming"
    return "running"


def _display(key: str, value: Any) -> str:
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, (int, float)):
        return f"{value}%" if key.endswith(("pct", "percent")) else num(value)
    if isinstance(value, str) and (ts := timestamp(value)):
        return f"{discord.utils.format_dt(ts, 'R')} ({discord.utils.format_dt(ts, 'f')})"
    return str(value)[:200]


def _flatten(data: dict[str, Any], prefix: str = "", depth: int = 0) -> list[tuple[str, Any]]:
    items: list[tuple[str, Any]] = []
    for k, v in data.items():
        key = f"{prefix}{k}"
        if isinstance(v, dict) and depth < 1:
            items += _flatten(v, f"{key}.", depth + 1)
        elif isinstance(v, list):
            if v and all(not isinstance(x, (dict, list)) for x in v):
                items.append((key, ", ".join(map(str, v))))
            else:
                items.append((key, f"{len(v)} entries"))
        elif v is not None and not isinstance(v, dict):
            items.append((key, v))
    return items


def event_embed(event: dict[str, Any], generated_at: Any) -> discord.Embed:
    now = datetime.now(timezone.utc)
    stage = event_stage(event, now)
    name = _name(_first(event, NAME_KEYS)) or "World Boss"
    boss = _name(_first(event, BOSS_KEYS))
    phase = event_phase(event)

    lines = []
    if phase is not None:
        lines.append(f"**Phase {phase}**" + (f" · {boss}" if boss else ""))
    elif boss:
        lines.append(f"**{boss}**")
    if stage == "upcoming" and (start := timestamp(_first(event, START_KEYS))):
        lines.append(f"Opens {discord.utils.format_dt(start, 'R')}")
    elif stage == "running" and (end := timestamp(_first(event, END_KEYS))):
        lines.append(f"Ends {discord.utils.format_dt(end, 'R')}")
    elif stage == "ended":
        lines.append("Event over. Claim phase rewards on the World Boss page within 14 days.")

    embed = discord.Embed(
        title=f"🌀 {name}" + {"upcoming": " (coming soon)", "ended": " (ended)"}.get(stage, ""),
        description="\n".join(lines) or None,
        colour=COLOUR,
        timestamp=timestamp(generated_at),
    )
    shown = set(NAME_KEYS + BOSS_KEYS + PHASE_KEYS + ID_KEYS)
    for key, value in _flatten(event)[:20]:
        if key.split(".")[0] in shown:
            continue
        embed.add_field(name=title(key.replace(".", " · "))[:256], value=_display(key, value))
    embed.set_footer(text="Koruxa World Boss · updates every minute")
    return embed


def _embed_fingerprint(embed: discord.Embed) -> str:
    data = embed.to_dict()
    data.pop("timestamp", None)
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def _pctval(value: Any) -> float:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0.0


def has_phases(event: dict[str, Any]) -> bool:
    return bool(isinstance(event.get("phases"), list) and event.get("phases"))


def current_phase(event: dict[str, Any]) -> int | None:
    """The phase being fought: the first whose progress is below 100% (phases clear in order).

    Falls back to the legacy top-level field guessing when there's no `phases` list."""
    if not has_phases(event):
        return event_phase(event)
    pending = [p["phase"] for p in event["phases"]
               if isinstance(p, dict) and isinstance(p.get("phase"), int) and _pctval(p.get("progress_pct")) < 100]
    if pending:
        return min(pending)
    nums = [p["phase"] for p in event["phases"] if isinstance(p, dict) and isinstance(p.get("phase"), int)]
    return max(nums) if nums else None


def all_phases_cleared(event: dict[str, Any]) -> bool:
    """Every phase at 100% — the boss is fully defeated (the event then stays open a
    few days for reward claims before it formally ends)."""
    if not has_phases(event):
        return _pctval(event.get("total_progress_pct")) >= 100
    phases = [p for p in event["phases"] if isinstance(p, dict)]
    return bool(phases) and all(_pctval(p.get("progress_pct")) >= 100 for p in phases)


def phase_detail(event: dict[str, Any], number: int | None) -> tuple[str | None, str | None]:
    """(phase name, boss name) for a phase number."""
    for p in event.get("phases") or []:
        if isinstance(p, dict) and p.get("phase") == number:
            return _name(p.get("name")), _name(p.get("boss"))
    return None, None


def _rel(seconds: float | None) -> str:
    if seconds is None:
        return "soon"
    seconds = int(seconds)
    if seconds <= 0:
        return "now"
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    mins = rem // 60
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {mins}m"
    return f"{mins}m"


def event_subtitle(event: dict[str, Any], stage: str, now: datetime) -> str:
    if stage == "upcoming":
        secs = event.get("seconds_until_start")
        if not isinstance(secs, (int, float)):
            start = timestamp(_first(event, START_KEYS))
            secs = (start - now).total_seconds() if start else None
        return f"Starts in {_rel(secs)}"
    if stage == "running":
        end = timestamp(_first(event, END_KEYS))
        tail = f" · ends in {_rel((end - now).total_seconds())}" if end else ""
        if all_phases_cleared(event):
            return f"🏆 Boss defeated · claim phase rewards{tail}"
        return f"Live{tail}" if end else "Live now"
    return "Event over — claim phase rewards within 14 days"


def status_signature(event: dict[str, Any], subtitle: str) -> str:
    """What the status card shows, so it's only re-rendered/edited when something changed."""
    return json.dumps({
        "sub": subtitle,
        "total": event.get("total_progress_pct"),
        "participants": event.get("participants"),
        "strikes_total": event.get("strikes_total"),
        "phases": [(p.get("phase"), p.get("progress_pct"), p.get("strikes"))
                   for p in event.get("phases") or [] if isinstance(p, dict)],
    }, sort_keys=True)


# ---------- the cog ----------

class WorldBoss(commands.Cog):
    def __init__(self, bot: KoruxaBot):
        self.bot = bot
        self._last_status: str | None = None
        self.poll.start()

    async def cog_unload(self) -> None:
        self.poll.cancel()

    @tasks.loop(seconds=POLL_SECONDS)
    async def poll(self) -> None:
        try:
            data = await self.bot.api.get_public("worldboss", max_wait=30)
        except KoruxaError as e:
            log.warning("World boss poll failed: %s", e)
            return
        try:
            await self._process(data)
        except Exception:
            log.exception("World boss update failed")

    @poll.before_loop
    async def _wait_ready(self) -> None:
        await self.bot.wait_until_ready()

    async def _process(self, data: dict[str, Any]) -> None:
        now = datetime.now(timezone.utc)
        today = now.date().isoformat()
        state = await self.bot.db.get_state(STATE_KEY) or {}
        event = data.get("event")

        if not isinstance(event, dict) or not event:
            if state.get("stage") in ("upcoming", "running"):
                await self._ended(state)
            if state:
                await self.bot.db.set_state(STATE_KEY, {})
            return

        key = event_key(event)
        stage = event_stage(event, now)
        phase = current_phase(event)
        subtitle = event_subtitle(event, stage, now)
        generated_at = data.get("generated_at")
        new_event = state.get("event_key") != key

        if new_event or state.get("stage") != stage or state.get("phase") != phase:
            log.info("World boss event %s: stage=%s phase=%s raw=%s", key, stage, phase, json.dumps(event)[:4000])

        if new_event:
            await self._clear_pings(state)
            await reset_status(self.bot, FEATURE)
            self._last_status = None
            state = {"event_key": key, "stage": None, "phase": phase, "reset_date": today, "pings": {}}

        # One status card for the whole event, edited in place (it pops when the card first appears and then
        # transitions upcoming -> live -> ended on the same message). Phase changes etc. are separate role
        # pings that clear themselves, like the clan boss attack pings.
        cleared = stage == "running" and all_phases_cleared(event)

        # Live status card while the fight is on; once the boss is dead the card is removed below.
        if stage == "upcoming" or (stage == "running" and not cleared):
            await self._post_status(event, subtitle, generated_at)

        if stage == "running" and not cleared:
            state["defeated"] = False
            old_phase = state.get("phase")
            if state.get("stage") in (None, "upcoming"):
                state["reset_date"] = today
                await self._ping(state, "🌀 **A World Boss event has started!** Go spend your strikes.")
            elif isinstance(phase, int) and isinstance(old_phase, int) and phase > old_phase:
                cleared_name, _ = phase_detail(event, old_phase)
                name, boss = phase_detail(event, phase)
                msg = "🌀 **World Boss phase down!**"
                msg += f" **{cleared_name}** has fallen —" if cleared_name else ""
                msg += f" phase {phase}" + (f" **{name}**" if name else "") + " is now open."
                msg += f" Boss: **{boss}**." if boss else ""
                await self._ping(state, msg)
            if state.get("reset_date") != today:
                state["reset_date"] = today
                await self._ping(state, "🗡️ **Daily strikes have reset.** Your 3 free World Boss strikes are ready.")
        elif cleared and not state.get("defeated"):
            # Boss dead: remove the card + any pings, post ONE self-deleting pinged announcement.
            state["defeated"] = True
            await self._post_dead(state)
        elif stage == "ended" and state.get("stage") in ("upcoming", "running"):
            await self._ended(state, event, subtitle, generated_at)

        await self._expire_dead(state)
        state["stage"], state["phase"] = stage, phase
        await self.bot.db.set_state(STATE_KEY, state)

    async def _ping(self, state: dict[str, Any], content: str) -> None:
        """Post a role-pinging alert, clearing the previous one first (so only the latest ping stays)."""
        await self._clear_pings(state)
        sent = await post_alert(self.bot, FEATURE, content=content, ping=True)
        state["pings"] = {str(guild_id): message.id for guild_id, message in sent.items()}

    async def _clear_pings(self, state: dict[str, Any]) -> None:
        """Delete the ping messages posted by the previous _ping call."""
        pings = state.get("pings") or {}
        if not pings:
            return
        for cfg in await self.bot.db.feature_targets(FEATURE):
            mid = pings.get(str(cfg.guild_id))
            channel = self.bot.get_channel(cfg.channel_id)
            if mid and isinstance(channel, discord.TextChannel):
                try:
                    await channel.get_partial_message(mid).delete()
                except discord.HTTPException:
                    pass
        state["pings"] = {}

    async def _post_dead(self, state: dict[str, Any]) -> None:
        """Boss fully defeated: delete the live card + pings, post ONE pinged
        'collect your rewards' message, and schedule it to self-delete after a day."""
        await self._clear_pings(state)
        for cfg in await self.bot.db.feature_targets(FEATURE):
            channel = self.bot.get_channel(cfg.channel_id)
            if cfg.status_message_id and isinstance(channel, discord.TextChannel):
                try:
                    await channel.get_partial_message(cfg.status_message_id).delete()
                except discord.HTTPException:
                    pass
        await reset_status(self.bot, FEATURE)
        self._last_status = None
        sent = await post_alert(
            self.bot, FEATURE, ping=True,
            content="🏆 **World Boss is dead!** Collect all your rewards on the World Boss page.")
        state["dead"] = {
            "delete_at": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
            "posts": {str(guild_id): message.id for guild_id, message in sent.items()},
        }

    async def _expire_dead(self, state: dict[str, Any]) -> None:
        """Delete the self-deleting 'collect rewards' message once its day is up."""
        dead = state.get("dead")
        if not dead:
            return
        try:
            due = datetime.fromisoformat(dead["delete_at"]) <= datetime.now(timezone.utc)
        except (ValueError, KeyError, TypeError):
            due = True
        if not due:
            return
        posts = dead.get("posts") or {}
        for cfg in await self.bot.db.feature_targets(FEATURE):
            mid = posts.get(str(cfg.guild_id))
            channel = self.bot.get_channel(cfg.channel_id)
            if mid and isinstance(channel, discord.TextChannel):
                try:
                    await channel.get_partial_message(mid).delete()
                except discord.HTTPException:
                    pass
        state.pop("dead", None)

    async def _post_status(self, event: dict[str, Any], subtitle: str, generated_at: Any) -> None:
        if has_phases(event):
            sig = status_signature(event, subtitle)
            if sig == self._last_status:
                return
            self._last_status = sig
            card = await asyncio.to_thread(render_worldboss, event, subtitle)
            await update_status(self.bot, FEATURE, image=card, filename="worldboss.png")
            return
        embed = event_embed(event, generated_at)
        fingerprint = _embed_fingerprint(embed)
        if fingerprint != self._last_status:
            await update_status(self.bot, FEATURE, embed=embed)
            self._last_status = fingerprint

    async def _ended(self, state: dict[str, Any], event: dict[str, Any] | None = None,
                     subtitle: str | None = None, generated_at: Any = None) -> None:
        log.info("World boss event %s ended", state.get("event_key"))
        await self._clear_pings(state)
        if state.get("defeated"):
            # Already announced the kill and removed the card; just clear the self-deleting message.
            if state.get("dead"):
                state["dead"]["delete_at"] = datetime.now(timezone.utc).isoformat()
                await self._expire_dead(state)
            self._last_status = None
            return
        if event and has_phases(event):
            # Leave the final card in place, flipped to its "ended" subtitle; it stays until the next event.
            card = await asyncio.to_thread(render_worldboss, event,
                                           subtitle or "Event over — claim phase rewards within 14 days")
            await update_status(self.bot, FEATURE, image=card, filename="worldboss.png")
        else:
            await post_alert(
                self.bot, FEATURE, ping=False,
                content="🌀 The World Boss event has ended. Claim your phase rewards on the World Boss page within 14 days.",
            )
        await reset_status(self.bot, FEATURE)
        self._last_status = None

    @app_commands.command(name="worldboss", description="Show the current World Boss event")
    @app_commands.describe(public="Show it to everyone in the channel (default: only you)")
    async def worldboss(self, interaction: discord.Interaction, public: bool = False) -> None:
        await interaction.response.defer(ephemeral=not public, thinking=True)
        try:
            data = await self.bot.api.get_public("worldboss", max_wait=10)
        except KoruxaError as e:
            log.warning("/worldboss failed: %s", e)
            await interaction.followup.send("Couldn't reach the Koruxa API right now. Try again shortly.")
            return
        event = data.get("event")
        if isinstance(event, dict) and event:
            now = datetime.now(timezone.utc)
            subtitle = event_subtitle(event, event_stage(event, now), now)
            if has_phases(event):
                card = await asyncio.to_thread(render_worldboss, event, subtitle)
                await interaction.followup.send(file=discord.File(io.BytesIO(card), filename="worldboss.png"))
            else:
                await interaction.followup.send(embed=event_embed(event, data.get("generated_at")))
        else:
            await interaction.followup.send(
                "🌀 No World Boss event is running right now. I check every minute and post an alert when one starts."
            )


async def setup(bot: KoruxaBot) -> None:
    await bot.add_cog(WorldBoss(bot))
