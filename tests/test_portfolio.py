import pytest
from conftest import price_entry

from pricempire_mcp import config, portfolio, snapshot


def t(side, qty, usd, fx, fee=0.0, funding=0.0, fixed=0.0, ts="2026-01-01"):
    return {"side": side, "qty": qty, "unit_usd": usd, "fx_brl": fx, "fee_pct": fee, "funding_pct": funding,
            "fixed_brl": fixed, "ts": ts}


def test_fifo_realized_uses_oldest_lot_first():
    lots, realized, sold = portfolio.fifo([t("buy", 2, 10, 5.0), t("buy", 1, 20, 5.0), t("sell", 2, 15, 5.0)])
    assert realized == pytest.approx(2 * 15 * 5 - 2 * 10 * 5)
    assert sold == pytest.approx(150)
    assert [(l["qty"], l["cost_brl"]) for l in lots] == [(1, 100.0)]


def test_fifo_includes_fees_funding_fixed():
    lots, realized, _ = portfolio.fifo([t("buy", 1, 100, 5.0, fee=2, funding=3, fixed=10),
                                        t("sell", 1, 100, 5.0, fee=2, fixed=5)])
    cost = 100 * 5 * 1.05 + 10
    proceeds = 100 * 5 * 0.98 - 5
    assert realized == pytest.approx(proceeds - cost)
    assert lots == []


def test_fifo_oversell_raises():
    with pytest.raises(ValueError):
        portfolio.fifo([t("buy", 1, 10, 5.0), t("sell", 2, 10, 5.0)])


def test_split_pnl_is_exact():
    qty, basis, fx_buy, price_now, fx_now = 3, 10.0, 5.0, 12.0, 5.5
    item, fxp = portfolio.split_pnl(qty, basis, fx_buy, price_now, fx_now)
    assert item + fxp == pytest.approx(price_now * qty * fx_now - basis * qty * fx_buy)
    assert fxp == pytest.approx(basis * qty * 0.5)


def test_record_trade_and_positions(conn):
    cfg = config.load()
    snapshot.ingest(conn, [price_entry("AK-47 | Redline (Field-Tested)", 2000)])
    iid = conn.execute("SELECT id FROM items").fetchone()[0]
    r = portfolio.record_trade(conn, cfg, side="buy", item_id=iid, qty=2, unit_price=100.0, currency="BRL",
                               market="csfloat", funding_pct=0.0)
    assert r["unit_usd"] == pytest.approx(20.0) and r["ratio_sample"] == pytest.approx(1.0)
    with pytest.raises(ValueError):
        portfolio.record_trade(conn, cfg, side="sell", item_id=iid, qty=3, unit_price=100.0, market="csfloat")
    p = portfolio.positions(conn, cfg, mark="ask")
    pos = p["positions"][0]
    assert pos["qty"] == 2 and pos["value_brl"] == pytest.approx(2 * 20 * 5.0)
    assert pos["pnl_brl"] == pytest.approx(0.0)


def test_backdated_sell_before_buy_is_refused(conn):
    from datetime import timedelta
    from pricempire_mcp.db import utcnow
    cfg = config.load()
    snapshot.ingest(conn, [price_entry("AK-47 | Redline (Field-Tested)", 2000)])
    iid = conn.execute("SELECT id FROM items").fetchone()[0]
    portfolio.record_trade(conn, cfg, side="buy", item_id=iid, qty=1, unit_price=100.0, market="csfloat")
    with pytest.raises(ValueError):
        portfolio.record_trade(conn, cfg, side="sell", item_id=iid, qty=1, unit_price=120.0, market="csfloat",
                               when=utcnow() - timedelta(days=2))
    assert portfolio.positions(conn, cfg)["errors"] == []


def test_old_trade_without_history_does_not_calibrate(conn):
    from datetime import timedelta
    from pricempire_mcp.db import utcnow
    cfg = config.load()
    snapshot.ingest(conn, [price_entry("AK-47 | Redline (Field-Tested)", 2000)])
    iid = conn.execute("SELECT id FROM items").fetchone()[0]
    r = portfolio.record_trade(conn, cfg, side="buy", item_id=iid, qty=1, unit_price=50.0, market="csfloat",
                               when=utcnow() - timedelta(days=60))
    assert r["buff_ask_usd"] is None and r["ratio_sample"] is None


def test_default_sell_fee_includes_withdraw(conn):
    cfg = config.load()
    snapshot.ingest(conn, [price_entry("AK-47 | Redline (Field-Tested)", 2000)])
    iid = conn.execute("SELECT id FROM items").fetchone()[0]
    portfolio.record_trade(conn, cfg, side="buy", item_id=iid, qty=1, unit_price=100.0, market="csfloat")
    portfolio.record_trade(conn, cfg, side="sell", item_id=iid, qty=1, unit_price=100.0, market="csfloat")
    fee = conn.execute("SELECT fee_pct FROM trades WHERE side='sell'").fetchone()[0]
    m = cfg["markets"]["csfloat"]
    assert fee == pytest.approx((1 - (1 - m["sell_fee"] / 100) * (1 - m["withdraw"] / 100)) * 100)


def test_buy_trades_teach_sell_trades_and_outliers_do_not(conn):
    from pricempire_mcp import analysis
    cfg = config.load()
    snapshot.ingest(conn, [price_entry("AK-47 | Redline (Field-Tested)", 2000)])
    iid = conn.execute("SELECT id FROM items").fetchone()[0]
    quote = analysis.load_quotes(conn, [iid])[iid]
    portfolio.record_trade(conn, cfg, side="buy", item_id=iid, qty=3, unit_price=90.0, market="csfloat")  # 18 USD
    before = analysis.market_ratios(conn)
    assert analysis.ratio(cfg, before, quote, "csfloat", "buy")[1].startswith("sua compra")
    r0, before_label = analysis.ratio(cfg, before, quote, "csfloat", "buy")
    portfolio.record_trade(conn, cfg, side="sell", item_id=iid, qty=1, unit_price=90.0, market="csfloat")  # in band
    assert analysis.ratio(cfg, analysis.market_ratios(conn), quote, "csfloat", "buy") == (r0, before_label)
    portfolio.record_trade(conn, cfg, side="buy", item_id=iid, qty=1, unit_price=200.0, market="csfloat")  # 2x ask
    assert analysis.ratio(cfg, analysis.market_ratios(conn), quote, "csfloat", "buy")[0] == r0
