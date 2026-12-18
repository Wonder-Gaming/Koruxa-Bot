"""Scratch: re-pull Wonder's /me/actions and rank every unlocked action by mastery XP/h.

Run inside the bot image:
  docker run --rm --env-file .env -v "$HOME/discord-bot:/app" -w /app \
    discord-bot:latest python scripts/mastery_rank.py [username]
"""
import asyncio
import os
import sys

from bot.api import KoruxaAPI
from bot.config import load_config
from bot.crypto import TokenCipher
from bot.db import Database
from bot.cogs.rates import apply_unlock_fix, read_boosts, top_mastery_rows, Scenario
from bot.skills import skill_label


async def main() -> None:
    who = (sys.argv[1] if len(sys.argv) > 1 else "wonder").lower()
    cfg = load_config()
    db = Database(os.path.join(cfg.data_dir, "bot.db"))
    await db.connect()
    cipher = TokenCipher(cfg.encryption_key)
    links = await db.list_links()
    link = next((l for l in links if (l.username or "").lower() == who), None)
    if link is None:
        print("no link for", who, "— have:", sorted({(l.username or "?") for l in links}))
        return
    token = cipher.decrypt(link.token_enc)
    api = KoruxaAPI()
    await api.start()
    try:
        data = await api.get(token, "me/actions", {}, fresh=True)
        me = await api.get(token, "me", fresh=True)
    finally:
        await api.close()

    apply_unlock_fix(data, me)
    boosts = read_boosts(me)
    total = len([a for a in data.get("actions") or [] if isinstance(a, dict) and a.get("unlocked")])

    for title, sc in (("PERMANENT (no wells/buffs/brew)", Scenario(False, False, False, 0, 0)),
                      ("WITH wells+buffs", Scenario(True, True, False, 0, 0))):
        rows = top_mastery_rows(data, boosts, sc)
        print(f"\n===== {title} — top 30 of {total} unlocked =====")
        print(f"{'#':>2}  {'skill':<12} {'action':<26} {'dur(s)':>7} {'mXP/cyc':>9} {'mXP/h':>12}  h→500")
        for i, (a, dur, rate) in enumerate(rows[:30], 1):
            sk = skill_label(str(a.get("skill") or ""))
            name = str(a.get("label") or a.get("name") or a.get("action") or "?")
            per = float(a.get("mastery_xp_per_cycle") or 0)
            h500 = (1.30e9 / rate) if rate else 0
            print(f"{i:>2}  {sk:<12.12} {name:<26.26} {dur/1000:>7.2f} {per:>9,.0f} {rate:>12,.0f}  {h500:>5.1f}")


asyncio.run(main())
