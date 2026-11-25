"""After each snapshot: if there is something new (fired alert or strong buy candidate), fire the cloud
routine's API trigger with a ready-made text, so the user gets it on any device. 0 Pricempire calls."""
import logging
import os
from datetime import timedelta

import httpx

from . import analysis, config, fx
from .db import iso, kv_get, kv_set, utcnow

log = logging.getLogger("pricempire_mcp.notify")
PRICE_BRL = (50, 1500)
SEARCHES = (("7d", 10.0), ("30d", 15.0))
MAX_ITEMS = 2


def _brl(v):
    return f"R$ {v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _n(v):
    return f"{v:.1f}".replace(".", ",")


def build(conn):
    """(text or None, state to save once it was delivered) with what's new since the last notification."""
    cfg = config.load()
    rate, _ = fx.usd_brl(conn)
    now = utcnow()
    # First run: only alerts fired by this snapshot's check, not old ones. After that, resume from the
    # newest alert already reported (not "now": an alert can fire in the same second as the last run).
    since = kv_get(conn, "notify_since") or iso(now - timedelta(minutes=10))
    fired = conn.execute("SELECT a.*, i.name FROM alerts a JOIN items i ON i.id=a.item_id "
                         "WHERE a.fired_at > ? ORDER BY a.fired_at", (since,)).fetchall()
    lines = [f"🔔 Alerta: {a['name']} chegou a {_brl(a['fired_price_usd'] * rate)} "
             f"(alvo {'≤' if a['op'] == 'below' else '≥'} {_brl(a['price_usd'] * rate)})." for a in fired]

    day = now.date().isoformat()
    seen = kv_get(conn, "notify_items") or {}
    seen_today = set(seen.get(day, []))
    picks = {}
    for window, drop in SEARCHES:
        rows, _, _ = analysis.scan(conn, cfg, rate, window=window, min_drop_pct=drop,
                                   price_min_usd=PRICE_BRL[0] / rate, price_max_usd=PRICE_BRL[1] / rate, limit=30)
        for r in rows:
            if (r["verdict"].startswith("COMPRA CANDIDATA") and r["signals"]["grade"] in ("A", "B")
                    and r["q"]["id"] not in seen_today and r["q"]["id"] not in picks):
                picks[r["q"]["id"]] = (window, r)
    best = sorted(picks.items(), key=lambda kv: kv[1][1]["score"], reverse=True)[:MAX_ITEMS]
    for iid, (window, r) in best:
        e = r["edge"]
        lines.append(f"🎯 {r['name']}{' (preço depende do padrão)' if r['q']['pattern'] else ''} — ask Buff "
                     f"{_brl(r['q']['A'] * rate)}, caiu {_n(abs(r['drop_window']))}% vs mediana {window}, "
                     f"edge {'+' if e['edge_adj'] >= 0 else ''}{_n(e['edge_adj'] * 100)}%, liquidez {r['signals']['grade']} · checar no "
                     f"{cfg['default_buy_market']} até {_brl(e['break_even'] * rate)}.")
        seen_today.add(iid)

    state = {"notify_since": fired[-1]["fired_at"] if fired else since, "notify_items": {day: sorted(seen_today)}}  # only today's list is kept
    return "\n".join(lines) or None, state


def send(text: str) -> None:
    """POST to the routine's fire URL. No retry: the endpoint has no idempotency key, a retry could duplicate."""
    r = httpx.post(os.environ["COWORK_TRIGGER_URL"],
                   headers={"Authorization": f"Bearer {os.environ['COWORK_TRIGGER_TOKEN']}",
                            "anthropic-version": "2023-06-01"},
                   json={"text": text[:60000]}, timeout=30)
    r.raise_for_status()


def run(conn) -> str:
    """Called from post_snapshot. Never raises: a notification problem must not affect the snapshot."""
    if not (os.environ.get("COWORK_TRIGGER_URL") and os.environ.get("COWORK_TRIGGER_TOKEN")):
        return "notificação desligada (sem COWORK_TRIGGER_URL/COWORK_TRIGGER_TOKEN no .env)"
    try:
        text, state = build(conn)
        if text:
            send(text)  # raises on failure: state is not saved, so the same news is retried next snapshot
            kv_set(conn, "notify_last", {"ts": iso(utcnow()), "text": text})
        for k, v in state.items():
            kv_set(conn, k, v)
        if not text:
            return "sem novidades"
        return "notificação enviada"
    except Exception as e:  # noqa: BLE001
        kv_set(conn, "last_error", f"{iso(utcnow())} notify: {e}")
        log.warning("notify failed: %s", e)
        return f"notificação falhou: {e}"
