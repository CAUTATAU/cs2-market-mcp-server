import sqlite3
from pathlib import Path

import pytest
from conftest import price_entry

from pricempire_mcp import analysis, config, db, portfolio, server, snapshot

GLOVE = "★ Sport Gloves | Scarlet Shamagh (Field-Tested)"
RUBY = "★ Karambit | Doppler (Factory New) - Ruby"


@pytest.fixture
def tool(conn, monkeypatch):
    path = conn.execute("PRAGMA database_list").fetchone()[2]
    snapshot.ingest(conn, [price_entry(GLOVE, 20000, med={7: 21000, 30: 20000, 90: 18000}),
                           price_entry(RUBY, 300000)])
    monkeypatch.setattr(server, "connect", lambda: db.connect(Path(path)))
    monkeypatch.setattr(server, "write_denied", lambda: None)
    return conn


def iid(conn, name):
    return conn.execute("SELECT id FROM items WHERE name=?", (name,)).fetchone()[0]


def test_old_database_gets_exemplar_columns(tmp_path):
    p = tmp_path / "old.sqlite"
    raw = sqlite3.connect(p)
    raw.execute("CREATE TABLE trades(id INTEGER PRIMARY KEY, ts TEXT, side TEXT, item_id INTEGER, qty INTEGER,"
                " unit_price REAL, currency TEXT, fx_brl REAL, unit_usd REAL, market TEXT, fee_pct REAL,"
                " funding_pct REAL, fixed_brl REAL, buff_ask_usd REAL, note TEXT)")
    raw.commit()
    raw.close()
    c = db.connect(p)
    cols = {r[1] for r in c.execute("PRAGMA table_info(trades)")}
    assert {"float_val", "seed", "phase"} <= cols
    db.connect(p).close()  # second connect must not fail on the already-added columns


def test_sell_with_float_takes_that_exemplar_not_the_oldest(conn):
    cfg = config.load()
    snapshot.ingest(conn, [price_entry(GLOVE, 20000)])
    i = iid(conn, GLOVE)
    for f, price in ((0.151, 900.0), (0.380, 1200.0)):
        portfolio.record_trade(conn, cfg, side="buy", item_id=i, qty=1, unit_price=price, market="csfloat",
                               float_val=f, seed=100)
    portfolio.record_trade(conn, cfg, side="sell", item_id=i, qty=1, unit_price=1500.0, market="csfloat", float_val=0.380)
    pos = portfolio.positions(conn, cfg, mark="ask")["positions"][0]
    assert [e["float_val"] for e in pos["exemplars"]] == [0.151]
    with pytest.raises(ValueError, match="float"):
        portfolio.record_trade(conn, cfg, side="sell", item_id=i, qty=1, unit_price=1500.0, market="csfloat", float_val=0.5)


def test_float_needs_single_unit_and_valid_range(conn):
    cfg = config.load()
    snapshot.ingest(conn, [price_entry(GLOVE, 20000)])
    i = iid(conn, GLOVE)
    with pytest.raises(ValueError):
        portfolio.record_trade(conn, cfg, side="buy", item_id=i, qty=2, unit_price=100.0, market="csfloat", float_val=0.1)
    with pytest.raises(ValueError):
        portfolio.record_trade(conn, cfg, side="buy", item_id=i, qty=1, unit_price=100.0, market="csfloat", float_val=1.5)


def test_plain_sell_keeps_the_exemplar(conn):
    cfg = config.load()
    snapshot.ingest(conn, [price_entry(GLOVE, 20000)])
    i = iid(conn, GLOVE)
    portfolio.record_trade(conn, cfg, side="buy", item_id=i, qty=1, unit_price=900.0, market="csfloat", float_val=0.151)
    portfolio.record_trade(conn, cfg, side="buy", item_id=i, qty=1, unit_price=800.0, market="csfloat")
    portfolio.record_trade(conn, cfg, side="sell", item_id=i, qty=1, unit_price=900.0, market="csfloat")
    pos = portfolio.positions(conn, cfg, mark="ask")["positions"][0]
    assert pos["qty"] == 1 and pos["exemplars"][0]["float_val"] == 0.151


def test_record_trade_tool_shows_exemplar_and_portfolio_lists_it(tool):
    out = server.record_trade("buy", GLOVE, 900.0, "csfloat", float_value=0.151, seed=321)
    assert "float 0.151" in out and "seed 321" in out
    assert "Exemplares registrados" in server.portfolio()


def test_category_index_median_and_filter(tool):
    out = server.category_index("glove")
    assert "1 itens analisados" in out and "+11.1%" in out.replace(",", ".")  # 30d vs 90d: 20000/18000
    assert "Nenhum item" in server.category_index("glove", name_contains="bloodsport")
    knife = server.category_index("knife", name_contains="doppler ruby")  # filter keeps the phase item, flat prices
    assert "1 itens analisados" in knife and "+0,0%" in knife


def test_category_trend_ignores_thin_and_stale(conn):
    cfg = config.load()
    snapshot.ingest(conn, [price_entry(GLOVE, 20000, count=2)])
    assert analysis.category_trend(conn, cfg, "glove") is None


def test_sell_plan_scenarios_and_missing_price(tool):
    server.record_trade("buy", GLOVE, 1000.0, "csfloat")
    out = server.sell_plan()
    row = next(ln for ln in out.splitlines() if GLOVE.replace("|", "·") in ln)
    assert row.count("R$") >= 4 and "0 d" in row  # custo + 3 cenários, comprado hoje


def test_sell_plan_empty(tool):
    assert "Nenhuma posição" in server.sell_plan()
