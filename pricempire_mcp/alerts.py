"""Local ('chat') price alerts, checked after every snapshot. Targets stored in USD so FX moves don't fire them."""
from .db import iso, utcnow


def add(conn, item_id, op, price_usd) -> int:
    if op not in ("below", "above") or price_usd <= 0:
        raise ValueError("op deve ser below/above e o preço positivo")
    return conn.execute("INSERT INTO alerts(item_id, op, price_usd, created_at) VALUES(?,?,?,?)",
                        (item_id, op, price_usd, iso(utcnow()))).lastrowid


def remove(conn, alert_id) -> bool:
    return conn.execute("DELETE FROM alerts WHERE id=?", (alert_id,)).rowcount > 0


def listing(conn):
    return conn.execute("""SELECT a.*, i.name, l.price_c FROM alerts a JOIN items i ON i.id=a.item_id
                           LEFT JOIN latest l ON l.item_id=a.item_id AND l.provider='buff163' ORDER BY a.id""").fetchall()


def check(conn) -> int:
    """Fire alerts whose condition holds now (once; re-arm by re-adding)."""
    fired = 0
    for a in conn.execute("""SELECT a.id, a.op, a.price_usd, l.price_c FROM alerts a
                             JOIN latest l ON l.item_id=a.item_id AND l.provider='buff163'
                             WHERE a.fired_at IS NULL AND l.price_c > 0""").fetchall():
        price = a["price_c"] / 100
        if (a["op"] == "below" and price <= a["price_usd"]) or (a["op"] == "above" and price >= a["price_usd"]):
            conn.execute("UPDATE alerts SET fired_at=?, fired_price_usd=?, seen=0 WHERE id=?", (iso(utcnow()), price, a["id"]))
            fired += 1
    return fired


def pop_unseen(conn):
    rows = conn.execute("""SELECT a.id, a.op, a.price_usd, a.fired_price_usd, i.name FROM alerts a
                           JOIN items i ON i.id=a.item_id WHERE a.seen=0""").fetchall()
    if rows:
        conn.execute("UPDATE alerts SET seen=1 WHERE seen=0")
    return rows
