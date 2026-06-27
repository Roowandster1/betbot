"""
The Model — Predictor
A play-money football prediction game that runs inside a Telegram group.
Players set a stake and tap a pick; admins open matches and settle results.
Virtual currency only — no real money, no cash-out.
"""
import asyncio
import html
import logging
import os
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, Router, F, BaseMiddleware
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart, CommandObject
from aiogram.types import (
    BotCommand, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message,
)

import db

CURRENCY = "Units"
STAKE_CHIPS = [5, 10, 25, 50]
LONDON = ZoneInfo("Europe/London")
ADMIN_IDS = {int(x) for x in os.environ.get("ADMIN_IDS", "").replace(" ", "").split(",") if x}

router = Router()


# ---------------- helpers ----------------
def is_admin(uid: int) -> bool:
    return uid in ADMIN_IDS


def fmt(n) -> str:
    return f"{int(n):,}"


def esc(s) -> str:
    return html.escape(str(s)) if s is not None else ""


def display_name(username, first_name) -> str:
    return "@" + username if username else esc(first_name or "Player")


def side_name(pick, home, away) -> str:
    return {"H": esc(home), "D": "Draw", "A": esc(away)}[pick]


def parse_time(s: str):
    """Accept 'HH:MM' (today, London) or 'YYYY-MM-DD HH:MM'. Returns UTC datetime or None."""
    s = s.strip()
    try:
        dt = datetime.strptime(s, "%Y-%m-%d %H:%M").replace(tzinfo=LONDON)
        return dt.astimezone(timezone.utc)
    except ValueError:
        pass
    try:
        hh, mm = s.split(":")
        local = datetime.now(LONDON).replace(hour=int(hh), minute=int(mm), second=0, microsecond=0)
        return local.astimezone(timezone.utc)
    except (ValueError, AttributeError):
        return None


RESULT_MAP = {
    "H": "H", "HOME": "H", "1": "H",
    "D": "D", "DRAW": "D", "X": "D",
    "A": "A", "AWAY": "A", "2": "A",
}


# ---------------- middleware: make sure every player has an account ----------------
class EnsureUser(BaseMiddleware):
    async def __call__(self, handler, event, data):
        u = data.get("event_from_user")
        if u and not u.is_bot:
            await db.get_or_create_user(u.id, u.username, u.first_name)
        return await handler(event, data)


# ---------------- the betting board ----------------
async def render_board():
    matches = await db.list_open_matches()
    if not matches:
        return ("🟢 <b>THE MODEL — PREDICTOR</b>\n\nNo open matches right now. Check back before kickoff.", None)

    lines = [
        "🟢 <b>THE MODEL — PREDICTOR</b>",
        "Set your stake, then tap a pick. One bet per match.",
        "",
    ]
    rows = []
    for i, m in enumerate(matches, 1):
        kt = m["locks_at"].astimezone(LONDON).strftime("%a %H:%M")
        lines.append(f"{i}. <b>{esc(m['home'])} v {esc(m['away'])}</b> · locks {kt}")
        rows.append([
            InlineKeyboardButton(text=f"{m['home'][:12]} {m['odds_h']:.2f}", callback_data=f"bet:{m['id']}:H"),
            InlineKeyboardButton(text=f"Draw {m['odds_d']:.2f}", callback_data=f"bet:{m['id']}:D"),
            InlineKeyboardButton(text=f"{m['away'][:12]} {m['odds_a']:.2f}", callback_data=f"bet:{m['id']}:A"),
        ])
    rows.append([InlineKeyboardButton(text=f"Stake {fmt(c)}", callback_data=f"stk:{c}") for c in STAKE_CHIPS])
    return ("\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows))


async def render_leaderboard():
    weekly = await db.leaderboard_weekly(10)
    alltime = await db.leaderboard_alltime(10)
    medals = ["🥇", "🥈", "🥉"]
    out = ["🏆 <b>THE MODEL — LEADERBOARD</b>", "", "<b>This week</b>"]
    if weekly:
        for i, r in enumerate(weekly):
            tag = medals[i] if i < 3 else f"{i + 1}."
            sign = "+" if r["wk"] >= 0 else ""
            out.append(f"{tag} {display_name(r['username'], r['first_name'])} — {sign}{fmt(r['wk'])}")
    else:
        out.append("No bets settled yet this week.")
    out.append("\n<b>All-time</b>")
    for i, r in enumerate(alltime):
        tag = medals[i] if i < 3 else f"{i + 1}."
        out.append(f"{tag} {display_name(r['username'], r['first_name'])} — {fmt(r['balance'])}")
    return "\n".join(out)


# ---------------- player commands ----------------
@router.message(CommandStart())
async def cmd_start(m: Message):
    u = await db.get_user(m.from_user.id)
    await m.answer(
        "⚽ <b>The Model — Predictor</b>\n\n"
        f"You've got <b>{fmt(u['balance'])} {CURRENCY}</b> to play with — fake money, real fixtures.\n\n"
        "• /bet — open matches &amp; place picks\n"
        f"• /claim — grab {fmt(db.DAILY_CLAIM)} free {CURRENCY} every day\n"
        "• /balance — your cash &amp; rank\n"
        "• /leaderboard — who's on top\n\n"
        "No real money, no cash-out — it's a leaderboard game. Good luck."
    )


@router.message(Command("bet", "play"))
async def cmd_bet(m: Message):
    text, kb = await render_board()
    await m.answer(text, reply_markup=kb)


@router.message(Command("balance"))
async def cmd_balance(m: Message):
    u = await db.get_user(m.from_user.id)
    wk = await db.weekly_profit(m.from_user.id)
    rank = await db.user_rank(m.from_user.id)
    sign = "+" if wk >= 0 else ""
    await m.answer(
        f"💰 <b>{fmt(u['balance'])} {CURRENCY}</b>\n"
        f"This week: {sign}{fmt(wk)} · Stake: {fmt(u['default_stake'])}\n"
        f"Rank: #{rank} all-time"
    )


@router.message(Command("stake"))
async def cmd_stake(m: Message, command: CommandObject):
    raw = (command.args or "").strip().replace(",", "")
    if not raw.isdigit() or int(raw) < 1:
        return await m.answer("Usage: <code>/stake 500</code>")
    amount = int(raw)
    await db.set_stake(m.from_user.id, amount)
    await m.answer(f"Stake set to <b>{fmt(amount)} {CURRENCY}</b>.")


@router.message(Command("mybets"))
async def cmd_mybets(m: Message):
    rows = await db.list_user_bets(m.from_user.id)
    if not rows:
        return await m.answer("No bets yet. /bet to get started.")
    open_b = [r for r in rows if r["status"] == "open"]
    done_b = [r for r in rows if r["status"] != "open"][:5]
    out = ["🎟 <b>Your bets</b>"]
    if open_b:
        out.append("\n<b>Open</b>")
        for r in open_b:
            s = side_name(r["pick"], r["home"], r["away"])
            out.append(f"• {esc(r['home'])} v {esc(r['away'])} — {s} @{r['odds']:.2f} · {fmt(r['stake'])}")
    if done_b:
        out.append("\n<b>Recent</b>")
        for r in done_b:
            label = f"{esc(r['home'])} v {esc(r['away'])}"
            if r["status"] == "won":
                out.append(f"• ✅ {label} → +{fmt(r['payout'] - r['stake'])}")
            elif r["status"] == "void":
                out.append(f"• ↩️ {label} — voided, refunded")
            else:
                out.append(f"• ❌ {label} → -{fmt(r['stake'])}")
    await m.answer("\n".join(out))


@router.message(Command("leaderboard", "top"))
async def cmd_leaderboard(m: Message):
    await m.answer(await render_leaderboard())


@router.message(Command("claim", "daily"))
async def cmd_claim(m: Message):
    status, a, b = await db.claim(m.from_user.id)
    if status == "ok":
        await m.answer(f"🎁 +{fmt(a)} {CURRENCY} claimed! Balance: <b>{fmt(b)} {CURRENCY}</b>")
    else:
        hrs = int(a.total_seconds() // 3600)
        mins = int((a.total_seconds() % 3600) // 60)
        await m.answer(f"⏳ Already claimed — back in {hrs}h {mins}m. Balance: {fmt(b)} {CURRENCY}")


@router.message(Command("help"))
async def cmd_help(m: Message):
    await m.answer(
        "⚽ <b>The Model — Predictor</b>\n\n"
        f"Play-money predictions on real fixtures. Everyone starts with {fmt(db.START_BALANCE)} {CURRENCY}.\n\n"
        "<b>How to play</b>\n"
        "• /bet — see open matches. Set a stake, then tap a pick (one bet per match).\n"
        "• Win → your stake pays at the odds. Lose → the stake's gone.\n"
        f"• /claim — {fmt(db.DAILY_CLAIM)} free {CURRENCY} every 24h.\n"
        "• /leaderboard — weekly profit + all-time table.\n\n"
        "It's a leaderboard game — virtual currency only, no real money and no cash-out."
    )


# ---------------- callbacks (the in-group taps) ----------------
@router.callback_query(F.data.startswith("stk:"))
async def cb_stake(c: CallbackQuery):
    amount = int(c.data.split(":")[1])
    await db.set_stake(c.from_user.id, amount)
    await c.answer(f"Stake set to {fmt(amount)} {CURRENCY}")


@router.callback_query(F.data.startswith("bet:"))
async def cb_bet(c: CallbackQuery):
    _, mid, pick = c.data.split(":")
    res = await db.place_bet(c.from_user.id, int(mid), pick)
    status = res[0]
    if status == "ok":
        _, stake, odds, newbal, m = res
        s = {"H": m["home"], "D": "Draw", "A": m["away"]}[pick]
        await c.answer(f"✅ {fmt(stake)} on {s} @{odds:.2f}\nBalance: {fmt(newbal)} {CURRENCY}", show_alert=True)
    elif status == "insufficient":
        _, stake, bal = res
        await c.answer(
            f"❌ Not enough {CURRENCY} (need {fmt(stake)}, you have {fmt(bal)}).\nTry /claim or lower your stake.",
            show_alert=True,
        )
    elif status == "already":
        await c.answer("You've already backed this match. Pick another.", show_alert=True)
    else:  # closed | locked
        await c.answer("⛔ Betting is closed for this match.", show_alert=True)


# ---------------- admin: run a matchday ----------------
@router.message(Command("open"))
async def cmd_open(m: Message, command: CommandObject):
    if not is_admin(m.from_user.id):
        return await m.answer("Admins only.")
    parts = [p.strip() for p in (command.args or "").split("|")]
    if len(parts) != 6:
        return await m.answer(
            "Usage:\n<code>/open Home|Away|oddsH|oddsD|oddsA|HH:MM</code>\n"
            "Example:\n<code>/open England|France|2.10|3.40|3.20|19:00</code>"
        )
    home, away, sh, sd, sa, stime = parts
    try:
        oh, od, oa = float(sh), float(sd), float(sa)
    except ValueError:
        return await m.answer("Odds must be numbers, e.g. 2.10")
    locks = parse_time(stime)
    if not locks:
        return await m.answer("Time must be <code>HH:MM</code> (today) or <code>YYYY-MM-DD HH:MM</code>.")
    mid = await db.open_match(home, away, oh, od, oa, locks)
    await m.answer(
        f"✅ Match #{mid} open\n<b>{esc(home)} v {esc(away)}</b>\n"
        f"{oh:.2f} / {od:.2f} / {oa:.2f} · locks {locks.astimezone(LONDON):%a %H:%M}"
    )
    text, kb = await render_board()
    await m.answer(text, reply_markup=kb)


@router.message(Command("settle"))
async def cmd_settle(m: Message, command: CommandObject):
    if not is_admin(m.from_user.id):
        return await m.answer("Admins only.")
    parts = (command.args or "").split()
    if len(parts) != 2 or not parts[0].isdigit():
        return await m.answer("Usage: <code>/settle &lt;id&gt; &lt;H|D|A&gt;</code>  (also accepts 1/X/2)")
    result = RESULT_MAP.get(parts[1].upper())
    if not result:
        return await m.answer("Result must be H, D or A (or 1/X/2).")
    status, match, winners, losers = await db.settle_match(int(parts[0]), result)
    if status == "notfound":
        return await m.answer("No match with that ID.")
    if status == "already":
        return await m.answer("That match is already settled.")
    s = side_name(result, match["home"], match["away"])
    out = [
        f"🏁 <b>#{match['id']} {esc(match['home'])} v {esc(match['away'])}</b> → {s}",
        f"{len(winners)} won · {losers} lost",
    ]
    if winners:
        top = max(winners, key=lambda w: w["payout"])
        out.append(f"Top win: {display_name(top['username'], top['first_name'])} +{fmt(top['payout'] - top['stake'])} {CURRENCY}")
    out.append("\n/leaderboard to see the table.")
    await m.answer("\n".join(out))


@router.message(Command("void"))
async def cmd_void(m: Message, command: CommandObject):
    if not is_admin(m.from_user.id):
        return await m.answer("Admins only.")
    parts = (command.args or "").split()
    if len(parts) != 1 or not parts[0].isdigit():
        return await m.answer("Usage: <code>/void &lt;id&gt;</code>")
    status, n = await db.void_match(int(parts[0]))
    if status == "notfound":
        return await m.answer("No match with that ID.")
    if status == "settled":
        return await m.answer("Can't void a settled match.")
    await m.answer(f"↩️ Match #{parts[0]} voided. {n} bet(s) refunded.")


@router.message(Command("matches"))
async def cmd_matches(m: Message):
    rows = await db.list_matches()
    if not rows:
        return await m.answer("No matches yet.")
    out = ["📋 <b>Matches</b>"]
    for r in rows:
        kt = r["locks_at"].astimezone(LONDON).strftime("%a %H:%M")
        label = f"#{r['id']} {esc(r['home'])} v {esc(r['away'])}"
        if r["status"] == "settled":
            res = side_name(r["result"], r["home"], r["away"]) if r["result"] else "?"
            out.append(f"{label} — ✅ settled ({res})")
        elif r["status"] == "void":
            out.append(f"{label} — ↩️ void")
        else:
            out.append(f"{label} — {r['odds_h']:.2f}/{r['odds_d']:.2f}/{r['odds_a']:.2f} · locks {kt}")
    await m.answer("\n".join(out))


@router.message(Command("postleaderboard"))
async def cmd_postleaderboard(m: Message):
    if not is_admin(m.from_user.id):
        return await m.answer("Admins only.")
    msg = await m.answer(await render_leaderboard())
    try:
        await m.bot.pin_chat_message(m.chat.id, msg.message_id, disable_notification=True)
    except Exception:
        pass


@router.message(Command("id"))
async def cmd_id(m: Message):
    await m.answer(f"Your ID: <code>{m.from_user.id}</code>\nChat ID: <code>{m.chat.id}</code>")


# ---------------- startup ----------------
async def set_commands(bot: Bot):
    await bot.set_my_commands([
        BotCommand(command="bet", description="Open matches & place picks"),
        BotCommand(command="balance", description="Your Units, week profit & rank"),
        BotCommand(command="mybets", description="Your open & settled bets"),
        BotCommand(command="leaderboard", description="Top players"),
        BotCommand(command="claim", description="Free daily Units"),
        BotCommand(command="stake", description="Set your stake, e.g. /stake 500"),
        BotCommand(command="help", description="How it works"),
    ])


async def main():
    logging.basicConfig(level=logging.INFO)
    await db.init()
    bot = Bot(os.environ["BOT_TOKEN"], default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.update.middleware(EnsureUser())
    dp.include_router(router)
    await set_commands(bot)
    await bot.delete_webhook(drop_pending_updates=True)
    logging.info("The Model — Predictor is live.")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
