# The Model — Predictor

A play-money football prediction game that runs **inside your Telegram group**.
Players set a stake and tap a pick; you (admin) open matches and settle results.
Virtual **Units** only — no real money, no cash-out. It's a leaderboard game.

Server-authoritative: every balance change happens in the database inside a
transaction, so nobody can fake their cash from the client.

---

## Deploy on Railway

This is a **separate service** from the gateway (different app, different bot).

1. Put these files in a new GitHub repo: `bot.py`, `db.py`, `requirements.txt`, `Procfile`.
2. Railway → **New Project → Deploy from GitHub repo** → pick it.
3. In the same project: **New → Database → PostgreSQL**.
4. On the **bot service** → **Variables**, add:
   - `BOT_TOKEN` — @TheModelBetbot's token (BotFather → that bot → API Token)
   - `DATABASE_URL` — set as a reference: `${{Postgres.DATABASE_URL}}`
   - `ADMIN_IDS` — your Telegram user id (DM the bot `/id` once it's running to get it), comma-separated for more than one admin
5. Service → **Settings → Deploy → Start Command**: `python bot.py`
   (It's a polling worker — **don't** generate a public domain; it doesn't need a port.)

The database tables are created automatically on first boot.

## Group setup

- Add **@TheModelBetbot** to your group and make it an **admin** (so it can pin the leaderboard).
- If `/commands` don't respond in the group, BotFather → `/setprivacy` → **Disable** for this bot.

---

## Running a matchday (admin)

Run these in the group so the output lands there.

- **Open a match:**
  `/open England|France|2.10|3.40|3.20|19:00`
  Format: `Home|Away|oddsHome|oddsDraw|oddsAway|time`. Time is `HH:MM` (today, UK) or `YYYY-MM-DD HH:MM`.
- **Settle it:**
  `/settle 3 H` — result is `H`, `D` or `A` (also accepts `1`/`X`/`2`). Winners get paid instantly and a summary posts.
- **Void / refund a match:** `/void 3`
- **List matches + IDs:** `/matches`
- **Post & pin the leaderboard:** `/postleaderboard`

Betting auto-closes at each match's lock time — passed matches drop off the board on their own.

## Player commands

- `/bet` — open matches. Set a stake chip, then tap a pick (one bet per match). Confirmation pops only to them.
- `/claim` — free daily Units.
- `/balance` — cash, weekly profit, all-time rank.
- `/mybets` — open and settled slips.
- `/leaderboard` — this week's profit + all-time table.
- `/stake 500` — set default stake.

## Tuning

Edit the constants at the top of `db.py`: `START_BALANCE`, `DAILY_CLAIM`, `DEFAULT_STAKE`.
Stake chips live in `STAKE_CHIPS` in `bot.py`.
