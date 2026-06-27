"""
Database layer for The Model — Predictor.
All balance changes go through here, inside transactions, so the currency is
server-authoritative and can't be faked from the client.
"""
import os
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import asyncpg

POOL: asyncpg.Pool | None = None
LONDON = ZoneInfo("Europe/London")

# --- game constants (edit to taste) ---
START_BALANCE = 100
DAILY_CLAIM = 5
DEFAULT_STAKE = 10

DDL = """
CREATE TABLE IF NOT EXISTS users (
    user_id       BIGINT PRIMARY KEY,
    username      TEXT,
    first_name    TEXT,
    balance       BIGINT NOT NULL DEFAULT 100,
    default_stake BIGINT NOT NULL DEFAULT 10,
    last_claim_at TIMESTAMPTZ,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS matches (
    id         SERIAL PRIMARY KEY,
    home       TEXT NOT NULL,
    away       TEXT NOT NULL,
    odds_h     DOUBLE PRECISION NOT NULL,
    odds_d     DOUBLE PRECISION NOT NULL,
    odds_a     DOUBLE PRECISION NOT NULL,
    locks_at   TIMESTAMPTZ NOT NULL,
    status     TEXT NOT NULL DEFAULT 'open',   -- open | settled | void
    result     CHAR(1),                        -- H | D | A
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS bets (
    id         SERIAL PRIMARY KEY,
    user_id    BIGINT NOT NULL REFERENCES users(user_id),
    match_id   INTEGER NOT NULL REFERENCES matches(id),
    pick       CHAR(1) NOT NULL,               -- H | D | A
    stake      BIGINT NOT NULL,
    odds       DOUBLE PRECISION NOT NULL,
    status     TEXT NOT NULL DEFAULT 'open',    -- open | won | lost | void
    payout     BIGINT NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (user_id, match_id)
);
CREATE TABLE IF NOT EXISTS ledger (
    id         SERIAL PRIMARY KEY,
    user_id    BIGINT NOT NULL REFERENCES users(user_id),
    delta      BIGINT NOT NULL,
    reason     TEXT NOT NULL,                   -- signup | claim | bet | win | void
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_ledger_user_time ON ledger(user_id, created_at);
CREATE INDEX IF NOT EXISTS idx_bets_match ON bets(match_id);
"""


async def init():
    global POOL
    POOL = await asyncpg.create_pool(os.environ["DATABASE_URL"], min_size=1, max_size=5)
    async with POOL.acquire() as con:
        await con.execute(DDL)


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def week_start_utc() -> datetime:
    """Monday 00:00 Europe/London, as UTC — the rolling window for the weekly board."""
    local = datetime.now(LONDON)
    monday = (local - timedelta(days=local.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return monday.astimezone(timezone.utc)


# ---------------- users ----------------
async def get_or_create_user(user_id, username, first_name):
    async with POOL.acquire() as con:
        async with con.transaction():
            row = await con.fetchrow(
                """
                INSERT INTO users (user_id, username, first_name, balance, default_stake)
                VALUES ($1, $2, $3, $4, $5)
                ON CONFLICT (user_id) DO UPDATE
                    SET username = EXCLUDED.username, first_name = EXCLUDED.first_name
                RETURNING *, (xmax = 0) AS inserted
                """,
                user_id, username, first_name, START_BALANCE, DEFAULT_STAKE,
            )
            if row["inserted"]:
                await con.execute(
                    "INSERT INTO ledger (user_id, delta, reason) VALUES ($1, $2, 'signup')",
                    user_id, START_BALANCE,
                )
            return row


async def get_user(user_id):
    return await POOL.fetchrow("SELECT * FROM users WHERE user_id = $1", user_id)


async def set_stake(user_id, amount):
    await POOL.execute("UPDATE users SET default_stake = $1 WHERE user_id = $2", amount, user_id)


async def claim(user_id):
    async with POOL.acquire() as con:
        async with con.transaction():
            u = await con.fetchrow("SELECT * FROM users WHERE user_id = $1 FOR UPDATE", user_id)
            now = now_utc()
            if u["last_claim_at"] is not None:
                ready = u["last_claim_at"] + timedelta(hours=24)
                if now < ready:
                    return ("wait", ready - now, u["balance"])
            await con.execute(
                "UPDATE users SET balance = balance + $1, last_claim_at = $2 WHERE user_id = $3",
                DAILY_CLAIM, now, user_id,
            )
            await con.execute(
                "INSERT INTO ledger (user_id, delta, reason) VALUES ($1, $2, 'claim')",
                user_id, DAILY_CLAIM,
            )
            return ("ok", DAILY_CLAIM, u["balance"] + DAILY_CLAIM)


async def user_rank(user_id):
    return await POOL.fetchval(
        "SELECT COUNT(*) + 1 FROM users WHERE balance > (SELECT balance FROM users WHERE user_id = $1)",
        user_id,
    )


async def weekly_profit(user_id):
    v = await POOL.fetchval(
        """
        SELECT COALESCE(SUM(delta), 0) FROM ledger
        WHERE user_id = $1 AND created_at >= $2 AND reason IN ('bet', 'win', 'void')
        """,
        user_id, week_start_utc(),
    )
    return int(v or 0)


# ---------------- matches ----------------
async def open_match(home, away, oh, od, oa, locks_at):
    return await POOL.fetchval(
        """
        INSERT INTO matches (home, away, odds_h, odds_d, odds_a, locks_at)
        VALUES ($1, $2, $3, $4, $5, $6) RETURNING id
        """,
        home, away, oh, od, oa, locks_at,
    )


async def list_open_matches():
    return await POOL.fetch(
        "SELECT * FROM matches WHERE status = 'open' AND locks_at > $1 ORDER BY locks_at, id",
        now_utc(),
    )


async def list_matches(limit=25):
    return await POOL.fetch("SELECT * FROM matches ORDER BY created_at DESC LIMIT $1", limit)


# ---------------- bets ----------------
async def place_bet(user_id, match_id, pick):
    async with POOL.acquire() as con:
        async with con.transaction():
            m = await con.fetchrow("SELECT * FROM matches WHERE id = $1 FOR UPDATE", match_id)
            if not m or m["status"] != "open":
                return ("closed",)
            if m["locks_at"] <= now_utc():
                return ("locked",)
            u = await con.fetchrow("SELECT * FROM users WHERE user_id = $1 FOR UPDATE", user_id)
            stake = u["default_stake"]
            if stake > u["balance"]:
                return ("insufficient", stake, u["balance"])
            dup = await con.fetchval(
                "SELECT 1 FROM bets WHERE user_id = $1 AND match_id = $2", user_id, match_id
            )
            if dup:
                return ("already",)
            odds = {"H": m["odds_h"], "D": m["odds_d"], "A": m["odds_a"]}[pick]
            await con.execute(
                "INSERT INTO bets (user_id, match_id, pick, stake, odds) VALUES ($1, $2, $3, $4, $5)",
                user_id, match_id, pick, stake, odds,
            )
            await con.execute("UPDATE users SET balance = balance - $1 WHERE user_id = $2", stake, user_id)
            await con.execute(
                "INSERT INTO ledger (user_id, delta, reason) VALUES ($1, $2, 'bet')", user_id, -stake
            )
            return ("ok", stake, odds, u["balance"] - stake, m)


async def list_user_bets(user_id, limit=20):
    return await POOL.fetch(
        """
        SELECT b.*, m.home, m.away FROM bets b
        JOIN matches m ON m.id = b.match_id
        WHERE b.user_id = $1 ORDER BY b.created_at DESC LIMIT $2
        """,
        user_id, limit,
    )


# ---------------- settlement ----------------
async def settle_match(match_id, result):
    async with POOL.acquire() as con:
        async with con.transaction():
            m = await con.fetchrow("SELECT * FROM matches WHERE id = $1 FOR UPDATE", match_id)
            if not m:
                return ("notfound", None, [], 0)
            if m["status"] == "settled":
                return ("already", m, [], 0)
            bets = await con.fetch(
                """
                SELECT b.id, b.user_id, b.pick, b.stake, b.odds, u.username, u.first_name
                FROM bets b JOIN users u ON u.user_id = b.user_id
                WHERE b.match_id = $1 AND b.status = 'open' FOR UPDATE OF b
                """,
                match_id,
            )
            winners, losers = [], 0
            for b in bets:
                if b["pick"] == result:
                    payout = int(round(b["stake"] * b["odds"]))
                    await con.execute(
                        "UPDATE users SET balance = balance + $1 WHERE user_id = $2", payout, b["user_id"]
                    )
                    await con.execute(
                        "INSERT INTO ledger (user_id, delta, reason) VALUES ($1, $2, 'win')",
                        b["user_id"], payout,
                    )
                    await con.execute("UPDATE bets SET status = 'won', payout = $1 WHERE id = $2", payout, b["id"])
                    winners.append({
                        "user_id": b["user_id"], "username": b["username"],
                        "first_name": b["first_name"], "stake": b["stake"], "payout": payout,
                    })
                else:
                    await con.execute("UPDATE bets SET status = 'lost', payout = 0 WHERE id = $1", b["id"])
                    losers += 1
            await con.execute("UPDATE matches SET status = 'settled', result = $1 WHERE id = $2", result, match_id)
            return ("ok", m, winners, losers)


async def void_match(match_id):
    async with POOL.acquire() as con:
        async with con.transaction():
            m = await con.fetchrow("SELECT * FROM matches WHERE id = $1 FOR UPDATE", match_id)
            if not m:
                return ("notfound", 0)
            if m["status"] == "settled":
                return ("settled", 0)
            bets = await con.fetch(
                "SELECT * FROM bets WHERE match_id = $1 AND status = 'open' FOR UPDATE", match_id
            )
            for b in bets:
                await con.execute(
                    "UPDATE users SET balance = balance + $1 WHERE user_id = $2", b["stake"], b["user_id"]
                )
                await con.execute(
                    "INSERT INTO ledger (user_id, delta, reason) VALUES ($1, $2, 'void')",
                    b["user_id"], b["stake"],
                )
                await con.execute("UPDATE bets SET status = 'void', payout = 0 WHERE id = $1", b["id"])
            await con.execute("UPDATE matches SET status = 'void' WHERE id = $1", match_id)
            return ("ok", len(bets))


# ---------------- leaderboards ----------------
async def leaderboard_alltime(limit=10):
    return await POOL.fetch(
        "SELECT user_id, username, first_name, balance FROM users ORDER BY balance DESC, user_id LIMIT $1",
        limit,
    )


async def leaderboard_weekly(limit=10):
    return await POOL.fetch(
        """
        SELECT u.user_id, u.username, u.first_name, COALESCE(SUM(l.delta), 0)::bigint AS wk
        FROM users u
        JOIN ledger l ON l.user_id = u.user_id
            AND l.created_at >= $1 AND l.reason IN ('bet', 'win', 'void')
        GROUP BY u.user_id, u.username, u.first_name
        ORDER BY wk DESC
        LIMIT $2
        """,
        week_start_utc(), limit,
    )
