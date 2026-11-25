"""Public Steam inventory import (free, no Pricempire calls). The response is untrusted input."""
import re
from datetime import datetime, timezone

import httpx

from .db import iso, utcnow

MAX_BYTES = 10 * 2**20
MAX_ASSETS = 5000
PROTECT_RE = re.compile(r"After (\w{3} \d{1,2}, \d{4}) \((\d{1,2}:\d{2}:\d{2})\) GMT")


def resolve_steam_id(client: httpx.Client, steam: str) -> str:
    steam = steam.strip()
    m = re.search(r"/(?:profiles|id)/([^/?#]+)", steam)  # profile URL, possibly with a sub-path like /inventory
    if m:
        steam = m.group(1)
    elif "/" in steam:
        raise ValueError("URL de perfil Steam não reconhecida (use steamcommunity.com/id/... ou /profiles/...)")
    if re.fullmatch(r"7656\d{13}", steam):
        return steam
    if not re.fullmatch(r"[A-Za-z0-9_-]{2,32}", steam):
        raise ValueError("steam_id inválido (use o SteamID64 ou o nome do perfil)")
    r = client.get(f"https://steamcommunity.com/id/{steam}/?xml=1")
    m = re.search(r"<steamID64>(\d{17})</steamID64>", r.text[:20000])
    if not m:
        raise ValueError("perfil Steam não encontrado")
    return m.group(1)


def parse_protection(owner_descriptions) -> str | None:
    for d in owner_descriptions or []:
        m = PROTECT_RE.search(str(d.get("value", "")) if isinstance(d, dict) else "")
        if m:
            dt = datetime.strptime(f"{m.group(1)} {m.group(2)}", "%b %d, %Y %H:%M:%S").replace(tzinfo=timezone.utc)
            return iso(dt)
    return None


def parse_inventory(data: dict) -> tuple[list[dict], bool]:
    """Returns (assets, complete). complete=False when Steam paginated or we capped the list."""
    if not isinstance(data, dict) or not data.get("success"):
        raise ValueError("inventário privado ou indisponível")
    complete = not data.get("more_items") and len(data.get("assets") or []) <= MAX_ASSETS
    descs = {}
    for d in data.get("descriptions") or []:
        if isinstance(d, dict):
            descs[(str(d.get("classid")), str(d.get("instanceid")))] = d
    out = []
    for a in (data.get("assets") or [])[:MAX_ASSETS]:
        if not isinstance(a, dict):
            continue
        d = descs.get((str(a.get("classid")), str(a.get("instanceid"))))
        name = d.get("market_hash_name") if d else None
        if not isinstance(name, str) or not str(a.get("assetid", "")).isdigit():
            continue
        out.append({"assetid": str(a["assetid"]), "name": name, "tradable": int(bool(d.get("tradable"))),
                    "marketable": int(bool(d.get("marketable"))),
                    "protected_until": parse_protection(d.get("owner_descriptions"))})
    return out, complete


def fetch(steam: str) -> tuple[str, list[dict], bool]:
    with httpx.Client(timeout=30, follow_redirects=True, headers={"User-Agent": "pricempire-mcp/0.1"}) as client:
        sid = resolve_steam_id(client, steam)
        r = client.get(f"https://steamcommunity.com/inventory/{sid}/730/2", params={"l": "english", "count": 2000})
        if r.status_code in (401, 403):
            raise ValueError("inventário privado: deixe o inventário público na Steam")
        if r.status_code == 429:
            raise ValueError("Steam limitou as requisições (429); tente mais tarde")
        r.raise_for_status()
        if len(r.content) > MAX_BYTES:
            raise ValueError("resposta da Steam grande demais")
        assets, complete = parse_inventory(r.json())
        return sid, assets, complete


def apply(conn, assets: list[dict], complete: bool) -> dict:
    """Upsert by assetid (idempotent). On a complete fetch, assets no longer in the inventory are removed
    (sold, or moved to a bot site); on a partial fetch nothing is removed."""
    ids = {r[0]: r[1] for r in conn.execute("SELECT name, id FROM items")}
    now, matched, unmatched, removed = iso(utcnow()), 0, [], 0
    conn.execute("BEGIN")
    try:
        for a in assets:
            iid = ids.get(a["name"])
            if iid is None:
                unmatched.append(a["name"])
                continue
            matched += 1
            conn.execute("INSERT OR REPLACE INTO inventory VALUES(?,?,?,?,?,?,?)",
                         (a["assetid"], iid, a["name"], a["tradable"], a["marketable"], a["protected_until"], now))
        if complete:
            removed = conn.execute("DELETE FROM inventory WHERE imported_at <> ?", (now,)).rowcount
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return {"matched": matched, "unmatched": sorted(set(unmatched)), "removed": removed}
