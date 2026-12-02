"""Local portfolio: append-only trades, FIFO lots, P&L in BRL split into item move vs FX move."""
from datetime import datetime, timedelta

from . import analysis, fx
from .db import iso, parse_ts, utcnow


def buff_ask_at(conn, item_id, day: str):
    """Buff ask on/before `day`. Today's price is only a valid stand-in for a trade from today/yesterday;
    for older trades with no history we return None so they don't skew the market-ratio calibration."""
    row = conn.execute("SELECT ask_c FROM daily WHERE item_id=? AND day<=? AND day>=date(?, '-3 day') "
                       "ORDER BY day DESC LIMIT 1", (item_id, day, day)).fetchone()
    if not row and day >= (utcnow() - timedelta(days=1)).date().isoformat():
        row = conn.execute("SELECT price_c FROM latest WHERE item_id=? AND provider='buff163'", (item_id,)).fetchone()
    return row[0] / 100 if row and row[0] else None


def open_qty(conn, item_id) -> int:
    return conn.execute("SELECT COALESCE(SUM(CASE side WHEN 'buy' THEN qty ELSE -qty END),0) FROM trades WHERE item_id=?",
                        (item_id,)).fetchone()[0]


def record_trade(conn, cfg, *, side, item_id, qty, unit_price, currency="BRL", market, when: datetime | None = None,
                 fee_pct=None, funding_pct=None, fixed_brl=0.0, note="", float_val=None, seed=None, phase=None):
    if side not in ("buy", "sell"):
        raise ValueError("side deve ser buy ou sell")
    if qty <= 0 or unit_price <= 0:
        raise ValueError("qty e unit_price devem ser positivos")
    if currency not in ("BRL", "USD"):
        raise ValueError("currency deve ser BRL ou USD (converta CNY antes)")
    if float_val is not None and not 0 <= float_val <= 1:
        raise ValueError("float deve estar entre 0 e 1")
    if (float_val is not None or seed is not None) and qty != 1:
        raise ValueError("float/seed identificam um exemplar: use qty=1")
    when = when or utcnow()
    if side == "sell":
        # Replay the whole history with this sell in time order: catches backdated sells and
        # sells that would leave a later, already-recorded sell without a lot.
        hist = [dict(r) for r in conn.execute("SELECT * FROM trades WHERE item_id=?", (item_id,))]
        hist.append({"ts": iso(when), "id": 10**12, "side": "sell", "qty": qty, "unit_usd": 1.0, "fx_brl": 1.0,
                     "fee_pct": 0.0, "funding_pct": 0.0, "fixed_brl": 0.0, "float_val": float_val, "seed": seed})
        try:
            fifo(sorted(hist, key=lambda t: (t["ts"], t["id"])))
        except ValueError as e:
            if float_val is not None or seed is not None:
                raise ValueError(str(e)) from None
            raise ValueError(f"venda de {qty} maior que a posição aberta nessa data "
                             f"({open_qty(conn, item_id)} em aberto hoje)") from None
    rate, _ = fx.usd_brl(conn, when.date())
    mk = cfg["markets"].get(market) or cfg["markets"]["buff"]
    if fee_pct is None:
        # Sell side: marketplace fee and withdrawal fee, same basis as the unrealized mark in best_exit().
        fee_pct = mk["buy_fee"] if side == "buy" else (1 - (1 - mk["sell_fee"] / 100) * (1 - mk["withdraw"] / 100)) * 100
    if funding_pct is None:
        funding_pct = cfg["funding_pct"].get(cfg["default_funding"], 0.0) if side == "buy" else 0.0
    unit_usd = unit_price if currency == "USD" else unit_price / rate
    ask = buff_ask_at(conn, item_id, when.date().isoformat())
    tid = conn.execute("INSERT INTO trades(ts, side, item_id, qty, unit_price, currency, fx_brl, unit_usd, market, fee_pct,"
                       " funding_pct, fixed_brl, buff_ask_usd, note, float_val, seed, phase)"
                       " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (iso(when), side, item_id, qty, unit_price, currency, rate, unit_usd, market, fee_pct,
                        funding_pct, fixed_brl, ask, note, float_val, seed, phase)).lastrowid
    return {"id": tid, "fx": rate, "unit_usd": unit_usd, "buff_ask_usd": ask,
            "ratio_sample": unit_usd / ask if ask else None}


def _pick_lot(lots, t):
    """Lot a sell draws from: the exemplar named by float/seed; else the oldest plain lot, then the oldest exemplar."""
    f, s = t.get("float_val"), t.get("seed")
    if f is not None or s is not None:
        return next((l for l in lots if (f is None or l["float_val"] is not None and abs(l["float_val"] - f) < 1e-9)
                     and (s is None or l["seed"] == s)), None)
    return next((l for l in lots if l["float_val"] is None and l["seed"] is None), lots[0])


def fifo(trades):
    """trades: dicts ordered by time. Returns (open_lots, realized_brl, sold_brl).
    Lot = {qty, cost_brl (per unit, incl. fees/funding/fixed), basis_usd (per unit), fx, ts, float_val, seed, phase}.
    A sell with float/seed takes that exemplar's lot; any other sell is FIFO over lots without a float first."""
    lots, realized, sold = [], 0.0, 0.0
    for t in trades:
        q = t["qty"]
        if t["side"] == "buy":
            cost = (q * t["unit_usd"] * t["fx_brl"] * (1 + (t["fee_pct"] + t["funding_pct"]) / 100) + t["fixed_brl"]) / q
            lots.append({"qty": q, "cost_brl": cost, "basis_usd": cost / t["fx_brl"], "fx": t["fx_brl"], "ts": t["ts"],
                         "float_val": t.get("float_val"), "seed": t.get("seed"), "phase": t.get("phase")})
            continue
        gross = q * t["unit_usd"] * t["fx_brl"]
        proceeds = gross * (1 - t["fee_pct"] / 100) - t["fixed_brl"]
        sold += gross
        cost = 0.0
        while q > 0:
            if not lots:
                raise ValueError("venda sem lote aberto")
            lot = _pick_lot(lots, t)
            if lot is None:
                raise ValueError("nenhum lote aberto com esse float/seed (digite o float inteiro, como na compra)")
            take = min(q, lot["qty"])
            cost += take * lot["cost_brl"]
            lot["qty"] -= take
            q -= take
            if lot["qty"] == 0:
                lots.remove(lot)
        realized += proceeds - cost
    return lots, realized, sold


def split_pnl(lot_qty, basis_usd, fx_buy, price_usd_now, fx_now):
    """value_now - cost = item part + FX part (exact decomposition, all BRL)."""
    item = (price_usd_now - basis_usd) * lot_qty * fx_now
    fxp = basis_usd * lot_qty * (fx_now - fx_buy)
    return item, fxp


def best_exit(q, cfg, ratios):
    """Net USD per unit on the best of the user's markets (Steam excluded: balance is not cash)."""
    best = None
    for m in cfg["user_markets"]:
        if m == "steam" or m not in cfg["markets"]:
            continue
        mk = cfg["markets"][m]
        r, _ = analysis.ratio(cfg, ratios, q, m, "sell")
        net = q["A"] * r * (1 - mk["sell_fee"] / 100) * (1 - mk["withdraw"] / 100)
        if best is None or net > best[0]:
            best = (net, m)
    return best


def sell_plan(conn, cfg):
    """Per open position: net sale in three scenarios (quick / best exit today / conservative target at the
    30-90d median) against what it cost, plus holding time and trend. Same fee and ratio math as portfolio()."""
    p = positions(conn, cfg)
    rate, ratios = p["fx"], analysis.market_ratios(conn)
    quotes = analysis.load_quotes(conn, [x["item_id"] for x in p["positions"]])
    buff = cfg["markets"]["buff"]
    now = utcnow().date()
    rows = []
    for x in p["positions"]:
        q = quotes.get(x["item_id"], {})
        row = {**x, "days": (now - parse_ts(x["first_buy"] + "T00:00:00").date()).days, "q": q, "scen": None}
        if q.get("A") and q.get("M30") and q.get("M90"):
            base = min(q["M30"], q["M90"]) * analysis.GRADE_FILL[analysis.grade(q["N"])]
            now_best = best_exit(q, cfg, ratios)
            tgt_best = best_exit({**q, "A": base}, cfg, ratios)
            quick = q["A"] * analysis.QUICK_EXIT * (1 - buff["sell_fee"] / 100) * (1 - buff["withdraw"] / 100)
            row["scen"] = {"quick": (quick, "buff"), "now": now_best, "target": tgt_best}
            row["scen"] = {k: (v[0] * rate, v[1]) for k, v in row["scen"].items() if v}
            row["trend7v30"] = q["M7"] / q["M30"] - 1 if q.get("M7") else None
            row["trend30v90"] = q["M30"] / q["M90"] - 1
        rows.append(row)
    return rows, p["errors"]


def positions(conn, cfg, mark="best_net_exit", month: str | None = None):
    rate, _ = fx.usd_brl(conn)
    rows = [dict(r) for r in conn.execute("SELECT * FROM trades ORDER BY ts, id")]
    by_item = {}
    for t in rows:
        by_item.setdefault(t["item_id"], []).append(t)
    quotes = analysis.load_quotes(conn, set(by_item) | {r[0] for r in conn.execute("SELECT DISTINCT item_id FROM inventory")})
    ratios = analysis.market_ratios(conn)
    out, realized_total, errors = [], 0.0, []
    buff = cfg["markets"]["buff"]
    for iid, ts in by_item.items():
        name = conn.execute("SELECT name FROM items WHERE id=?", (iid,)).fetchone()[0]
        try:
            lots, realized, _ = fifo(ts)
        except ValueError as e:  # one broken history must not hide the whole portfolio
            errors.append(f"{name}: {e} (corrija com um lançamento de compra/venda)")
            continue
        realized_total += realized
        qty = sum(l["qty"] for l in lots)
        if not qty:
            continue
        q = quotes.get(iid, {})
        price, where = None, None
        if q.get("A"):
            if mark == "ask":
                price, where = q["A"], "ask Buff"
            elif mark == "quick":
                price = q["A"] * analysis.QUICK_EXIT * (1 - buff["sell_fee"] / 100) * (1 - buff["withdraw"] / 100)
                where = "venda rápida Buff"
            else:
                price, where = best_exit(q, cfg, ratios) or (q["A"], "ask Buff")
        cost = sum(l["qty"] * l["cost_brl"] for l in lots)
        pos = {"item_id": iid, "name": name, "qty": qty, "avg_cost_brl": cost / qty, "cost_brl": cost,
               "mark_market": where, "first_buy": lots[0]["ts"][:10],
               "exemplars": [{k: l[k] for k in ("float_val", "seed", "phase", "cost_brl")} for l in lots
                             if l["float_val"] is not None or l["seed"] is not None or l["phase"]]}
        if price:
            item_p = fx_p = 0.0
            for l in lots:
                a, b = split_pnl(l["qty"], l["basis_usd"], l["fx"], price, rate)
                item_p, fx_p = item_p + a, fx_p + b
            pos.update(value_brl=price * qty * rate, pnl_item_brl=item_p, pnl_fx_brl=fx_p, pnl_brl=item_p + fx_p,
                       pnl_pct=(item_p + fx_p) / cost * 100 if cost else None, pattern=q.get("pattern"))
        out.append(pos)
    # Inventory items beyond what trades explain: value known, cost unknown (kept out of P&L).
    no_cost = []
    for iid, name, n in conn.execute("SELECT item_id, name, COUNT(*) FROM inventory GROUP BY item_id"):
        extra = n - max(0, open_qty(conn, iid))
        if extra > 0:
            q = quotes.get(iid, {})
            no_cost.append({"name": name, "qty": extra, "value_brl": (q.get("A") or 0) * extra * rate})
    month = month or utcnow().strftime("%Y-%m")
    sold_month = sum(t["qty"] * t["unit_usd"] * t["fx_brl"] for t in rows if t["side"] == "sell" and t["ts"][:7] == month)
    protected = {r[0]: r[1] for r in conn.execute(
        "SELECT item_id, MAX(protected_until) FROM inventory WHERE protected_until > ? GROUP BY item_id", (iso(utcnow()),))}
    for p in out:
        p["protected_until"] = protected.get(p["item_id"])
    return {"fx": rate, "positions": out, "no_cost": no_cost, "realized_brl": realized_total,
            "sold_month_brl": sold_month, "errors": errors}
