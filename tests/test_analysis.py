from datetime import timedelta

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
    assert r["edge"]["estimated"]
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
