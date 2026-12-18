"""Static catalogue of Koruxa target/resource-target/monster names, by skill.

Seeds /nodewatch-add's autocomplete immediately instead of only filling in as
real node-event pings trickle in over time (bot/cogs/nodewatch.py "seen"
cache). Crawled from the wiki the same honest, robots-compliant way as
bot/wiki_cache.py (same user agent, same rate limit) — kept in its own module
because it reads a different page shape (skill target headings, monster
<h1> titles) than item pages, not because the legitimacy story differs.

Skill pages list every target (both the plain Targets tab and the themed
Resource Targets tab — e.g. Thieving's Fisherman's Hut/Lumberyard/Prospector's
Camp/Herbalist's Stall/Runescribe's Satchel) as "<h2>Name <span
class='lvtag'>Lv N</span></h2>" headings. There's no per-skill "Combat" wiki
page; monster names (one page each under /wiki/monsters/) are catalogued
under "Combat" instead, matching the node-event pings' skill label.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any

import aiohttp

from .wiki_cache import BASE, REQUEST_DELAY, SITEMAP, USER_AGENT, _clean

log = logging.getLogger(__name__)

CATALOG_KEY = "node_catalog"  # bot_state {skill: [{"name": str, "level": int|None}, ...]}

_SKILL_RE = re.compile(r"/wiki/skills/([a-z0-9_]+)\.html", re.I)
_MONSTER_RE = re.compile(r"/wiki/monsters/([a-z0-9_]+)\.html", re.I)
_H1 = re.compile(r"<h1\b[^>]*>(.*?)</h1>", re.I | re.S)
_H2 = re.compile(r"<h2\b[^>]*>(.*?)</h2>", re.I | re.S)
_LVTAG = re.compile(r"<span class=\"lvtag\">\s*Lv\s*([0-9]+)\s*</span>", re.I)
_LVTAG_ANY = re.compile(r"<span class=\"lvtag\">.*?</span>", re.I | re.S)
_TD_LV_ROW = re.compile(r"<td class=\"lv\">\s*([0-9]+)\s*</td>\s*<td>(.*?)</td>", re.I | re.S)
_COMBAT_LEVEL = re.compile(r"<th>\s*Combat level\s*</th>\s*<td>(.*?)</td>", re.I | re.S)
_NUM = re.compile(r"([0-9][0-9,]*)")


def parse_skill_targets(page: str) -> list[dict[str, Any]]:
    """Every target/action + level on a skill page, covering both page shapes
    the wiki uses: "<h2>Name <span class='lvtag'>Lv N</span></h2>" headings
    (Thieving's Targets/Resource Targets tabs) and "<td class='lv'>N</td>
    <td>Name</td>" action-table rows (Woodcutting/Mining/.../Farming's
    per-tab tables, Magic's spell table) — lets /nodewatch-tier filter to
    higher-level nodes regardless of which shape a given skill's page uses."""
    targets = []
    for h2 in _H2.findall(page):
        lvm = _LVTAG.search(h2)
        level = int(lvm.group(1)) if lvm else None
        name = _clean(_LVTAG_ANY.sub("", h2))
        if name:
            targets.append({"name": name, "level": level})
    for level_raw, name_raw in _TD_LV_ROW.findall(page):
        name = _clean(name_raw)
        if name:
            targets.append({"name": name, "level": int(level_raw)})
    return targets


def parse_monster(page: str) -> dict[str, Any] | None:
    m = _H1.search(page)
    if not m:
        return None
    name = _clean(m.group(1))
    if not name:
        return None
    lvm = _COMBAT_LEVEL.search(page)
    level = None
    if lvm:
        num = _NUM.search(lvm.group(1))
        level = int(num.group(1).replace(",", "")) if num else None
    return {"name": name, "level": level}


def best_node_level(catalog: dict[str, list[dict[str, Any]]], skill: str, current_level: int) -> int | None:
    """The highest node/monster level in `skill` the player can currently train
    at (<= current_level) — the one worth pinging for as they level up — or the
    skill's lowest level if they haven't reached any tier yet. None if the
    skill has no levelled nodes at all."""
    levels = sorted({row["level"] for row in catalog.get(skill, []) if row.get("level") is not None})
    if not levels:
        return None
    eligible = [lv for lv in levels if lv <= current_level]
    return eligible[-1] if eligible else levels[0]


def level_of(catalog: dict[str, list[dict[str, Any]]], skill: str, name: str) -> int | None:
    """The catalogued level for a node name, within `skill` if known there, else
    any skill (node-event skill labels aren't guaranteed to match our skill keys)."""
    name_cf = name.casefold()
    rows = catalog.get(skill, [])
    for row in rows:
        if row["name"].casefold() == name_cf and row.get("level") is not None:
            return row["level"]
    for rows in catalog.values():
        for row in rows:
            if row["name"].casefold() == name_cf and row.get("level") is not None:
                return row["level"]
    return None


async def _sitemap_urls(session: aiohttp.ClientSession) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    async with session.get(SITEMAP, timeout=aiohttp.ClientTimeout(total=30)) as resp:
        xml = await resp.text()
    skills, seen_s = [], set()
    for m in _SKILL_RE.finditer(xml):
        key = m.group(1).lower()
        if key not in seen_s:
            seen_s.add(key)
            skills.append((key, f"{BASE}/wiki/skills/{key}.html"))
    monsters, seen_m = [], set()
    for m in _MONSTER_RE.finditer(xml):
        key = m.group(1).lower()
        if key not in seen_m:
            seen_m.add(key)
            monsters.append((key, f"{BASE}/wiki/monsters/{key}.html"))
    return skills, monsters


async def sync(db) -> dict[str, Any]:
    """Crawl every skill + monster page and rebuild bot_state 'node_catalog'."""
    catalog: dict[str, list[dict[str, Any]]] = {}
    fetched = errors = 0
    async with aiohttp.ClientSession(headers={"user-agent": USER_AGENT}) as session:
        skills, monsters = await _sitemap_urls(session)
        for key, url in skills:
            try:
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=20)) as resp:
                    if resp.status == 200:
                        targets = parse_skill_targets(await resp.text())
                        by_name = {t["name"].casefold(): t for t in targets}
                        catalog[key.title()] = sorted(by_name.values(), key=lambda t: t["name"])
                        fetched += 1
                    else:
                        errors += 1
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                errors += 1
                log.warning("node_catalog skill fetch failed for %s: %s", key, e)
            await asyncio.sleep(REQUEST_DELAY)

        combat: dict[str, dict[str, Any]] = {}
        for key, url in monsters:
            try:
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=20)) as resp:
                    if resp.status == 200:
                        row = parse_monster(await resp.text())
                        if row:
                            combat[row["name"].casefold()] = row
                        fetched += 1
                    else:
                        errors += 1
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                errors += 1
                log.warning("node_catalog monster fetch failed for %s: %s", key, e)
            await asyncio.sleep(REQUEST_DELAY)
        if combat:
            catalog["Combat"] = sorted(combat.values(), key=lambda t: t["name"])

    await db.set_state(CATALOG_KEY, catalog)
    total_names = sum(len(v) for v in catalog.values())
    log.info("node_catalog sync done: %d skills, %d names, %d pages fetched, %d errors",
              len(catalog), total_names, fetched, errors)
    return {"skills": len(catalog), "names": total_names, "fetched": fetched, "errors": errors}


async def get(db) -> dict[str, list[dict[str, Any]]]:
    raw = await db.get_state(CATALOG_KEY) or {}
    # Back-compat: the pre-level-tracking catalogue stored bare name strings.
    return {skill: [(row if isinstance(row, dict) else {"name": row, "level": None}) for row in rows]
            for skill, rows in raw.items()}
