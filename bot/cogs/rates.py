"""/rates: your best XP/hour per action, from the API's exact per-action timing,
with optional "what if" boosts.

/me/actions reflects the player's current gear, tools, buffs and boosts. It is
fetched for one skill at a time (?skill=, ~8 KB instead of ~430 KB) and the
server caches it for 10 minutes (no parameter bypasses that), so the footer
shows when the numbers were generated.

What-if mode rebuilds each action's speed from the API's published formula:
  duration = raw x max(1 - cap/100, 1 - speed/100) x (1 + penalty/100), >= 1000 ms
  speed    = permanent (gear, tools, perks) + well boosts + strongest personal buff + other temporary
Personal buffs (potions, food, Daily Brew) don't stack: the strongest per type
counts. The API only gives one combined XP%, so changed XP is an estimate.

Capes: the API (like the game's own numbers) uses the cape worn right now. If
you own a better cape for the skill, the reply says so, and cape:True swaps the
worn cape's bonus for the best owned one (checked to match the in-game XP exactly).

/mastery plans the quickest route to a total mastery level (see bot/mastery.py).
/bossupgrades ranks the clan boss upgrades by damage per scroll (see bot/bossmath.py).
"""

from __future__ import annotations

import io
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from .. import bossmath
from ..fmt import compact, num, timestamp
from .account import CHARACTER_HELP, character_autocomplete
from ..mastery import MASTERY_GATES, MAX_MASTERY_LEVEL, duration_text, plan, threshold
from ..skills import SKILL_SOURCE, skill_emoji, skill_label, skill_name

if TYPE_CHECKING:
    from ..client import KoruxaBot
    from .account import Account

# Skills that have actions in /me/actions (farming and combat don't).
RATE_SKILLS = [
    "woodcutting", "mining", "fishing", "thieving", "cooking", "fletching", "crafting", "jewelery",
    "herblore", "smithing", "firemaking", "alchemy", "arcana", "construction", "tinkering",
]
SKILL_CHOICES = [app_commands.Choice(name=skill_name(k), value=k) for k in RATE_SKILLS]
UNLOCK_CHOICES = [
    app_commands.Choice(name="3,000 (unlocks level 120 actions)", value=3000),
    app_commands.Choice(name="3,500 (unlocks level 135 actions)", value=3500),
    app_commands.Choice(name="4,000 (unlocks level 150 actions)", value=4000),
    app_commands.Choice(name="All three", value=0),
]
SORT_CHOICES = [
    app_commands.Choice(name="XP per hour", value="xp"),
    app_commands.Choice(name="Mastery XP per hour", value="mastery"),
]
SHOW = 8
INDENT = "​ "  # see highscores.py


# ---------- boosts ----------

@dataclass
class Boosts:
    wells_speed: float = 0.0
    wells_xp: float = 0.0
    personal_speed: float = 0.0  # strongest active personal speed buff
    personal_xp: float = 0.0
    brew_speed: float = 25.0
    brew_xp: float = 25.0
    known: bool = False  # the token shares the boosts block


def _num(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def read_boosts(me: dict[str, Any] | None) -> Boosts:
    boosts = ((me or {}).get("private") or {}).get("boosts")
    if not isinstance(boosts, dict):
        return Boosts()
    b = Boosts(known=True)
    for g in boosts.get("global_boosts") or []:
        kind = str(g.get("type", "")).lower()
        if "speed" in kind:
            b.wells_speed += _num(g.get("value"))
        elif kind.startswith("xp") or kind.endswith("xp_boost"):
            b.wells_xp += _num(g.get("value"))
    # Shape not seen yet (no potion was active when this was written): read it defensively.
    for p in boosts.get("potions") or []:
        if not isinstance(p, dict):
            continue
        kind = " ".join(str(p.get(k, "")) for k in ("type", "kind", "stat", "key")).lower()
        value = _num(p.get("value", p.get("pct", p.get("bonus"))))
        if "speed" in kind:
            b.personal_speed = max(b.personal_speed, value)
        if "xp" in kind:
            b.personal_xp = max(b.personal_xp, value)
    brew = (boosts.get("patron") or {}).get("daily_brew") or {}
    b.brew_speed = _num(brew.get("speed_pct")) or b.brew_speed
    b.brew_xp = _num(brew.get("xp_pct")) or b.brew_xp
    return b


@dataclass
class CapeFix:
    xp: float = 0.0  # percentage points to add to the API's XP%
    speed: float = 0.0  # percentage points to add to the API's speed
    name: str | None = None  # the cape auto-cape would wear

    @property
    def active(self) -> bool:
        return bool(self.xp or self.speed)


def cape_fix(me: dict[str, Any] | None, skill: str) -> CapeFix:
    capes = ((me or {}).get("private") or {}).get("capes")
    if not isinstance(capes, dict):
        return CapeFix()
    owned = [c for c in capes.get("owned") or [] if isinstance(c, dict)]
    worn = next((c for c in owned if c.get("worn") or c.get("item_key") == capes.get("worn")), None)
    mine = [c for c in owned if c.get("skill") == skill]
    if not mine:
        return CapeFix()
    best = max(mine, key=lambda c: (_num(c.get("score")), _num(c.get("xp")), _num(c.get("speed"))))
    worn_counts = worn is not None and worn.get("skill") == skill
    return CapeFix(
        xp=_num(best.get("xp")) - (_num(worn.get("xp")) if worn_counts else 0.0),
        speed=_num(best.get("speed")) - (_num(worn.get("speed")) if worn_counts else 0.0),
        name=str(best.get("name") or best.get("item_key")),
    )


@dataclass
class Scenario:
    wells: bool
    potions: bool
    brew: bool
    extra_speed: int
    extra_xp: int
    clan_boosts: bool = True  # temporary speed the API doesn't itemise (e.g. clan boosts)

    @property
    def is_current(self) -> bool:
        return self.wells and self.potions and not self.brew and not self.extra_speed and not self.extra_xp


def simulate(action: dict[str, Any], b: Boosts, s: Scenario, cape: CapeFix | None = None) -> tuple[float, float, bool]:
    """(duration ms, xp per cycle, xp_is_estimate) for an action under scenario `s`."""
    cape = cape or CapeFix()
    speed = action.get("speed") or {}
    if (s.is_current and not cape.active) or not action.get("raw_duration_ms"):
        return _num(action.get("duration_ms")), _num(action.get("xp_per_cycle")), False

    total, permanent = _num(speed.get("total_pct")), _num(speed.get("permanent_pct"))
    other = max(0.0, total - permanent - b.wells_speed - b.personal_speed) if s.clan_boosts else 0.0
    if s.is_current:
        wells_speed, personal_speed = b.wells_speed, b.personal_speed
    else:
        wells_speed = b.wells_speed if s.wells else 0.0
        personal_speed = max(b.personal_speed if s.potions else 0.0, b.brew_speed if s.brew else 0.0, float(s.extra_speed))
    new_speed = permanent + cape.speed + other + wells_speed + personal_speed
    cap = _num(speed.get("cap_pct")) or 100.0
    duration = _num(action["raw_duration_ms"]) * max(1 - cap / 100, 1 - new_speed / 100)
    duration *= 1 + _num(speed.get("penalty_pct")) / 100
    duration = max(duration, 1000.0, _num(speed.get("floor_ms")))

    xp_pct = _num(action.get("xp_pct"))
    if s.is_current:
        new_xp_pct, estimate = xp_pct + cape.xp, False
    else:
        personal_xp = max(b.personal_xp if s.potions else 0.0, b.brew_xp if s.brew else 0.0, float(s.extra_xp))
        new_xp_pct = xp_pct + cape.xp - b.wells_xp - b.personal_xp + (b.wells_xp if s.wells else 0.0) + personal_xp
        estimate = new_xp_pct != xp_pct + cape.xp
    xp_cycle = _num(action.get("xp_per_cycle")) * (1 + new_xp_pct / 100) / (1 + xp_pct / 100)
    return duration, xp_cycle, estimate


class _NoTemporaryBoosts(Scenario):
    """Always simulated, even though no boost is added."""

    @property
    def is_current(self) -> bool:
        return False


def _per_hour(per_cycle: float, duration_ms: float) -> float:
    return per_cycle * 3_600_000 / duration_ms if duration_ms else 0.0


# ---------- embed ----------

def _pct(v: float) -> str:
    return f"+{v:g}%"


def scenario_line(b: Boosts, s: Scenario) -> str:
    if s.is_current:
        return (
            f"**As now:** wells {_pct(b.wells_speed)} speed / {_pct(b.wells_xp)} XP · "
            f"personal buffs {_pct(b.personal_speed)} speed / {_pct(b.personal_xp)} XP"
        )
    parts = [
        f"wells {'✅' if s.wells else '❌'}",
        f"your active buffs {'✅' if s.potions else '❌'}",
        f"Daily Brew {'✅ ' + _pct(b.brew_speed) + ' speed/' + _pct(b.brew_xp) + ' XP' if s.brew else '❌'}",
    ]
    if s.extra_speed or s.extra_xp:
        parts.append(f"extra {_pct(s.extra_speed)} speed / {_pct(s.extra_xp)} XP")
    return "**What if:** " + " · ".join(parts)


def rates_embed(
    skill: str,
    data: dict[str, Any],
    sort: str,
    boosts: Boosts,
    scenario: Scenario,
    cape: CapeFix | None = None,
    use_cape: bool = False,
) -> discord.Embed:
    available = cape or CapeFix()
    cape = available if use_cape else CapeFix()
    actions = [a for a in data.get("actions") or [] if isinstance(a, dict)]
    rows = []
    estimate = False
    for a in actions:
        duration, xp_cycle, xp_est = simulate(a, boosts, scenario, cape)
        estimate |= xp_est
        rows.append((a, duration, _per_hour(xp_cycle, duration), _per_hour(_num(a.get("mastery_xp_per_cycle")), duration)))
    unlocked = [r for r in rows if r[0].get("unlocked")]
    unlocked.sort(key=lambda r: -(r[2] if sort == "xp" else r[3]))

    lines = [
        f"**{a.get('label', a.get('action', '?'))}** · lvl {a.get('level_req', '?')}\n"
        f"{INDENT}⏱ {duration / 1000:.1f}s · ⭐ **{compact(xp_h)}** XP/h · 📘 {compact(m_h)} mastery/h"
        for a, duration, xp_h, m_h in unlocked[:SHOW]
    ]
    embed = discord.Embed(
        title=f"{skill_label(skill)} rates",
        description=(
            scenario_line(boosts, scenario) + "\n"
            + (f"🧥 Counting **{cape.name}** ({_pct(cape.xp)} XP"
               + (f", {_pct(cape.speed)} speed" if cape.speed else "") + " over the cape you're wearing)\n"
               if cape.active else "")
            + (f"🧥 Tip: wearing your **{available.name}** would add {_pct(available.xp)} XP"
               + (f" / {_pct(available.speed)} speed" if available.speed else "") + ". Add `cape:True` to see it.\n"
               if available.active and not use_cape else "")
            + 
            f"Best {min(SHOW, len(unlocked))} of your {len(unlocked)} unlocked actions, by "
            f"{'XP' if sort == 'xp' else 'mastery XP'} per hour.\n\n" + ("\n".join(lines) or "No unlocked actions.")
        ),
        colour=discord.Colour.orange(),
        timestamp=timestamp(data.get("generated_at")),
    )

    if unlocked and scenario.is_current:
        a = unlocked[0][0]
        duration, xp_cycle, _ = simulate(a, boosts, _NoTemporaryBoosts(False, False, False, 0, 0, clan_boosts=False), cape)
        base = _per_hour(xp_cycle, duration)
        if base and abs(base - unlocked[0][2]) >= 1:
            embed.add_field(
                name="Without temporary boosts",
                value=f"{a.get('label')}: {compact(base)} XP/h (no potions, brew, wells or clan boosts)",
                inline=False,
            )
    locked = sorted((r for r in rows if not r[0].get("unlocked")), key=lambda r: r[0].get("level_req") or 0)
    if locked:
        a, _, xp_h, _ = locked[0]
        embed.add_field(name="Next unlock", value=f"{a.get('label')} at level {a.get('level_req')}: {compact(xp_h)} XP/h", inline=False)

    notes = ["Your gear and tools now"]
    if estimate:
        notes.insert(0, "XP with changed boosts is an estimate ·")
    if not boosts.known and not scenario.is_current:
        notes.insert(0, "Your token doesn't share boosts, so wells/buffs are unknown ·")
    embed.set_footer(text=" ".join(notes) + " (the game caches this for 10 min)")
    return embed


def mastery_embed(skill: str, current: int, milestones: list, data: dict[str, Any]) -> discord.Embed:
    embed = discord.Embed(
        title=f"{skill_label(skill)} mastery plan",
        description=(
            f"Total mastery now: **{current:,}**\n"
            "Train each action up to the mastery level shown. The levels are picked from your permanent "
            "rates, so they don't change when boosts come and go; times are with your boosts now."
        ),
        colour=discord.Colour(0xA855F7),
        timestamp=timestamp(data.get("generated_at")),
    )
    for m in milestones:
        if m.target <= current:
            embed.add_field(name=f"🎯 {m.target:,}", value="Already reached ✅", inline=False)
            continue
        if not m.reached:
            embed.add_field(name=f"🎯 {m.target:,}", value="Not reachable with your unlocked actions.", inline=False)
            continue
        head = f"~**{duration_text(m.hours_now)}** now · {duration_text(m.hours_base)} without temporary boosts"
        rows = sorted(m.gains.values(), key=lambda g: -g.hours_now)
        lines = [
            f"{INDENT}{g.label} → **M{g.end}** (+{g.end - g.start}) · {duration_text(g.hours_now)}"
            + (f" *(after {g.gate:,})*" if g.gate else "")
            for g in rows
        ]
        tail = ""
        # Only worth mentioning when it costs little extra time (one action gets slow at high levels).
        if m.single and len(m.gains) > 1 and m.single.hours_now <= m.hours_now * 1.25:
            extra = duration_text(max(m.single.hours_now - m.hours_now, 0))
            tail = (
                f"\n{INDENT}*Simplest: {m.single.label} only → M{m.single.end} · "
                f"{duration_text(m.single.hours_now)} (+{extra}) · {duration_text(m.single.hours_base)} without boosts*"
            )
        value = head + "\n" + "\n".join(lines) + tail
        if len(value) > 1024:  # very many actions: keep the biggest ones
            while len(value) > 1000 - len(tail):
                lines.pop()
                value = head + "\n" + "\n".join(lines)
            value += f"\n{INDENT}…and more" + tail
        embed.add_field(name=f"🎯 {m.target:,} (+{m.target - current:,})", value=value, inline=False)
    embed.set_footer(
        text="Active training time; ignores switching and offline limits. "
        "Level 120/135/150 actions unlock at 3,000/3,500/4,000 total mastery · data as of"
    )
    return embed


# ---------- the cog ----------

def fix_unlocks(skill: str, data: dict[str, Any], me: dict[str, Any]) -> None:
    """For a skill the API has no level for (Alchemy uses the Magic level in game), it marks every action
    locked. Work "unlocked" out from the source skill's level instead (it only checks the level)."""
    source = SKILL_SOURCE.get(skill)
    if source is None:
        return
    level = next((int(sk.get("level") or 0) for sk in me.get("skills") or []
                  if isinstance(sk, dict) and str(sk.get("skill_key")).lower() == source), 0)
    for a in data.get("actions") or []:
        if isinstance(a, dict) and isinstance(a.get("level_req"), int):
            a["unlocked"] = a["level_req"] <= level


def boss_upgrades_embed(name: str, me: dict[str, Any], scrolls: int | None) -> discord.Embed:
    """Which clan boss upgrade gives the most damage per scroll, and a buying plan."""
    u = bossmath.Upgrades.from_me(me)
    embed = discord.Embed(
        title=f"💪 Clan boss upgrades · {name}",
        description=(f"Max hit **{compact(u.max_hit())}** · about **{compact(u.per_attempt())}** damage per attempt "
                     f"({30 + u.time} s)"),
        colour=discord.Colour(0xEF4444),
    )
    opts = bossmath.options(u)
    if opts:
        embed.add_field(name="Next level, best value first", inline=False, value="\n".join(
            f"{'⭐' if i == 0 else f'{i + 1}.'} {bossmath.EMOJI[o.upgrade]} **{bossmath.LABELS[o.upgrade]}** "
            f"{o.level - 1} → {o.level} · {num(o.cost)} scrolls · **+{(o.gain - 1) * 100:.2f}%** damage"
            for i, o in enumerate(opts)
        ))
    p = bossmath.plan(u, budget=scrolls, max_steps=200 if scrolls else 10)
    if p.steps:
        runs: list[list] = []  # consecutive buys of the same upgrade, e.g. Power 76 → 78
        for step in p.steps:
            if runs and runs[-1][0] == step.upgrade:
                runs[-1][2] = step.level
            else:
                runs.append([step.upgrade, step.level - 1, step.level])
        lines = [f"{bossmath.EMOJI[up]} {bossmath.LABELS[up]} {a} → {b}" for up, a, b in runs]
        shown = lines[:12] + ([f"…and {len(lines) - 12} more"] if len(lines) > 12 else [])
        title = (f"With {num(scrolls)} scrolls" if scrolls else f"Next {len(p.steps)} buys") + \
            f": {num(p.spent)} scrolls, +{(p.gain - 1) * 100:.0f}% damage"
        embed.add_field(name=title, value="\n".join(shown)[:1024], inline=False)
    elif scrolls:
        embed.add_field(name=f"With {num(scrolls)} scrolls", inline=False,
                        value=f"Not enough for any upgrade yet: the cheapest costs {num(min(o.cost for o in opts))}."
                        if opts else "Everything is maxed.")
    if done := bossmath.maxed(u):
        embed.add_field(name="Maxed", inline=False, value=" · ".join(
            f"{bossmath.EMOJI[m]} {bossmath.LABELS[m]} {getattr(u, m)}" for m in done))
    embed.set_footer(text="Max hit, Power, the level caps and the Damage/Precision costs match the game. "
                          "The damage per attempt is an estimate (how much rage builds up, the x1.5 crit base).")
    return embed


class Rates(commands.Cog):
    def __init__(self, bot: KoruxaBot):
        self.bot = bot

    @app_commands.command(name="rates", description="Your best XP per hour for a skill, with optional what-if boosts")
    @app_commands.describe(
        skill="Which skill",
        sort="Rank by XP or mastery XP (default: XP)",
        wells="Include the server-wide well boosts (default: as now)",
        buffs="Include your currently active potions/food/brew (default: as now)",
        brew="Add a Daily Brew (default: no)",
        extra_speed="Another speed buff to try, in % (e.g. a potion you plan to drink)",
        extra_xp="Another XP buff to try, in %",
        cape="Count your best owned cape for this skill instead of the one you're wearing",
        character=CHARACTER_HELP,
        public="Show it to everyone in the channel (default: only you)",
    )
    @app_commands.choices(skill=SKILL_CHOICES, sort=SORT_CHOICES)
    @app_commands.autocomplete(character=character_autocomplete)
    async def rates(
        self,
        interaction: discord.Interaction,
        skill: app_commands.Choice[str],
        sort: app_commands.Choice[str] | None = None,
        wells: bool = True,
        buffs: bool = True,
        brew: bool = False,
        extra_speed: app_commands.Range[int, 0, 300] = 0,
        extra_xp: app_commands.Range[int, 0, 500] = 0,
        cape: bool = False,
        character: str | None = None,
        public: bool = False,
    ) -> None:
        account: Account | None = self.bot.get_cog("Account")  # type: ignore[assignment]
        linked = await account.resolve(interaction, character) if account else None
        if linked is None:
            return
        await interaction.response.defer(ephemeral=not public, thinking=True)
        data = await account.api_call(interaction, linked, "me/actions", {"skill": skill.value})
        if data is None:
            return
        me = await account.fetch_me(interaction, linked)  # boosts; usually served from cache
        if me is None:
            return
        fix_unlocks(skill.value, data, me)
        scenario = Scenario(wells, buffs, brew, extra_speed, extra_xp)
        embed = rates_embed(
            skill.value, data, sort.value if sort else "xp", read_boosts(me), scenario,
            cape_fix(me, skill.value), use_cape=cape,
        )
        embed.title = f"{embed.title} · {linked.name}"
        await interaction.followup.send(embed=embed)

    @app_commands.command(name="mastery", description="Quickest route to the total mastery that unlocks a skill's expert actions")
    @app_commands.describe(
        unlock="Which mastery requirement to plan for",
        skill="Which skill",
        character=CHARACTER_HELP,
        public="Show it to everyone in the channel (default: only you)",
    )
    @app_commands.choices(unlock=UNLOCK_CHOICES, skill=SKILL_CHOICES)
    @app_commands.autocomplete(character=character_autocomplete)
    async def mastery(
        self,
        interaction: discord.Interaction,
        unlock: app_commands.Choice[int],
        skill: app_commands.Choice[str],
        character: str | None = None,
        public: bool = False,
    ) -> None:
        account: Account | None = self.bot.get_cog("Account")  # type: ignore[assignment]
        linked = await account.resolve(interaction, character) if account else None
        if linked is None:
            return
        await interaction.response.defer(ephemeral=not public, thinking=True)
        data = await account.api_call(interaction, linked, "me/actions", {"skill": skill.value})
        if data is None:
            return
        me = await account.fetch_me(interaction, linked)
        if me is None:
            return
        fix_unlocks(skill.value, data, me)
        mastery_rows = ((me.get("private") or {}).get("mastery") or {}).get("actions")
        if not isinstance(mastery_rows, list):
            await interaction.followup.send(
                "Your token doesn't share mastery data. Enable **mastery** in the game's "
                "**Settings > Account > API access**, then try again."
            )
            return
        targets = [unlock.value] if unlock.value else [total for _, total in sorted(MASTERY_GATES)]
        current, milestones = plan(data.get("actions") or [], mastery_rows, skill.value, targets)
        embed = mastery_embed(skill.value, current, milestones, data)
        embed.title = f"{embed.title} · {linked.name}"
        await interaction.followup.send(embed=embed)


    @app_commands.command(name="bossupgrades", description="Which clan boss upgrade gives the most damage per scroll")
    @app_commands.describe(
        scrolls="Scrolls you have to spend, for a buying plan (default: the next 10 buys)",
        character=CHARACTER_HELP,
        public="Show it to everyone in the channel (default: only you)",
    )
    @app_commands.autocomplete(character=character_autocomplete)
    async def bossupgrades(
        self,
        interaction: discord.Interaction,
        scrolls: app_commands.Range[int, 1, 100_000_000] | None = None,
        character: str | None = None,
        public: bool = False,
    ) -> None:
        account: Account | None = self.bot.get_cog("Account")  # type: ignore[assignment]
        linked = await account.resolve(interaction, character) if account else None
        if linked is None:
            return
        await interaction.response.defer(ephemeral=not public, thinking=True)
        me = await account.fetch_me(interaction, linked)
        if me is None:
            return
        await interaction.followup.send(embed=boss_upgrades_embed(linked.name, me, scrolls))

    @app_commands.command(name="topmastery",
                          description="Your fastest actions to master, ranked by mastery XP per hour")
    @app_commands.describe(
        wells="Count Donation Well speed boosts (default: on)",
        buffs="Count your active personal speed buffs (default: on)",
        brew="Count the Daily Brew speed boost (default: off)",
        extra_speed="Model extra % speed on top, e.g. a boost the API doesn't report (0–300)",
        file="Attach a text file with the top 50 instead of showing the top 30 in chat",
        character=CHARACTER_HELP,
        public="Show it to everyone in the channel (default: only you)",
    )
    @app_commands.autocomplete(character=character_autocomplete)
    async def topmastery(
        self,
        interaction: discord.Interaction,
        wells: bool = True,
        buffs: bool = True,
        brew: bool = False,
        extra_speed: app_commands.Range[int, 0, 300] = 0,
        file: bool = False,
        character: str | None = None,
        public: bool = False,
    ) -> None:
        account: Account | None = self.bot.get_cog("Account")  # type: ignore[assignment]
        linked = await account.resolve(interaction, character) if account else None
        if linked is None:
            return
        await interaction.response.defer(ephemeral=not public, thinking=True)
        data = await account.api_call(interaction, linked, "me/actions", {})  # no skill = every action
        if data is None:
            return
        me = await account.fetch_me(interaction, linked)
        if me is None:
            return
        apply_unlock_fix(data, me)
        boosts = read_boosts(me)
        scenario = Scenario(wells, buffs, brew, extra_speed, 0)  # mastery XP/h depends on speed only
        rows = top_mastery_rows(data, boosts, scenario)
        by_key, known = mastery_index(me)  # current mastery levels/XP, for the time-to-500
        if file:
            text = top_mastery_text(linked.name, rows[:TOP_FILE], scenario, by_key, known)
            upload = discord.File(io.BytesIO(text.encode()), filename=f"top-mastery-{linked.name}.txt")
            await interaction.followup.send(
                content=f"📘 Top {min(TOP_FILE, len(rows))} actions by mastery XP/h for **{linked.name}** "
                        f"(of {len(rows)} unlocked) — attached.",
                file=upload)
        else:
            await interaction.followup.send(
                embed=top_mastery_embed(linked.name, rows, data.get("generated_at"), boosts, scenario, by_key, known))

    @app_commands.command(name="gearcheck",
                          description="Tool slots where a higher-tier tool is available for your skill level")
    @app_commands.describe(
        character=CHARACTER_HELP,
        public="Show it to everyone in the channel (default: only you)",
    )
    @app_commands.autocomplete(character=character_autocomplete)
    async def gearcheck(
        self,
        interaction: discord.Interaction,
        character: str | None = None,
        public: bool = False,
    ) -> None:
        account: Account | None = self.bot.get_cog("Account")  # type: ignore[assignment]
        linked = await account.resolve(interaction, character) if account else None
        if linked is None:
            return
        await interaction.response.defer(ephemeral=not public, thinking=True)
        me = await account.fetch_me(interaction, linked)
        if me is None:
            return
        await interaction.followup.send(embed=gearcheck_embed(linked.name, me))


# Tool material tiers and the skill level each needs to equip. Materials are shared within a ladder, so the
# best tool for a skill is the highest tier at or below that skill's level. Gathering/artisan tools and the
# Arcana/Alchemy wands & athames are on different ladders (confirmed from /me required_level and the in-game
# tool lists). Infernite 150 / Eclipsite 165 on the gathering side are extrapolated from the shared top tiers.
GATHERING_TIERS = [
    (1, "Dustite"), (5, "Copite"), (15, "Velorite"), (25, "Crimsrite"), (40, "Shalore"), (55, "Noctite"),
    (70, "Auorite"), (85, "Vexite"), (95, "Zephyne"), (110, "Korunite"), (120, "Drakonite"),
    (135, "Pyrethium"), (150, "Infernite"), (165, "Eclipsite"),
]
ARCANA_TIERS = [
    (1, "Aetherite"), (10, "Voidstone"), (25, "Fluxite"), (40, "Prismite"), (55, "Celestite"),
    (70, "Shadowrite"), (90, "Nexus"), (105, "Nether"), (120, "Drakonite"), (135, "Pyrethium"),
    (150, "Infernite"), (165, "Eclipsite"),
]
ARCANA_SKILLS = ("arcana", "alchemy")  # wands & athames — their own ladder
# Skills that use an equippable tool (for the "no tool equipped" check).
TOOL_SKILLS = ("woodcutting", "mining", "fishing", "firemaking", "cooking", "smithing", "fletching",
               "herblore", "crafting", "farming", "thieving", "construction", "tinkering", "jewelery",
               "arcana", "alchemy")


def best_tool_tier(skill: str, level: int) -> tuple[int, str] | None:
    """The highest (required level, material) at or below `level`, from the ladder for `skill`."""
    best = None
    for req, material in (ARCANA_TIERS if skill in ARCANA_SKILLS else GATHERING_TIERS):
        if req <= level:
            best = (req, material)
        else:
            break
    return best


def gearcheck_embed(name: str, me: dict[str, Any]) -> discord.Embed:
    skills = {str(s.get("skill_key")).lower(): int(s.get("level") or 0)
              for s in me.get("skills") or [] if isinstance(s, dict) and s.get("skill_key")}
    equipped = {str(it["slot"])[5:]: it for it in me.get("equipment") or []
                if isinstance(it, dict) and str(it.get("slot", "")).startswith("tool_")}

    def level_of(skill: str) -> int:
        return skills.get(SKILL_SOURCE.get(skill, skill), skills.get(skill, 0))  # alchemy -> magic level

    upgrades: list[str] = []
    missing: list[str] = []
    optimal = 0
    seen = set()
    for skill, it in equipped.items():
        seen.add(skill)
        level = level_of(skill)
        best = best_tool_tier(skill, level)
        req = int(it.get("required_level") or 0)
        iname = str(it.get("name") or it.get("item_key") or "tool")
        # tool type = words after the material, dropping enchant marks like "+5" and style icons
        ttype = " ".join(w for w in iname.split()[1:] if w.isalpha()) or "tool"
        if best and best[0] > req:
            upgrades.append(f"⬆️ {skill_emoji(skill)} **{skill_name(skill)}** (Lv {level}) — "
                            f"{iname} (Lv {req}) → **{best[1]} {ttype}** (Lv {best[0]})")
        else:
            optimal += 1

    for skill in TOOL_SKILLS:
        if skill in seen:
            continue
        level = level_of(skill)
        best = best_tool_tier(skill, level)
        if level and best:
            missing.append(f"❔ {skill_emoji(skill)} **{skill_name(skill)}** (Lv {level}) — no tool equipped "
                           f"(use up to **{best[1]}**, Lv {best[0]})")

    lines = upgrades + missing
    if lines:
        bits = []
        if upgrades:
            bits.append(f"{len(upgrades)} to upgrade")
        if missing:
            bits.append(f"{len(missing)} empty")
        header = f"**{', '.join(bits)}** · {optimal} already optimal\n"
        desc, colour = header + "\n".join(lines), discord.Colour.orange()
    else:
        desc = f"✅ All {optimal} tools are at the best tier for your levels."
        colour = discord.Colour.green()
    embed = discord.Embed(title=f"🛠️ Gear check · {name}", description=desc[:4000], colour=colour)
    embed.set_footer(text="Tiers from the shop ladder · Arcana & Alchemy use the wand/athame ladder")
    return embed


TOP_EMBED = 30
TOP_FILE = 50


def apply_unlock_fix(data: dict[str, Any], me: dict[str, Any]) -> None:
    """Fix 'unlocked' for skills the API has no level for (Alchemy uses the Magic level), touching only those
    skills' actions — unlike fix_unlocks(), which is written for a single-skill response."""
    levels = {str(sk.get("skill_key")).lower(): int(sk.get("level") or 0)
              for sk in me.get("skills") or [] if isinstance(sk, dict) and sk.get("skill_key")}
    for a in data.get("actions") or []:
        if not isinstance(a, dict):
            continue
        source = SKILL_SOURCE.get(str(a.get("skill") or "").lower())
        if source and isinstance(a.get("level_req"), int):
            a["unlocked"] = a["level_req"] <= levels.get(source, 0)


def top_mastery_rows(data: dict[str, Any], boosts: Boosts, scenario: Scenario) \
        -> list[tuple[dict[str, Any], float, float]]:
    """Unlocked actions as (action, duration ms, mastery XP/h) under `scenario`, best mastery XP/h first.
    Mastery XP per cycle is fixed; only the action's speed (duration) changes with buffs, so XP boosts
    are irrelevant here — only the speed ones move the ranking."""
    rows = []
    for a in data.get("actions") or []:
        if not isinstance(a, dict) or not a.get("unlocked"):
            continue
        duration, _, _ = simulate(a, boosts, scenario)  # same speed model as /rates; no cape (cross-skill)
        rate = _per_hour(_num(a.get("mastery_xp_per_cycle")), duration)
        if rate > 0:
            rows.append((a, duration, rate))
    rows.sort(key=lambda r: -r[2])
    return rows


def mastery_index(me: dict[str, Any]) -> tuple[dict[tuple, dict], dict[int, int]]:
    """(by (skill, action) -> mastery row, shared XP thresholds) from /me private.mastery."""
    rows = ((me.get("private") or {}).get("mastery") or {}).get("actions")
    rows = rows if isinstance(rows, list) else []
    by_key = {(m.get("skill"), m.get("action_key")): m for m in rows if isinstance(m, dict)}
    known = {m["level"] + 1: m["xp_next_level"] for m in rows if isinstance(m, dict) and m.get("xp_next_level")}
    return by_key, known


def hours_to_500(a: dict, rate: float, by_key: dict[tuple, dict], known: dict[int, int]) -> float | None:
    """Hours from the action's *current* mastery level to 500 at `rate` (mastery XP/h). None if unknown/maxed."""
    if rate <= 0:
        return None
    row = by_key.get((a.get("skill"), a.get("action")))
    level = row.get("level", 0) if row else 0
    if level >= MAX_MASTERY_LEVEL:
        return None
    xp = row.get("xp", 0) if row else 0
    return max(threshold(MAX_MASTERY_LEVEL, known) - xp, 0) / rate


def to500_label(a: dict, rate: float, by_key: dict[tuple, dict], known: dict[int, int]) -> str:
    row = by_key.get((a.get("skill"), a.get("action")))
    level = row.get("level", 0) if row else 0
    if level >= MAX_MASTERY_LEVEL:
        return "✅ at 500"
    h = hours_to_500(a, rate, by_key, known)
    return f"🏁 {duration_text(h)} to 500 (Lv {level})" if h is not None else ""


def top_mastery_embed(name: str, rows: list, generated_at: Any, boosts: Boosts, scenario: Scenario,
                      by_key: dict[tuple, dict], known: dict[int, int]) -> discord.Embed:
    shown = rows[:TOP_EMBED]
    lines = [
        f"**{i}.** {skill_emoji(a.get('skill'))} **{a.get('label', a.get('action', '?'))}** · "
        f"⏱ {duration / 1000:.1f}s · 📘 **{compact(rate)}**/h · {to500_label(a, rate, by_key, known)}"
        for i, (a, duration, rate) in enumerate(shown, 1)
    ]
    return discord.Embed(
        title=f"📘 Fastest to master · {name}",
        description=(scenario_line(boosts, scenario) + "\n"
                     + f"Unlocked actions by mastery XP per hour (speed only — XP boosts don't affect mastery). "
                     f"The 🏁 time is from your *current* mastery level to 500 at that rate. "
                     f"Top {len(shown)} of {len(rows)} — add `file:True` for the top {TOP_FILE} as a text file.\n\n"
                     + ("\n".join(lines) or "No unlocked actions."))[:4096],
        colour=discord.Colour.orange(),
        timestamp=timestamp(generated_at),
    )


def _scenario_plain(scenario: Scenario) -> str:
    if scenario.is_current:
        return "as now (active wells + personal buffs)"
    parts = [f"wells {'on' if scenario.wells else 'off'}", f"buffs {'on' if scenario.potions else 'off'}",
             f"brew {'on' if scenario.brew else 'off'}"]
    if scenario.extra_speed:
        parts.append(f"+{scenario.extra_speed}% speed")
    return ", ".join(parts)


def top_mastery_text(name: str, rows: list, scenario: Scenario,
                     by_key: dict[tuple, dict], known: dict[int, int]) -> str:
    out = [f"Top {len(rows)} actions by mastery XP/hour — {name}",
           f"Speed scenario: {_scenario_plain(scenario)}",
           "'To 500' is from your current mastery level to 500 at that rate.", "",
           f"{'#':>3}  {'Skill':<12}  {'Action':<26}  {'MLv':>3}  {'Time':>6}  {'Mastery/h':>10}  {'To 500':>9}",
           "-" * 86]
    for i, (a, duration, rate) in enumerate(rows, 1):
        row = by_key.get((a.get("skill"), a.get("action")))
        mlevel = row.get("level", 0) if row else 0
        h = hours_to_500(a, rate, by_key, known)
        to500 = "at 500" if mlevel >= MAX_MASTERY_LEVEL else (duration_text(h) if h is not None else "—")
        out.append(f"{i:>3}  {skill_name(a.get('skill')):<12}  "
                   f"{str(a.get('label', a.get('action', '?')))[:26]:<26}  "
                   f"{mlevel:>3}  {duration / 1000:>5.1f}s  "
                   f"{compact(rate):>10}  {to500:>9}")
    return "\n".join(out)


async def setup(bot: KoruxaBot) -> None:
    await bot.add_cog(Rates(bot))
