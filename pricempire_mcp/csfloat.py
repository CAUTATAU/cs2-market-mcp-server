"""On-demand CSFloat lowest-listing lookup (one skin per call, started by the user's request).

Terms: only a single skin per call, triggered by the user; the API key controls the whole CSFloat account,
so it is read from the environment on every call and never logged, stored or shown."""
import os
from datetime import timedelta

import httpx

from . import analysis, snapshot
from .db import iso, kv_get, kv_set, parse_ts, utcnow

URL = "https://csfloat.com/api/v1/listings"
DAILY_CAP = 60
CACHE = timedelta(minutes=15)
_transport = None  # tests inject httpx.MockTransport
MARKET = "csfloat"


def enabled() -> bool:
    return bool(_key())


def _key() -> str:
    return os.environ.get("CSFLOAT_API_KEY", "").strip()


def _last(conn, result: str):
    kv_set(conn, "csfloat_last", f"{iso(utcnow())} {result}")


def _pause(conn, minutes: int):
    kv_set(conn, "csfloat_blocked_until", iso(utcnow() + timedelta(minutes=minutes)))


def _blocked(conn):
    b = parse_ts(kv_get(conn, "csfloat_blocked_until"))
    return b if b and utcnow() < b else None


def _take_slot(conn) -> bool:
    """Counts the attempt (before sending) under a write lock: tools run in threads."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        today = utcnow().date().isoformat()
        d = kv_get(conn, "csfloat_day") or {}
        n = d.get("n", 0) if d.get("day") == today else 0
        ok = n < DAILY_CAP
        if ok:
            kv_set(conn, "csfloat_day", {"day": today, "n": n + 1})
        conn.execute("COMMIT")
        return ok
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def lowest(conn, q, predicted=None) -> tuple[float, str] | None:
    """(usd, label) of the lowest buy-now listing for q's exact name, or None; never raises."""
    try:
        return _lowest(conn, q, predicted)
    except Exception as e:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        try:
            _pause(conn, 10)
            _last(conn, type(e).__name__)
        except Exception:  # DB still locked etc.: lowest() must never raise
            pass
        return None


def _lowest(conn, q, predicted):
    key = _key()
    if not key or ") - " in q["name"] or not analysis.fresh_ask(q):
        return None
    row = conn.execute("SELECT usd, src FROM market_obs WHERE market=? AND item_id=? AND ts>=? ORDER BY ts DESC LIMIT 1",
                       (MARKET, q["id"], iso(utcnow() - CACHE))).fetchone()
    if row:
        return row[0], analysis.SRC.get(row[1], row[1])
    if _blocked(conn) or not _take_slot(conn):
        return None
    with httpx.Client(transport=_transport, timeout=httpx.Timeout(5, connect=3)) as c:
        r = c.get(URL, params={"market_hash_name": q["name"], "sort_by": "lowest_price", "limit": 1,
                               "type": "buy_now"},
                  headers={"Authorization": key, "User-Agent": "pricempire-mcp/0.1"})
    if r.status_code != 200:
        _pause(conn, 1440 if r.status_code in (401, 403) else 60 if r.status_code == 429 else 10)
        _last(conn, f"HTTP {r.status_code}")
        return None
    b = r.json()
    rows = b.get("data") if isinstance(b, dict) else None
    if rows == []:
        _last(conn, "sem anúncio")
        return None
    first = rows[0] if isinstance(rows, list) else None
    item = first.get("item") if isinstance(first, dict) else None
    cents = snapshot._c(first.get("price")) if isinstance(item, dict) else None
    if not isinstance(item, dict) or cents is None or cents <= 0:
        shape = ", ".join(sorted(map(str, b))) if isinstance(b, dict) else type(b).__name__
        _pause(conn, 10)
        _last(conn, f"resposta inesperada: {shape}"[:80])
        return None
    if item.get("market_hash_name") != q["name"]:
        _last(conn, f"outro item: {str(item.get('market_hash_name'))[:80]}")
        return None
    usd = cents / 100
    if analysis.observe(conn, q, MARKET, usd, "live", predicted) is None:
        _last(conn, "fora de 0,6–1,6× o Buff")
        return None
    _last(conn, "ok")
    return usd, analysis.SRC["live"]


def status(conn) -> str:
    if not _key():
        return "desligado (sem CSFLOAT_API_KEY)"
    d = kv_get(conn, "csfloat_day") or {}
    n = d.get("n", 0) if d.get("day") == utcnow().date().isoformat() else 0
    s = f"ligado · {n}/{DAILY_CAP} hoje (UTC) · última {kv_get(conn, 'csfloat_last') or 'nenhuma'}"
    b = _blocked(conn)
    return s + (f" · pausado até {iso(b)}" if b else "")
