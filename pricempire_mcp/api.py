"""Pricempire HTTP client. Every request passes the quota gate and is written to call_ledger BEFORE it is sent."""
import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone

import httpx

from .db import iso, kv_get, kv_set, parse_ts, utcnow

log = logging.getLogger("pricempire_mcp.api")
logging.getLogger("httpx").setLevel(logging.WARNING)

BASE_URL = "https://api.pricempire.com"
PRICES = "/v4/trader/items/prices"

MONTHLY_LIMIT = 1000
WARN_AT, AUTO_STOP_AT, FORCE_AT, HARD_STOP_AT = 500, 700, 900, 950
AUTO_PER_DAY = 12
MIN_GAP_S = 2.0
PRICES_MIN_GAP = timedelta(hours=4)  # between automatic snapshots
MANUAL_PRICES_GAP = timedelta(minutes=30)  # a snapshot asked for in the chat
MANUAL_PRICES_PER_DAY = 10

_sleep = time.sleep  # patched in tests


class QuotaError(Exception):
    """The call was refused locally (never sent)."""


class ApiError(Exception):
    def __init__(self, status, body):
        super().__init__(f"HTTP {status}: {body[:300]}")
        self.status, self.body = status, body


def usage(conn, now: datetime | None = None) -> dict:
    now = now or utcnow()
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    q = "SELECT COUNT(*) FROM call_ledger WHERE ts_utc >= ?"
    month = conn.execute(q, (iso(month_start),)).fetchone()[0]
    rolling = conn.execute(q, (iso(now - timedelta(days=30)),)).fetchone()[0]
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    auto_today = conn.execute(q + " AND reason='auto'", (iso(day_start),)).fetchone()[0]
    return {"month": month, "rolling30": rolling, "used": max(month, rolling), "auto_today": auto_today}


def _next_month(now: datetime) -> datetime:
    first = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return (first + timedelta(days=32)).replace(day=1)


AUTO_LIST_DEDUPE = timedelta(hours=20)


def _reserve(conn, endpoint, params, reason, force, dry=False) -> int | None:
    """Atomic across processes: check every limit and insert the ledger row, or raise QuotaError.
    dry=True runs the same checks without reserving (used to answer 'would this be refused?')."""
    last = conn.execute("SELECT MAX(ts_utc) FROM call_ledger").fetchone()[0]
    if last and not dry:
        wait = MIN_GAP_S - (utcnow() - parse_ts(last)).total_seconds()
        if wait > 0:
            _sleep(wait)
    params_json = json.dumps(params or {}, sort_keys=True)
    conn.execute("BEGIN IMMEDIATE")
    try:
        now = utcnow()
        blocked = parse_ts(kv_get(conn, "blocked_until"))
        if blocked and now < blocked:
            raise QuotaError(f"API bloqueada até {iso(blocked)} ({kv_get(conn, 'lock_kind', '?')}).")
        u = usage(conn, now)
        if u["used"] >= HARD_STOP_AT:
            raise QuotaError(f"{u['used']} chamadas usadas: limite de segurança ({HARD_STOP_AT}) atingido.")
        if u["used"] >= FORCE_AT and not force:
            raise QuotaError(f"{u['used']} chamadas usadas: acima de {FORCE_AT} só com force=true.")
        if reason == "auto" and (u["used"] >= AUTO_STOP_AT or u["auto_today"] >= AUTO_PER_DAY):
            raise QuotaError("Chamadas automáticas pausadas (cota mensal ou diária).")
        # status IS NULL = in flight, or a process killed mid-download: count it, or a second process pays again.
        if endpoint == PRICES and reason != "probe":
            last_ok = conn.execute("SELECT MAX(ts_utc) FROM call_ledger WHERE endpoint=? AND "
                                   "(status IS NULL OR status BETWEEN 200 AND 299)", (PRICES,)).fetchone()[0]
            gap = MANUAL_PRICES_GAP if reason == "manual" else PRICES_MIN_GAP
            if last_ok and now - parse_ts(last_ok) < gap:
                raise QuotaError(f"Último snapshot em {last_ok}; intervalo mínimo é "
                                 f"{'30 min para pedidos manuais' if reason == 'manual' else '4h'}.")
            if reason == "manual":
                day_start = iso(now.replace(hour=0, minute=0, second=0, microsecond=0))
                n = conn.execute("SELECT COUNT(*) FROM call_ledger WHERE endpoint=? AND reason='manual' AND ts_utc>=?",
                                 (PRICES, day_start)).fetchone()[0]
                if n >= MANUAL_PRICES_PER_DAY:
                    raise QuotaError(f"Limite de {MANUAL_PRICES_PER_DAY} snapshots manuais por dia (UTC) atingido.")
        if reason == "auto" and endpoint != PRICES:
            dup = conn.execute("SELECT 1 FROM call_ledger WHERE endpoint=? AND params_json=? AND ts_utc>=? AND "
                               "(status IS NULL OR status BETWEEN 200 AND 299)",
                               (endpoint, params_json, iso(now - AUTO_LIST_DEDUPE))).fetchone()
            if dup:
                raise QuotaError(f"{endpoint} já buscado nas últimas 20h.")
        if dry:
            conn.execute("ROLLBACK")
            return None
        cur = conn.execute("INSERT INTO call_ledger(ts_utc, endpoint, params_json, reason) VALUES(?,?,?,?)",
                           (iso(now), endpoint, params_json, reason))
        conn.execute("COMMIT")
        return cur.lastrowid
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def check(conn, endpoint, params=None, reason="manual", force=False):
    """Raise QuotaError if a call would be refused right now; spends nothing."""
    if not os.environ.get("PRICEMPIRE_API_KEY"):
        raise QuotaError("PRICEMPIRE_API_KEY não definida (coloque no .env).")
    _reserve(conn, endpoint, params, reason, force, dry=True)


def _handle_429(conn, resp_text, headers):
    now = utcnow()
    today = now.date().isoformat()
    # Only quota-specific words: a plain "rate limit exceeded" is a burst limit and gets the short backoff.
    quota_msg = any(w in resp_text.lower() for w in ("quota", "monthly", "plan limit"))
    if quota_msg or kv_get(conn, "last_429_day") == today:
        until, kind = _next_month(now), "cycle"
    else:
        try:
            secs = int(headers.get("retry-after", "3600"))
        except ValueError:
            secs = 3600
        until, kind = now + timedelta(seconds=secs), "backoff"
    kv_set(conn, "last_429_day", today)
    kv_set(conn, "blocked_until", iso(until))
    kv_set(conn, "lock_kind", kind)


def request(conn, method, path, params=None, *, reason="manual", force=False, json_body=None,
            stream_to=None, client: httpx.Client | None = None, _retried=False):
    """Returns parsed JSON, or the byte count when stream_to (a file path) is given."""
    key = os.environ.get("PRICEMPIRE_API_KEY")
    if not key:
        raise QuotaError("PRICEMPIRE_API_KEY não definida (configure no env do cliente MCP).")
    row_id = _reserve(conn, path, params, reason, force)
    own = client is None
    client = client or httpx.Client(base_url=BASE_URL, timeout=httpx.Timeout(180, connect=15))
    t0 = time.monotonic()
    status, nbytes, headers, text = None, 0, {}, ""
    try:
        req = client.build_request(method, path, params=params, json=json_body,
                                   headers={"Authorization": f"Bearer {key}", "Accept": "application/json"})
        resp = client.send(req, stream=True)
        try:
            status, headers = resp.status_code, resp.headers
            if status == 200 and stream_to:
                with open(stream_to, "wb") as f:
                    for chunk in resp.iter_bytes():
                        f.write(chunk)
                        nbytes += len(chunk)
            else:
                resp.read()
                text, nbytes = resp.text, len(resp.content)
        finally:
            resp.close()
    except httpx.TransportError as e:
        status = -1
        text = str(e)
    finally:
        rl = {k: v for k, v in headers.items() if any(w in k.lower() for w in ("limit", "remaining", "retry", "reset"))}
        conn.execute("UPDATE call_ledger SET status=?, ms=?, bytes=?, rl_headers_json=? WHERE id=?",
                     (status, int((time.monotonic() - t0) * 1000), nbytes, json.dumps(rl), row_id))
        if own:
            client.close()

    if status == 429:
        _handle_429(conn, text, headers)
        raise ApiError(429, text)
    if (status == -1 or status >= 500) and not _retried and reason != "auto":  # auto has its own backoff
        log.warning("Pricempire %s %s failed (%s); retrying once in 30s", method, path, status)
        _sleep(30)
        return request(conn, method, path, params, reason=reason, force=force, json_body=json_body,
                       stream_to=stream_to, client=None if own else client, _retried=True)
    if status != 200:
        raise ApiError(status, text)
    if stream_to:
        return nbytes
    return json.loads(text) if text else None
