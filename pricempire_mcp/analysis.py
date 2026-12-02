"""Deal math. All prices in USD (floats); BRL only for display. Pure functions + a few cache queries.

Trader tier data per item: Buff163 lowest ask (A), listing count (N), avg/median 7/30/60/90d of the ask,
and the same for Skins.com (S). No bid, no trade volume — liquidity is approximated by N.
Every threshold here is an untested heuristic until data_status(backtest) has ~60 days of verdicts.
"""
import json
import math
import statistics
from collections import Counter
from datetime import timedelta

from .db import iso, parse_ts, utcnow

GRADE_FILL = {"A": 0.97, "B": 0.94, "C": 0.90}  # haircut: selling at the median means listing and waiting
QUICK_EXIT = 0.92  # instant-ish exit ≈ undercut the lowest ask by ~8% (no bid data on Trader)
MAX_AGE = timedelta(hours=12)

ABBR = {"ft": "field-tested", "fn": "factory new", "mw": "minimal wear", "ww": "well-worn", "bs": "battle-scarred",
        "st": "stattrak™", "stattrak": "stattrak™", "souv": "souvenir", "ak": "ak-47", "deagle": "desert eagle",
        "usp": "usp-s", "glock": "glock-18", "awp": "awp", "m4": "m4a"}
CATEGORIES = ("knife", "glove", "rifle", "sniper", "pistol", "smg", "heavy", "sticker", "case", "charm", "other")


# ---------- item lookup ----------

def resolve(conn, query: str):
    """Returns (item_row, []) on a unique match, else (None, candidate rows)."""
    q = query.strip()
    row = conn.execute("SELECT * FROM items WHERE name = ? COLLATE NOCASE", (q,)).fetchone()
    if row:
        return row, []
    tokens = [ABBR.get(t, t) for t in q.lower().replace("|", " ").split()]
    if not tokens:
        return None, []
    where = " AND ".join("lower(i.name) LIKE ?" for _ in tokens)
    rows = conn.execute(
        f"""SELECT i.*, l.count AS n FROM items i LEFT JOIN latest l ON l.item_id=i.id AND l.provider='buff163'
            WHERE {where} ORDER BY COALESCE(l.count,0) DESC LIMIT 60""",
        [f"%{t}%" for t in tokens]).fetchall()
    if not any("stattrak" in t for t in tokens):
        rows = [r for r in rows if "StatTrak™" not in r["name"]] or rows
    if "souvenir" not in tokens:
        rows = [r for r in rows if not r["name"].startswith("Souvenir")] or rows
    if len(rows) == 1:
        return rows[0], []
    return None, rows[:8]


# ---------- quotes ----------

def _usd(c):
    return c / 100 if c else None  # 0 means "no listing" in the API


def load_quotes(conn, item_ids=None) -> dict:
    sql = """SELECT i.id, i.name, i.cls, i.pattern_sensitive, i.souvenir, l.provider, l.price_c, l.count,
                    l.avg7, l.med7, l.med30, l.med90, l.updated_at
             FROM latest l JOIN items i ON i.id = l.item_id"""
    args = []
    if item_ids is not None:
        ids = list(item_ids)
        if not ids:
            return {}
        sql += f" WHERE i.id IN ({','.join('?' * len(ids))})"
        args = ids
    quotes = {}
    for r in conn.execute(sql, args):
        q = quotes.setdefault(r["id"], {"id": r["id"], "name": r["name"], "cls": r["cls"],
                                        "pattern": bool(r["pattern_sensitive"]), "souvenir": bool(r["souvenir"])})
        if r["provider"] == "buff163":
            q.update(A=_usd(r["price_c"]), N=r["count"] or 0, Av7=_usd(r["avg7"]), M7=_usd(r["med7"]),
                     M30=_usd(r["med30"]), M90=_usd(r["med90"]), upd=r["updated_at"])
        elif r["provider"] == "skins":
            q.update(S=_usd(r["price_c"]), Sn=r["count"] or 0, Sm30=_usd(r["med30"]))
    return quotes


def attach_history(conn, quotes: dict, days=15):
    """Adds closes (Buff ask per day, oldest first), ask/count 7 days ago and number of local history days."""
    if not quotes:
        return
    ids = list(quotes)
    marks = ",".join("?" * len(ids))
    since = (utcnow() - timedelta(days=days)).date().isoformat()
    hist = {}
    for r in conn.execute(f"SELECT item_id, day, ask_c, ask_count FROM daily WHERE item_id IN ({marks}) AND day >= ? "
                          "ORDER BY day", ids + [since]):
        hist.setdefault(r[0], []).append((r[1], r[2] / 100, r[3]))
    ndays = dict(conn.execute(f"SELECT item_id, COUNT(*) FROM daily WHERE item_id IN ({marks}) GROUP BY item_id", ids).fetchall())
    for iid, q in quotes.items():
        h = hist.get(iid, [])
        q["closes"] = [a for _, a, _ in h]
        q["hist_days"] = ndays.get(iid, 0)
        q["ask_7d"] = q["count_7d"] = None
        if h:
            cutoff = (parse_ts(h[-1][0] + "T00:00:00") - timedelta(days=7)).date().isoformat()
            old = [x for x in h if x[0] <= cutoff]
            if old:
                q["ask_7d"], q["count_7d"] = old[-1][1], old[-1][2]


def declining_names(conn) -> dict:
    """{period: set(names)} for server declining lists fetched in the last 24h."""
    since = iso(utcnow() - timedelta(hours=24))
    out = {}
    for period, name in conn.execute("SELECT period, name FROM server_lists WHERE kind='declining' AND fetched_at >= ?", (since,)):
        out.setdefault(period, set()).add(name)
    return out


# ---------- market ratios (learned from prices the user saw and trades the user made) ----------
# Price on a non-Buff market = Buff ask * ratio. An item-level price (a fresh observation or a buy trade) sets
# that item's BUY price; every item also votes (once) in a per-market pool whose median, shrunk towards the
# config, is the default for items without data and, rescaled, every SELL price (sells are never item-specific).

BAND = (0.6, 1.6)  # plausible price/Buff-ask; outside it is another listing, a typo or a scam
ITEM_DAYS = 14
POOL_DAYS = 90
K_POOL = 3  # pseudo-observations of the config ratio in the pool average
PENNY_USD = 3.0  # below this fixed costs dominate the ratio: the item keeps its own price, the pool ignores it
SRC = {"user": "preço informado", "trade": "sua compra", "live": "CSFloat ao vivo"}


def fresh_ask(q) -> float | None:
    upd = parse_ts(q.get("upd"))
    return q.get("A") if q.get("A") and upd and utcnow() - upd <= MAX_AGE else None


def observe(conn, q, market, usd, source, predicted=None) -> float | None:
    """Records the price seen on `market` for this item; returns the ratio to Buff, None if not usable.
    `predicted` = (ratio, label) the model gave just before: stored in est_check to measure its error."""
    A = fresh_ask(q)
    if market == "buff" or not A or not math.isfinite(usd) or usd <= 0 or not BAND[0] <= usd / A <= BAND[1]:
        return None
    now = utcnow()
    conn.execute("INSERT OR REPLACE INTO market_obs(ts, day, market, item_id, usd, buff_usd, buff_m7, src) VALUES(?,?,?,?,?,?,?,?)",
                 (iso(now), now.date().isoformat(), market, q["id"], usd, A, q.get("M7"), source))
    if predicted:
        label = predicted[1]
        src = "config" if label == "padrão do config" else "aprendida" if label.startswith("aprendido de") else "item"
        conn.execute("INSERT INTO est_check(ts, market, item_id, real_usd, pred_usd, pred_src) VALUES(?,?,?,?,?,?)",
                     (iso(now), market, q["id"], usd, A * predicted[0], src))
    return usd / A


def estimate_errors(conn, days: int = 30) -> dict:
    """market -> {n, mae, config, aprendida, item}; error = |predicted / real - 1|, groups are (mae, n) or None."""
    out = {}
    rows = conn.execute("SELECT market, pred_src, ABS(pred_usd / real_usd - 1) FROM est_check WHERE ts >= ?",
                        (iso(utcnow() - timedelta(days=days)),))
    for m, src, e in rows:
        d = out.setdefault(m, {"all": [], "config": [], "aprendida": [], "item": []})
        d["all"].append(e)
        d[src].append(e)
    mean = lambda v: (statistics.fmean(v), len(v)) if v else None
    return {m: {"n": len(d["all"]), "mae": statistics.fmean(d["all"]),
                **{k: mean(d[k]) for k in ("config", "aprendida", "item")}} for m, d in out.items()}


def market_ratios(conn) -> dict:
    """("item", market, item_id) -> {usd, buff_usd, buff_m7, ts, src}; ("pool", market, pattern) -> (median, n)."""
    now = utcnow()
    since = iso(now - timedelta(days=POOL_DAYS))
    item_since = iso(now - timedelta(days=ITEM_DAYS))
    rows = conn.execute(
        """SELECT o.market, o.item_id, o.ts, o.usd, o.buff_usd, o.buff_m7, o.src, i.pattern_sensitive
           FROM market_obs o JOIN items i ON i.id = o.item_id WHERE o.ts >= ?
           UNION ALL
           SELECT t.market, t.item_id, t.ts, t.unit_usd, t.buff_ask_usd, NULL, 'trade', i.pattern_sensitive
           FROM trades t JOIN items i ON i.id = t.item_id
           WHERE t.ts >= ? AND t.side = 'buy' AND t.buff_ask_usd > 0 AND t.market <> 'buff'
           ORDER BY ts""", (since, since))
    last = {}
    for r in rows:
        if BAND[0] <= r["usd"] / r["buff_usd"] <= BAND[1]:
            last[(r["market"], r["item_id"])] = r  # ordered by ts: the newest wins
    out, votes = {}, {}
    for (m, iid), r in last.items():
        if r["ts"] >= item_since:
            out[("item", m, iid)] = {k: r[k] for k in ("usd", "buff_usd", "buff_m7", "ts", "src")}
        if r["buff_usd"] >= PENNY_USD:
            votes.setdefault(("pool", m, bool(r["pattern_sensitive"])), []).append(r["usd"] / r["buff_usd"])
    out.update({k: (statistics.median(v), len(v)) for k, v in votes.items()})
    return out


def _ago(ts) -> str:
    mins = (utcnow() - parse_ts(ts)).total_seconds() / 60
    return ("agora" if mins < 5 else f"há {mins:.0f} min" if mins < 60 else f"há {mins / 60:.0f} h" if mins < 2880
            else f"há {mins / 1440:.0f} d")


def ratio(cfg, ratios, q, market, side) -> tuple[float, str]:
    """(price on `market` / Buff ask, label saying where the number comes from)."""
    if market == "buff":
        return cfg["markets"]["buff"][f"ratio_{side}"], "Buff"
    mk = cfg["markets"].get(market) or cfg["markets"]["buff"]
    rb, rs = mk["ratio_buy"], mk["ratio_sell"]
    if side == "buy" and (e := ratios.get(("item", market, q.get("id")))) and q.get("A"):
        drift = q["M7"] / e["buff_m7"] if q.get("M7") and e["buff_m7"] else None  # follow the trend, not a spike
        r = e["usd"] * drift / q["A"] if drift else e["usd"] / e["buff_usd"]
        return r, f"{SRC[e['src']]} {_ago(e['ts'])}"
    pool = ratios.get(("pool", market, bool(q.get("pattern"))))
    if not pool:
        return (rb if side == "buy" else rs), "padrão do config"
    med, n = pool
    r = (med * n + K_POOL * rb) / (n + K_POOL)
    return (r if side == "buy" else r * rs / rb), f"aprendido de {n} item(ns)"


# ---------- evaluation ----------

def grade(n):
    return "A" if n >= 100 else "B" if n >= 25 else "C"


def _pct(x):
    return None if x is None else round(x * 100, 1)


def edge(q, cfg, ratios, fx_rate, buy_market, exit_market, funding, observed_usd=None):
    mk_in = cfg["markets"].get(buy_market) or cfg["markets"]["buff"]
    mk_out = cfg["markets"].get(exit_market) or cfg["markets"]["buff"]
    A = q["A"]
    buy_src = None
    if observed_usd:
        p_buy = observed_usd
    else:
        rb, buy_src = ratio(cfg, ratios, q, buy_market, "buy")
        p_buy = A * rb
    fund = cfg["funding_pct"].get(funding, 0.0) / 100
    cost_in = p_buy * (1 + mk_in["buy_fee"] / 100 + fund) + mk_in["fixed_in_brl"] / fx_rate
    rs, exit_src = ratio(cfg, ratios, q, exit_market, "sell")
    keep = (1 - mk_out["sell_fee"] / 100) * (1 - mk_out["withdraw"] / 100)
    fixed_out = mk_out["fixed_out_brl"] / fx_rate
    target = min(q["M30"], q["M90"]) * rs
    exit_target = target * GRADE_FILL[grade(q["N"])] * keep - fixed_out
    exit_quick = A * rs * QUICK_EXIT * keep - fixed_out
    trend = q["M7"] / q["M30"] - 1 if q.get("M7") else 0.0
    edge_target = exit_target / cost_in - 1
    return {
        "p_buy": p_buy, "estimated": buy_market != "buff" and not observed_usd, "buy_src": buy_src,
        "exit_src": exit_src, "cost_in": cost_in,
        "exit_target": exit_target, "exit_quick": exit_quick,
        "edge_target": edge_target, "edge_quick": exit_quick / cost_in - 1,
        # ~7-day trade protection: assume last week's slope may repeat while the item is locked.
        "edge_adj": edge_target + min(0.0, trend),
        "downside_8d": A * (1 + min(0.0, trend)),
        "break_even": (cost_in + fixed_out) / keep,
    }


def evaluate(q, cfg, ratios, fx_rate, *, buy_market, exit_market, funding, observed_usd=None,
             declining=None, now=None, backtest_ready=False):
    now = now or utcnow()
    declining = declining or {}
    out = {"name": q["name"], "traps": [], "knife": [], "bargain": [], "na": [], "signals": {}}

    def done(verdict, reason=""):
        out["verdict"], out["reason"] = verdict, reason
        if verdict in ("EVITAR", "DADOS INSUFICIENTES"):
            out["score"] = 0  # ranking is for actionable items only
        return out

    A, N = q.get("A"), q.get("N", 0)
    upd = parse_ts(q.get("upd"))
    if not A:
        return done("DADOS INSUFICIENTES", "sem anúncio no Buff163")
    if not upd or now - upd > MAX_AGE:
        return done("DADOS INSUFICIENTES", "preço do Buff com mais de 12h")
    if not q.get("M30") or not q.get("M90"):
        return done("DADOS INSUFICIENTES", "sem mediana de 30/90 dias (item novo?)")

    # --- trap gates ---
    if A < cfg["min_price_usd"]:
        out["traps"].append(f"preço < US${cfg['min_price_usd']:.0f} (custos fixos dominam)")
    if N < (5 if A > 1000 else 10):
        out["traps"].append(f"poucos anúncios ({N})")
    if q.get("Av7") and q.get("M7") and abs(q["Av7"] / q["M7"] - 1) > 0.15:
        out["traps"].append("média 7d ≠ mediana 7d (prints fora da curva/manipulação)")
    closes = q.get("closes") or []
    if len(closes) >= 2 and closes[-2] and A / closes[-2] > 1.5 and N < 20:
        out["traps"].append("pump: +50% em um dia com pouca oferta")

    M7, M30, M90 = q.get("M7"), q["M30"], q["M90"]
    drop7 = A / M7 - 1 if M7 else None
    drop30 = A / M30 - 1
    trend = M7 / M30 - 1 if M7 else None
    long = M30 / M90 - 1
    s_drop30 = q["S"] / q["Sm30"] - 1 if q.get("S") and q.get("Sm30") and q.get("Sn", 0) >= 3 else None
    supply = N / q["count_7d"] if q.get("count_7d") else None
    down3 = len(closes) >= 4 and all(closes[i] < closes[i - 1] for i in range(-3, 0))
    out["signals"] = {"drop7": _pct(drop7), "drop30": _pct(drop30), "trend7v30": _pct(trend),
                      "trend30v90": _pct(long), "skins_drop30": _pct(s_drop30),
                      "supply_7d": None if supply is None else round(supply, 2), "grade": grade(N)}

    def flag(lst, cond, label, na_if=False):
        if na_if:
            out["na"].append(label)
        elif cond:
            lst.append(label)

    # --- falling-knife flags ---
    flag(out["knife"], trend is not None and trend < -0.05 and long < -0.05, "queda em escada (7d<30d<90d)")
    flag(out["knife"], s_drop30 is not None and drop30 < 0 and s_drop30 <= drop30 + 0.02,
         "Skins.com caiu junto (queda geral, não só no Buff)", na_if=s_drop30 is None)
    flag(out["knife"], supply is not None and supply > 1.3 and q.get("ask_7d") and A < q["ask_7d"],
         "oferta +30% em 7d com preço caindo", na_if=supply is None)
    flag(out["knife"], down3, "3 fechamentos diários seguidos em queda", na_if=len(closes) < 4)
    if declining:
        flag(out["knife"], q["name"] in declining.get("1d", set()) and q["name"] in declining.get("7d", set()),
             "no top-100 declining 1d e 7d da Pricempire")
    else:
        out["na"].append("declining da Pricempire (cache vazio)")

    # --- bargain flags ---
    flag(out["bargain"], drop7 is not None and trend is not None and drop7 <= -0.08 and trend >= -0.03,
         "queda recente com base estável")
    flag(out["bargain"], supply is not None and supply <= 1.1, "oferta estável", na_if=supply is None)
    flag(out["bargain"], abs(long) <= 0.05, "base de 90d estável")
    flag(out["bargain"], s_drop30 is not None and s_drop30 > drop30 + 0.05,
         "queda só no Buff (Skins.com segurou)", na_if=s_drop30 is None)
    flag(out["bargain"], len(closes) >= 2 and closes[-1] >= closes[-2], "estabilizando (fechamento ≥ anterior)",
         na_if=len(closes) < 2)
    flag(out["bargain"], grade(N) == "A", "liquidez alta (≥100 anúncios)")

    e = edge(q, cfg, ratios, fx_rate, buy_market, exit_market, funding, observed_usd)
    out["edge"] = e
    knife, bargain = len(out["knife"]), len(out["bargain"])
    L = min(1.0, max(0.0, math.log10(max(N, 1)) / math.log10(300)))
    out["score"] = round(100 * min(1.0, max(0.0, e["edge_adj"] / 0.20)) * (0.5 + 0.5 * L) * max(0.0, 1 - 0.25 * knife))
    hd = q.get("hist_days", 0)
    out["confidence"] = "baixa" if hd < 7 else "média" if hd < 30 or not backtest_ready else "alta"

    if out["traps"]:
        return done("EVITAR", "armadilha: " + "; ".join(out["traps"]))
    if knife >= 3 or (out["knife"] and "queda em escada (7d<30d<90d)" in out["knife"]
                      and any(k.startswith("Skins.com") for k in out["knife"])):
        return done("EVITAR", "faca caindo: " + "; ".join(out["knife"]))
    need = 4 if hd >= 7 else 3  # fewer bargain flags are computable before a week of local history
    if knife <= 1 and bargain >= need and e["edge_adj"] >= 0.08:
        tag = "COMPRA CANDIDATA"
        if e["estimated"]:
            tag += f" (relativo ao Buff — confira o preço no {buy_market})"
        return done(tag, f"{bargain} sinais de barganha, edge ajustado {_pct(e['edge_adj']):+.1f}%".replace(".", ","))
    return done("ESPERAR", f"edge ajustado {_pct(e['edge_adj']):+.1f}%, {knife} sinais de faca, {bargain} de barganha".replace(".", ","))


# ---------- market scan ----------

def scan(conn, cfg, fx_rate, *, window="30d", min_drop_pct=10.0, price_min_usd=None, price_max_usd=None,
         category="any", buy_market=None, exit_market=None, funding=None, exclude_souvenir=True,
         include_avoid=False, limit=15):
    buy_market = buy_market or cfg["default_buy_market"]
    exit_market = exit_market or cfg["user_markets"][0]
    funding = funding or cfg["default_funding"]
    key = {"7d": "M7", "30d": "M30", "90d": "M90"}[window]
    quotes = load_quotes(conn)
    skipped = Counter()
    cands = {}
    for iid, q in quotes.items():
        A, M = q.get("A"), q.get(key)
        if not A or not M or A / M - 1 > -min_drop_pct / 100:
            continue
        if category != "any" and q["cls"] != category:
            continue
        if exclude_souvenir and q["souvenir"]:
            continue
        if (price_min_usd and A < price_min_usd) or (price_max_usd and A > price_max_usd):
            continue
        cands[iid] = q
    attach_history(conn, cands)
    ratios, declining = market_ratios(conn), declining_names(conn)
    ready = backtest_ready(conn)
    rows = []
    for q in cands.values():
        r = evaluate(q, cfg, ratios, fx_rate, buy_market=buy_market, exit_market=exit_market, funding=funding,
                     declining=declining, backtest_ready=ready)
        if r["verdict"] == "DADOS INSUFICIENTES":
            skipped["dados insuficientes"] += 1
            continue
        if r["verdict"] == "EVITAR":
            skipped[r["reason"].split(":")[0] + (": " + r["traps"][0].split(" (")[0] if r["traps"] else "")] += 1
            if not include_avoid:
                continue
        r["q"] = q
        r["drop_window"] = round((q["A"] / q[key] - 1) * 100, 1)
        rows.append(r)
    rows.sort(key=lambda r: (r["score"], -r["drop_window"]), reverse=True)
    return rows[:limit], skipped, len(cands)


def category_trend(conn, cfg, cls, name_filter=None):
    """Market-wide trend of a category from the Buff medians already in the snapshot (works from day one, no local
    history needed). Median over items of ask/7d/30d/90d changes; thin or cheap items are left out as noise."""
    words = [w for w in (name_filter or "").lower().replace("|", " ").split() if w]
    rows = []
    for q in load_quotes(conn).values():
        A, M7, M30, M90 = (q.get(k) for k in ("A", "M7", "M30", "M90"))
        if q["cls"] != cls or not (A and M7 and M30 and M90) or q.get("N", 0) < 5 or A < cfg["min_price_usd"]:
            continue
        if not fresh_ask(q) or any(w not in q["name"].lower() for w in words):
            continue
        rows.append({"name": q["name"], "N": q["N"], "ask_vs_30d": A / M30 - 1, "t7v30": M7 / M30 - 1, "t30v90": M30 / M90 - 1})
    if not rows:
        return None

    def agg(key):
        vals = sorted(r[key] for r in rows)
        return {"median": statistics.median(vals), "up": sum(v > 0.01 for v in vals) / len(vals),
                "down": sum(v < -0.01 for v in vals) / len(vals)}
    liquid = [r for r in rows if r["N"] >= 10]
    by_long = sorted(liquid, key=lambda r: r["t30v90"])
    return {"n": len(rows), "ask_vs_30d": agg("ask_vs_30d"), "t7v30": agg("t7v30"), "t30v90": agg("t30v90"),
            "fallers": [r for r in by_long[:3] if r["t30v90"] < 0],
            "risers": [r for r in by_long[::-1][:3] if r["t30v90"] > 0]}


def backtest_ready(conn) -> bool:
    first = conn.execute("SELECT MIN(ts) FROM verdict_log").fetchone()[0]
    return bool(first) and utcnow() - parse_ts(first) >= timedelta(days=60)


def log_verdict(conn, item_id, tool, r, ask_usd):
    conn.execute("INSERT INTO verdict_log VALUES(?,?,?,?,?,?,?)",
                 (iso(utcnow()), item_id, tool, r["verdict"].split(" (")[0], r.get("score"), round(ask_usd * 100),
                  json.dumps({"signals": r.get("signals"), "knife": r.get("knife"), "bargain": r.get("bargain")},
                             ensure_ascii=False)))


def log_scan(conn):
    """After each snapshot: record today's scan candidates so the backtest can score them later."""
    from . import config, fx
    cfg = config.load()
    rate, _ = fx.usd_brl(conn)
    # Below the price floor is noise for a backtest. Above it, sample up to 100 per verdict class so the
    # classes can be compared (a plain top-N by score would drop EVITAR, which always scores 0).
    rows, _, _ = scan(conn, cfg, rate, include_avoid=True, limit=10**6, price_min_usd=cfg["min_price_usd"])
    per_class = Counter()
    conn.execute("BEGIN")
    try:
        for r in rows:
            v = r["verdict"].split(" (")[0]
            if per_class[v] < 100:
                per_class[v] += 1
                log_verdict(conn, r["q"]["id"], "scan", r, r["q"]["A"])
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def backtest(conn) -> dict:
    """Forward return of the Buff ask 7 and 14 days after each logged verdict, per verdict class."""
    res = {}
    # One observation per item, day and tool: scans run ~3x/day and must not triple-count the same item.
    for v_ts, item_id, verdict, ask_c in conn.execute(
            "SELECT MIN(ts), item_id, verdict, ask_c FROM verdict_log GROUP BY item_id, substr(ts,1,10), tool"):
        day0 = parse_ts(v_ts).date()
        for h in (7, 14):
            row = conn.execute("SELECT ask_c FROM daily WHERE item_id=? AND day >= ? ORDER BY day LIMIT 1",
                               (item_id, (day0 + timedelta(days=h)).isoformat())).fetchone()
            if row and ask_c:
                res.setdefault((verdict, h), []).append(row[0] / ask_c - 1)
    return {f"{v} +{h}d": {"n": len(x), "retorno_medio_%": round(statistics.mean(x) * 100, 2),
                           "subiu_%": round(100 * sum(1 for y in x if y > 0) / len(x))}
            for (v, h), x in sorted(res.items())}
