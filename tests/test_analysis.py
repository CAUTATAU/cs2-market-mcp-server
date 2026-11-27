from datetime import timedelta

import pytest
from conftest import price_entry

from pricempire_mcp import analysis, config, snapshot
from pricempire_mcp.db import iso, utcnow

CFG = config.load()


def q(**kw):
    base = {"id": 1, "name": "AK-47 | Redline (Field-Tested)", "cls": "rifle", "pattern": False, "souvenir": False,
            "A": 20.0, "N": 500, "Av7": 22.0, "M7": 22.0, "M30": 23.0, "M90": 23.0, "upd": iso(utcnow()),
            "closes": [], "hist_days": 1}
    base.update(kw)
    return base


def ev(quote, **kw):
    args = dict(buy_market="buff", exit_market="buff", funding="balance")
    args.update(kw)
    return analysis.evaluate(quote, CFG, {}, 5.0, **args)


def test_stale_price_is_insufficient():
    r = ev(q(upd=iso(utcnow() - timedelta(hours=13))))
    assert r["verdict"] == "DADOS INSUFICIENTES"


def test_missing_medians_is_insufficient():
    assert ev(q(M90=None))["verdict"] == "DADOS INSUFICIENTES"


def test_price_floor_and_thin_book_are_traps():
    r = ev(q(A=2.0, N=3, M7=2.5, Av7=2.5, M30=2.5, M90=2.5))
    assert r["verdict"] == "EVITAR" and len(r["traps"]) == 2 and r["score"] == 0


def test_staircase_plus_skins_drop_is_falling_knife():
    # 7d < 30d < 90d and Skins.com fell as much as Buff.
    r = ev(q(A=15.0, M7=17.0, Av7=17.0, M30=19.0, M90=22.0, S=15.5, Sn=10, Sm30=19.5))
    assert r["verdict"] == "EVITAR" and r["reason"].startswith("faca caindo")


def test_buff_only_dip_on_stable_base_is_buy_candidate():
    # Fresh 20% dip vs a flat 7/30/90 base, Skins.com held, deep book, stabilising closes.
    r = ev(q(A=18.0, M7=22.5, Av7=22.5, M30=23.0, M90=23.0, S=23.0, Sn=10, Sm30=23.0, closes=[18.0, 18.0]))
    assert r["verdict"].startswith("COMPRA CANDIDATA"), r
    assert r["edge"]["edge_adj"] >= 0.08


def test_estimated_market_price_is_labelled():
    r = ev(q(A=18.0, M7=22.5, Av7=22.5, M30=23.0, M90=23.0, S=23.0, Sn=10, Sm30=23.0, closes=[18.0, 18.0]),
           buy_market="csfloat", exit_market="csfloat", funding="pix")
    assert r["edge"]["estimated"] and r["edge"]["buy_src"] == "padrão do config"
    r2 = ev(q(A=18.0, M7=22.5, Av7=22.5, M30=23.0, M90=23.0), buy_market="csfloat", exit_market="csfloat",
            funding="pix", observed_usd=18.5)
    assert not r2["edge"]["estimated"] and r2["edge"]["p_buy"] == 18.5


def test_edge_math_buff_round_trip():
    e = analysis.edge(q(A=100.0, N=500, M7=100.0, M30=110.0, M90=120.0), CFG, {}, 5.0, "buff", "buff", "balance")
    keep = 0.975 * 0.99
    assert abs(e["exit_target"] - 110 * 0.97 * keep) < 1e-9
    assert abs(e["edge_target"] - (110 * 0.97 * keep / 100 - 1)) < 1e-9
    assert abs(e["break_even"] - 100 / keep) < 1e-9


def test_resolve_and_scan(conn):
    data = [
        price_entry("AK-47 | Redline (Field-Tested)", 1800, med={7: 2250, 30: 2300, 60: 2300, 90: 2300}, skins_c=2300),
        price_entry("StatTrak™ AK-47 | Redline (Field-Tested)", 5000),
        price_entry("Sticker | Junk", 5, med={7: 20, 30: 20, 90: 20}),
        price_entry("AWP | Asiimov (Field-Tested)", 0),  # 0 = no listing
    ]
    snapshot.ingest(conn, data)
    item, _ = analysis.resolve(conn, "redline ft")
    assert item["name"] == "AK-47 | Redline (Field-Tested)"  # StatTrak excluded unless asked
    item, _ = analysis.resolve(conn, "st redline ft")
    assert item["name"].startswith("StatTrak™")
    _, cands = analysis.resolve(conn, "ft")  # Redline + Asiimov → ambiguous, returns candidates
    assert len(cands) == 2
    rows, skipped, n = analysis.scan(conn, CFG, 5.0, buy_market="buff", exit_market="buff", funding="balance")
    assert [r["name"] for r in rows] == ["AK-47 | Redline (Field-Tested)"]
    assert any("US$3" in k for k in skipped)
    assert conn.execute("SELECT COUNT(*) FROM daily").fetchone()[0] == 3  # zero-price item has no daily row


def test_classify():
    assert snapshot.classify("★ Karambit | Doppler (Factory New) - Ruby")["cls"] == "knife"
    assert snapshot.classify("★ Sport Gloves | Vice (Field-Tested)")["cls"] == "glove"
    c = snapshot.classify("StatTrak™ AK-47 | Redline (Field-Tested)")
    assert (c["cls"], c["stattrak"], c["wear"]) == ("rifle", 1, "Field-Tested")
    assert snapshot.classify("Souvenir AWP | Dragon Lore (Factory New)")["souvenir"] == 1
    assert snapshot.classify("Kilowatt Case")["cls"] == "case"


# ---------- learned market ratios ----------

RB, RS = CFG["markets"]["csfloat"]["ratio_buy"], CFG["markets"]["csfloat"]["ratio_sell"]


def mkitem(conn, name, ask_c=2000):
    snapshot.ingest(conn, [price_entry(name, ask_c)])
    return conn.execute("SELECT id FROM items WHERE name=?", (name,)).fetchone()[0]


def lq(iid=1, **kw):
    return q(**{"id": iid, "A": 20.0, "M7": 20.0, **kw})


def backdate(conn, days, item_id):
    """Moves the item's most recent observation `days` into the past."""
    conn.execute("UPDATE market_obs SET ts=?, day=? WHERE rowid=(SELECT MAX(rowid) FROM market_obs WHERE item_id=?)",
                 (iso(utcnow() - timedelta(days=days)), (utcnow() - timedelta(days=days)).date().isoformat(), item_id))


def test_ratio_without_observations_is_config():
    assert analysis.ratio(CFG, {}, lq(), "csfloat", "buy") == (RB, "padrão do config")
    assert analysis.ratio(CFG, {}, lq(), "csfloat", "sell")[0] == RS
    assert analysis.ratio(CFG, {}, lq(), "buff", "buy")[1] == "Buff"


def test_item_price_sets_buy_only_and_pool_shrinks_to_config(conn):
    iid = mkitem(conn, "AK-47 | Redline (Field-Tested)")
    quote = lq(iid)
    assert analysis.observe(conn, quote, "csfloat", 0.9 * 20.0, "user") == pytest.approx(0.9)
    ratios = analysis.market_ratios(conn)
    rb, lb = analysis.ratio(CFG, ratios, quote, "csfloat", "buy")
    assert rb == pytest.approx(0.9) and lb.startswith("preço informado")
    rs, ls = analysis.ratio(CFG, ratios, quote, "csfloat", "sell")
    assert rs == pytest.approx(((0.9 + 3 * RB) / 4) * (RS / RB)) and ls == "aprendido de 1 item(ns)"


def test_item_price_follows_buff_trend_not_spike(conn):
    iid = mkitem(conn, "AK-47 | Redline (Field-Tested)", 70300)
    assert analysis.observe(conn, lq(iid, A=703.0, M7=790.0), "csfloat", 645.0, "user")
    now = lq(iid, A=673.0, M7=785.0)
    r, _ = analysis.ratio(CFG, analysis.market_ratios(conn), now, "csfloat", "buy")
    assert r * 673 == pytest.approx(645 * 785 / 790, abs=0.01)


def test_windows_14d_item_90d_pool(conn):
    iid = mkitem(conn, "AK-47 | Redline (Field-Tested)")
    quote = lq(iid)
    analysis.observe(conn, quote, "csfloat", 18.0, "user")
    backdate(conn, 15, iid)
    r = analysis.ratio(CFG, analysis.market_ratios(conn), quote, "csfloat", "buy")
    assert r[0] == pytest.approx((0.9 + 3 * RB) / 4) and r[1].startswith("aprendido")
    backdate(conn, 91, iid)
    assert analysis.market_ratios(conn) == {}
    assert analysis.ratio(CFG, {}, quote, "csfloat", "buy") == (RB, "padrão do config")


def test_pool_one_vote_per_item_split_by_pattern_skips_penny(conn):
    a = mkitem(conn, "AK-47 | Redline (Field-Tested)")
    b = mkitem(conn, "M4A1-S | Cyrex (Field-Tested)")
    k = mkitem(conn, "★ Karambit | Fade (Factory New)")
    p = mkitem(conn, "Sticker | Junk", 200)
    for d, usd in ((3, 10.0), (2, 14.0), (1, 18.0)):  # a: only the last day counts (0.9)
        analysis.observe(conn, lq(a), "csfloat", usd, "user")
        backdate(conn, d, a)
    analysis.observe(conn, lq(b), "csfloat", 22.0, "user")  # 1.1
    analysis.observe(conn, lq(k), "csfloat", 16.0, "user")  # pattern pool only
    analysis.observe(conn, q(id=p, A=2.0, M7=2.0), "csfloat", 3.0, "user")
    ratios = analysis.market_ratios(conn)
    assert ratios[("pool", "csfloat", False)] == (pytest.approx(1.0), 2)
    assert ratios[("pool", "csfloat", True)] == (pytest.approx(0.8), 1)
    assert ("item", "csfloat", p) in ratios
    r, label = analysis.ratio(CFG, ratios, lq(a + 99), "csfloat", "buy")
    assert r == pytest.approx((2 * 1.0 + 3 * RB) / 5) and label == "aprendido de 2 item(ns)"


def test_observe_rejects_buff_stale_and_implausible_and_replaces_same_day(conn):
    iid = mkitem(conn, "AK-47 | Redline (Field-Tested)")
    quote = lq(iid)
    assert analysis.observe(conn, quote, "buff", 20.0, "user") is None
    old = lq(iid, upd=iso(utcnow() - timedelta(hours=13)))
    assert analysis.observe(conn, old, "csfloat", 20.0, "user") is None
    for bad in (float("nan"), float("inf"), 0, -1, 10.0, 34.0):
        assert analysis.observe(conn, quote, "csfloat", bad, "user") is None
    assert conn.execute("SELECT COUNT(*) FROM market_obs").fetchone()[0] == 0
    analysis.observe(conn, quote, "csfloat", 19.0, "user")
    analysis.observe(conn, quote, "csfloat", 21.0, "user")
    assert [r[0] for r in conn.execute("SELECT usd FROM market_obs")] == [21.0]


def test_exit_never_uses_item_price():
    quote = q(A=20.0, M7=20.0, M30=23.0, M90=23.0, N=500)
    ratios = {("item", "csfloat", 1): {"usd": 16.0, "buff_usd": 20.0, "buff_m7": 20.0, "ts": iso(utcnow()), "src": "user"}}
    e = analysis.edge(quote, CFG, ratios, 5.0, "csfloat", "csfloat", "pix")
    ref = analysis.edge(quote, CFG, {}, 5.0, "csfloat", "csfloat", "pix")
    assert e["p_buy"] == pytest.approx(20.0 * 0.8)
    assert e["exit_target"] == ref["exit_target"] and e["exit_src"] == "padrão do config"


def checks(conn):
    return conn.execute("SELECT pred_usd, real_usd, pred_src FROM est_check").fetchall()


def test_observe_records_prediction_check(conn):
    iid = mkitem(conn, "AK-47 | Redline (Field-Tested)")
    analysis.observe(conn, lq(iid), "csfloat", 0.9 * 20.0, "user", predicted=(0.97, "padrão do config"))
    (pred, real, src), = checks(conn)
    assert pred == pytest.approx(0.97 * 20.0) and real == pytest.approx(18.0) and src == "config"


def test_observe_without_prediction_or_rejected_writes_no_check(conn):
    iid = mkitem(conn, "AK-47 | Redline (Field-Tested)")
    analysis.observe(conn, lq(iid), "csfloat", 18.0, "user")
    analysis.observe(conn, lq(iid), "csfloat", 100.0, "user", predicted=(0.97, "padrão do config"))
    assert checks(conn) == []


def test_prediction_source_from_label(conn):
    iid = mkitem(conn, "AK-47 | Redline (Field-Tested)")
    for label in ("padrão do config", "aprendido de 3 item(ns)", "CSFloat ao vivo há 2 h", "preço informado há 1 d"):
        analysis.observe(conn, lq(iid), "csfloat", 18.0, "user", predicted=(0.9, label))
    assert [c[2] for c in checks(conn)] == ["config", "aprendida", "item", "item"]


def test_estimate_errors_by_source(conn):
    rows = [(1.10, "config", 0), (1.06, "config", 0), (1.02, "aprendida", 0), (1.0, "item", 0), (2.0, "config", 31)]
    for e, (pred, src, age) in enumerate(rows):
        conn.execute("INSERT INTO est_check VALUES(?,?,?,?,?,?)",
                     (iso(utcnow() - timedelta(days=age)), "csfloat", e, 1.0, pred, src))
    res = analysis.estimate_errors(conn)["csfloat"]
    assert res["n"] == 4 and res["mae"] == pytest.approx(0.045)
    assert res["config"] == (pytest.approx(0.08), 2) and res["aprendida"] == (pytest.approx(0.02), 1)
    assert res["item"] == (pytest.approx(0.0), 1)
