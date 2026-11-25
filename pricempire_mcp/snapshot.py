"""Snapshot pipeline: one /trader/items/prices call → whole market into SQLite.
Also runnable as `python -m pricempire_mcp.snapshot` (e.g. from Windows Task Scheduler)."""
import json
import logging
import math
import os
import re
import sys
import time
import uuid
from datetime import timedelta

from . import api, config, fx
from .db import connect, iso, kv_get, kv_set, parse_ts, utcnow

log = logging.getLogger("pricempire_mcp.snapshot")

# Trader tier accepts only these two (HTTP 400 for anything else, verified 2026-11-25). No Buff bid/buy-order data.
PROVIDERS = ("buff163", "skins")
PRICE_PARAMS = {"app_id": 730, "sources": "buff163,skins", "currency": "USD", "avg": "true", "median": "true"}
LEASE = timedelta(minutes=10)
KEEP_DAYS = 180

WEAPONS = {
    "rifle": ["AK-47", "M4A4", "M4A1-S", "FAMAS", "Galil AR", "AUG", "SG 553"],
    "sniper": ["AWP", "SSG 08", "SCAR-20", "G3SG1"],
    "pistol": ["Glock-18", "USP-S", "P2000", "P250", "Desert Eagle", "Five-SeveN", "Tec-9", "CZ75-Auto",
               "Dual Berettas", "R8 Revolver", "Zeus x27"],
    "smg": ["MAC-10", "MP9", "MP7", "MP5-SD", "UMP-45", "P90", "PP-Bizon"],
    "heavy": ["Nova", "XM1014", "Sawed-Off", "MAG-7", "M249", "Negev"],
}
WEAR_RE = re.compile(r"\((Factory New|Minimal Wear|Field-Tested|Well-Worn|Battle-Scarred)\)$")
PATTERN_WORDS = ("Doppler", "Fade", "Case Hardened", "Crimson Web", "Marble Fade", "Heat Treated")


def classify(name: str) -> dict:
    base = name.replace("StatTrak™ ", "").replace("Souvenir ", "")
    if name.startswith("★"):
        cls = "glove" if ("Gloves" in name or "Hand Wraps" in name) else "knife"
    elif name.startswith("Sticker |"):
        cls = "sticker"
    elif name.startswith("Charm |"):
        cls = "charm"
    elif name.endswith(("Case", "Capsule", "Package")) or " Case " in name:
        cls = "case"
    else:
        weapon = base.split(" | ")[0]
        cls = next((c for c, ws in WEAPONS.items() if weapon in ws), "other")
    m = WEAR_RE.search(name)
    return {
        "cls": cls,
        "stattrak": int("StatTrak™" in name),
        "souvenir": int(name.startswith("Souvenir ")),
        "wear": m.group(1) if m else None,
        "pattern_sensitive": int(name.startswith("★") or any(w in name for w in PATTERN_WORDS)),
    }


def _c(v):
    """Price fields are integer cents; tolerate floats/None/garbage from untrusted JSON."""
    try:
        n = None if v is None else int(round(float(v)))
    except (TypeError, ValueError, OverflowError):
        return None
    return n if n is None or abs(n) < 2**62 else None


def _f(v):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def ingest(conn, data: list, ts=None, nbytes=0, parse_ms=0, fx_rate=None) -> int:
    """Write one full snapshot in a single transaction. Returns the snapshot id."""
    if not isinstance(data, list) or not data:
        raise ValueError("snapshot vazio ou formato inesperado (esperava lista)")
    ts = ts or utcnow()
    day = ts.date().isoformat()
    conn.execute("BEGIN IMMEDIATE")
    try:
        sid = conn.execute("INSERT INTO snapshots(ts_utc, currency, fx_usd_brl, item_count, bytes, parse_ms) "
                           "VALUES(?,?,?,?,?,?)", (iso(ts), "USD", fx_rate, len(data), nbytes, parse_ms)).lastrowid
        ids = {r[0]: r[1] for r in conn.execute("SELECT name, id FROM items")}
        for entry in data:
            name = entry.get("market_hash_name") if isinstance(entry, dict) else None
            if not isinstance(name, str) or not name:
                continue
            item_id = ids.get(name)
            if item_id is None:
                c = classify(name)
                item_id = conn.execute(
                    "INSERT INTO items(name, cls, stattrak, souvenir, wear, pattern_sensitive) VALUES(?,?,?,?,?,?)",
                    (name, c["cls"], c["stattrak"], c["souvenir"], c["wear"], c["pattern_sensitive"])).lastrowid
                ids[name] = item_id
            by_p = {}
            for p in entry.get("prices") or []:
                pk = p.get("provider_key") if isinstance(p, dict) else None
                if pk not in PROVIDERS:
                    continue
                by_p[pk] = p
                conn.execute(
                    "INSERT OR REPLACE INTO latest VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (item_id, pk, _c(p.get("price")), _c(p.get("count")),
                     _c(p.get("avg_7")), _c(p.get("avg_30")), _c(p.get("avg_60")), _c(p.get("avg_90")),
                     _c(p.get("median_7")), _c(p.get("median_30")), _c(p.get("median_60")), _c(p.get("median_90")),
                     p.get("updated_at") if isinstance(p.get("updated_at"), str) else None))
            g = lambda pk, f="price": _c(by_p.get(pk, {}).get(f))
            if g("buff163"):  # 0 and null both mean "no listing"
                conn.execute("INSERT OR REPLACE INTO daily VALUES(?,?,?,?,?,?)",
                             (day, item_id, g("buff163"), g("buff163", "count"), g("skins") or None,
                              g("skins", "count")))
        # Prune old history except items the user holds or watches.
        conn.execute("""DELETE FROM daily WHERE day < ? AND item_id NOT IN (
                          SELECT item_id FROM trades UNION SELECT item_id FROM inventory UNION SELECT item_id FROM alerts)""",
                     ((ts - timedelta(days=KEEP_DAYS)).date().isoformat(),))
        conn.execute("COMMIT")
        return sid
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def _take_lease(conn) -> str | None:
    """Returns an owner token, or None if another process holds a live lease."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        held = kv_get(conn, "refresh_lease") or {}
        if isinstance(held, dict) and parse_ts(held.get("until")) and utcnow() < parse_ts(held["until"]):
            conn.execute("ROLLBACK")
            return None
        token = uuid.uuid4().hex
        kv_set(conn, "refresh_lease", {"until": iso(utcnow() + LEASE), "token": token})
        conn.execute("COMMIT")
        return token
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def _release_lease(conn, token):
    conn.execute("DELETE FROM kv WHERE key='refresh_lease' AND json_extract(value, '$.token') = ?", (token,))


def lease_active(conn) -> bool:
    held = kv_get(conn, "refresh_lease") or {}
    until = parse_ts(held.get("until")) if isinstance(held, dict) else None
    return bool(until and utcnow() < until)


def run_snapshot(conn, reason="manual", force=False, client=None) -> dict:
    token = _take_lease(conn)
    if not token:
        return {"skipped": "outro processo já está baixando um snapshot"}
    tmp = config.DATA_DIR / f"snapshot_download_{os.getpid()}.json"
    try:
        nbytes = api.request(conn, "GET", api.PRICES, PRICE_PARAMS, reason=reason, force=force,
                             stream_to=tmp, client=client)
        t0 = time.monotonic()
        with open(tmp, "rb") as f:
            data = json.load(f)
        parse_ms = int((time.monotonic() - t0) * 1000)
        rate, _ = fx.usd_brl(conn)
        sid = ingest(conn, data, nbytes=nbytes, parse_ms=parse_ms, fx_rate=rate)
        result = {"snapshot_id": sid, "items": len(data), "bytes": nbytes, "parse_ms": parse_ms}
        try:
            post_snapshot(conn)
        except Exception as e:  # the snapshot itself is committed; don't report it as failed
            log.warning("post-snapshot work failed: %s", e)
            result["post_error"] = str(e)
        kv_set(conn, "last_error", None)
        return result
    finally:
        _release_lease(conn, token)
        tmp.unlink(missing_ok=True)


def refresh_list(conn, kind="declining", period="7d", reason="manual", force=False, client=None) -> int:
    data = api.request(conn, "GET", f"/v4/trader/{kind}", {"limit": 100, "period": period},
                       reason=reason, force=force, client=client)
    items = (data.get("items") if isinstance(data, dict) else None) or []
    now = iso(utcnow())
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("DELETE FROM server_lists WHERE kind=? AND period=?", (kind, period))
        for rank, it in enumerate(items, 1):
            if isinstance(it, dict) and isinstance(it.get("market_hash_name"), str):
                conn.execute("INSERT INTO server_lists VALUES(?,?,?,?,?,?,?,?)",
                             (now, kind, period, rank, it["market_hash_name"], _f(it.get("current_price")),
                              _f(it.get("old_price")), _f(it.get("price_change_percentage"))))
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return len(items)


def post_snapshot(conn):
    """Local work after each snapshot (0 Pricempire calls): fire chat alerts, log scan verdicts for the
    backtest, then notify the cloud routine if there is news."""
    from . import alerts, analysis, notify  # late import: avoids a cycle
    alerts.check(conn)
    analysis.log_scan(conn)
    log.info("notify: %s", notify.run(conn))


def snapshot_due(conn) -> bool:
    spd = max(1, int(config.load().get("snapshots_per_day", 3)))
    last = conn.execute("SELECT MAX(ts_utc) FROM snapshots").fetchone()[0]
    return not last or utcnow() - parse_ts(last) >= timedelta(hours=24 / spd) - timedelta(minutes=15)


def list_due(conn, kind, period, max_age=timedelta(hours=20)) -> bool:
    last = conn.execute("SELECT MAX(fetched_at) FROM server_lists WHERE kind=? AND period=?", (kind, period)).fetchone()[0]
    return not last or utcnow() - parse_ts(last) >= max_age


def _auto_failed(conn, e):
    """Exponential backoff (4h, 8h, 16h, cap 24h) so a persistent error can't burn the daily auto budget."""
    n = (kv_get(conn, "auto_failures") or 0) + 1
    kv_set(conn, "auto_failures", n)
    kv_set(conn, "auto_backoff_until", iso(utcnow() + timedelta(hours=min(24, 4 * 2 ** (n - 1)))))
    kv_set(conn, "last_error", f"{iso(utcnow())} auto: {e}")
    log.warning("auto refresh failed (%d in a row): %s", n, e)


def auto_refresh(conn) -> list[str]:
    """Spend quota only when something is due. Safe to call often and from several processes."""
    backoff = parse_ts(kv_get(conn, "auto_backoff_until"))
    if backoff and utcnow() < backoff:
        return [f"em backoff até {iso(backoff)}"]
    done = []
    steps = [("snapshot", snapshot_due, lambda: run_snapshot(conn, reason="auto"))]
    for period in ("1d", "7d"):
        steps.append((f"declining {period}", lambda c, p=period: list_due(c, "declining", p),
                      lambda p=period: refresh_list(conn, "declining", p, reason="auto")))
    for label, due, run in steps:  # each step independent: a refused snapshot must not block the lists
        if not due(conn):
            continue
        try:
            done.append(f"{label}: {run()}")
            kv_set(conn, "auto_failures", 0)
        except api.QuotaError as e:  # local refusal: nothing was spent, no backoff needed
            done.append(f"{label} recusado: {e}")
        except (api.ApiError, ValueError, OSError) as e:
            _auto_failed(conn, e)
            done.append(f"{label} falhou: {e}")
            break
    return done


def main():
    logging.basicConfig(level=logging.INFO, stream=sys.stderr)
    for line in auto_refresh(connect()):
        print(line, file=sys.stderr)


if __name__ == "__main__":
    main()
