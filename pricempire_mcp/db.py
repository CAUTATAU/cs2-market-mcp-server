"""SQLite storage shared by every process (Claude Desktop, Claude Code, Task Scheduler)."""
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS call_ledger(
  id INTEGER PRIMARY KEY, ts_utc TEXT NOT NULL, endpoint TEXT NOT NULL, params_json TEXT,
  reason TEXT, status INTEGER, ms INTEGER, bytes INTEGER, rl_headers_json TEXT);
CREATE INDEX IF NOT EXISTS ix_ledger_ts ON call_ledger(ts_utc);
CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS probe_log(ts TEXT, endpoint TEXT, request_json TEXT, status INTEGER, headers_json TEXT, excerpt TEXT);
CREATE TABLE IF NOT EXISTS snapshots(
  id INTEGER PRIMARY KEY, ts_utc TEXT, currency TEXT, fx_usd_brl REAL, item_count INTEGER, bytes INTEGER, parse_ms INTEGER);
CREATE TABLE IF NOT EXISTS items(
  id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, cls TEXT, stattrak INTEGER, souvenir INTEGER,
  wear TEXT, pattern_sensitive INTEGER);
CREATE TABLE IF NOT EXISTS latest(
  item_id INTEGER, provider TEXT, price_c INTEGER, count INTEGER,
  avg7 INTEGER, avg30 INTEGER, avg60 INTEGER, avg90 INTEGER,
  med7 INTEGER, med30 INTEGER, med60 INTEGER, med90 INTEGER, updated_at TEXT,
  PRIMARY KEY(item_id, provider)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS daily(
  day TEXT, item_id INTEGER, ask_c INTEGER, ask_count INTEGER, skins_c INTEGER, skins_count INTEGER,
  PRIMARY KEY(item_id, day)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS fx(day TEXT PRIMARY KEY, usd_brl REAL, source TEXT);
CREATE TABLE IF NOT EXISTS server_lists(fetched_at TEXT, kind TEXT, period TEXT, rank INTEGER, name TEXT,
  current_price REAL, old_price REAL, pct REAL);
CREATE TABLE IF NOT EXISTS trades(
  id INTEGER PRIMARY KEY, ts TEXT, side TEXT CHECK(side IN ('buy','sell')), item_id INTEGER, qty INTEGER,
  unit_price REAL, currency TEXT, fx_brl REAL, unit_usd REAL, market TEXT, fee_pct REAL, funding_pct REAL,
  fixed_brl REAL, buff_ask_usd REAL, note TEXT);
CREATE TABLE IF NOT EXISTS market_obs(
  ts TEXT, day TEXT, market TEXT, item_id INTEGER, usd REAL, buff_usd REAL, buff_m7 REAL, src TEXT,
  PRIMARY KEY(market, item_id, day));
CREATE TABLE IF NOT EXISTS est_check(  -- what the model predicted just before a real price arrived
  ts TEXT, market TEXT, item_id INTEGER, real_usd REAL, pred_usd REAL, pred_src TEXT);
CREATE TABLE IF NOT EXISTS inventory(
  assetid TEXT PRIMARY KEY, item_id INTEGER, name TEXT, tradable INTEGER, marketable INTEGER,
  protected_until TEXT, imported_at TEXT);
CREATE TABLE IF NOT EXISTS alerts(
  id INTEGER PRIMARY KEY, item_id INTEGER, op TEXT CHECK(op IN ('below','above')), price_usd REAL,
  created_at TEXT, fired_at TEXT, fired_price_usd REAL, seen INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS verdict_log(
  ts TEXT, item_id INTEGER, tool TEXT, verdict TEXT, score INTEGER, ask_c INTEGER, inputs_json TEXT);
"""


EXEMPLAR_COLS = (("float_val", "REAL"), ("seed", "INTEGER"), ("phase", "TEXT"))


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def parse_ts(s: str | None) -> datetime | None:
    if not s or not isinstance(s, str):
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:  # untrusted API strings: treat garbage as "unknown time"
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def connect(path: Path | None = None) -> sqlite3.Connection:
    path = path or config.DATA_DIR / "data.sqlite"
    path.parent.mkdir(parents=True, exist_ok=True)
    # isolation_level=None: we issue BEGIN IMMEDIATE ourselves where cross-process atomicity matters.
    conn = sqlite3.connect(path, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.executescript(SCHEMA)
    have = {r[1] for r in conn.execute("PRAGMA table_info(trades)")}
    for col, typ in EXEMPLAR_COLS:  # exemplar fields added after the first release: old databases need the ALTER
        if col not in have:
            try:
                conn.execute(f"ALTER TABLE trades ADD COLUMN {col} {typ}")
            except sqlite3.OperationalError:  # another process added it between our check and the ALTER
                pass
    return conn


def kv_get(conn, key, default=None):
    row = conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else default


def kv_set(conn, key, value):
    if value is None:
        conn.execute("DELETE FROM kv WHERE key=?", (key,))
    else:
        conn.execute("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (key, json.dumps(value)))
