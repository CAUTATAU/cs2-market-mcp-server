from pathlib import Path

import pytest

from conftest import price_entry
from pricempire_mcp import analysis, config, db, server, snapshot

NAME = "Scarlet Shamagh FT"
DOPPLER = "★ Karambit | Doppler (Factory New)"
FULL = "Sport Gloves | Scarlet Shamagh (Field-Tested)"


@pytest.fixture
def tool(conn, monkeypatch):
    """Server tools reading the test DB; item at US$ 20 (R$ 100 at the test rate of 5)."""
    path = conn.execute("PRAGMA database_list").fetchone()[2]
    snapshot.ingest(conn, [price_entry(FULL, 2000), price_entry(DOPPLER, 30000)])
    monkeypatch.setattr(server, "connect", lambda: db.connect(Path(path)))
    return conn


def obs_count(conn):
    return conn.execute("SELECT COUNT(*) FROM market_obs").fetchone()[0]


def line(out, start):
    return next(ln for ln in out.splitlines() if ln.startswith(start))


def test_typed_price_learned_only_with_write_scope(tool, monkeypatch):
    monkeypatch.setattr(server, "write_denied", lambda: "sem permissão")
    out = server.assess_buy(NAME, market="csfloat", observed_price_brl=120)
    assert "não aprendido" in out and obs_count(tool) == 0
    monkeypatch.setattr(server, "write_denied", lambda: None)
    out = server.assess_buy(NAME, market="csfloat", observed_price_brl=120)
    assert "(preço informado)" in out and "não aprendido" not in out
    assert tool.execute("SELECT src FROM market_obs").fetchall()[0][0] == "user"


def test_model_built_before_storing_typed_price(tool, monkeypatch):
    monkeypatch.setattr(server, "write_denied", lambda: None)
    base = line(server.assess_buy(NAME, market="csfloat"), "Saída alvo")
    out = server.assess_buy(NAME, market="csfloat", observed_price_brl=130)
    assert line(out, "Saída alvo").split("→")[0] == base.split("→")[0]  # own price must not move the exit
    assert "R$ 130,00" in line(out, "Compra")
    assert line(server.assess_buy(NAME, market="csfloat"), "Saída alvo") != base  # next call has learned it
    low = server.assess_buy(NAME, market="csfloat", observed_price_brl=100)
    assert line(low, "Saída alvo").split("→")[1] != line(out, "Saída alvo").split("→")[1]


def test_price_shows_origin_labels(tool, monkeypatch):
    monkeypatch.setattr(server, "write_denied", lambda: None)
    assert "padrão do config" in line(server.price(NAME), "- csfloat")
    server.assess_buy(NAME, market="csfloat", observed_price_brl=120)
    assert "preço informado" in line(server.price(NAME), "- csfloat")


def test_record_trade_reports_ratio_and_band(tool, monkeypatch):
    monkeypatch.setattr(server, "write_denied", lambda: None)
    ok = server.record_trade("buy", FULL, 110, "csfloat")
    assert "vira a referência" in ok
    bad = server.record_trade("buy", FULL, 200, "csfloat")
    assert "não usado" in bad


def test_data_status_shows_estimate_line(tool):
    assert "Estimativa (× ask Buff)" in server.data_status()


def test_fix_round_wording_and_footer(tool, monkeypatch):
    monkeypatch.setattr(server, "write_denied", lambda: None)
    assert "padrão do config — informe o preço real" in line(server.price(NAME), "- csfloat")
    assert "(ESTIMADO: padrão do config)" in server.assess_buy(NAME, market="csfloat")
    assert "senão média aprendida" in server.find_dips(min_drop_pct=0)
    assert "0 item(ns) com preço próprio" in line(server.data_status(), "**Estimativa")
    ok = server.record_trade("buy", FULL, 110, "csfloat")
    assert "Preço vs Buff ask: 1,100 — vira a referência" in ok
    assert "csfloat 1,06× (aprendido de 1 item(ns)" in server.data_status() and "1 item(ns) com preço próprio" in server.data_status()
    assert "Preço vs Buff ask: 2,000 — fora de 0,6–1,6× o Buff, não usado." in server.record_trade("buy", FULL, 200, "csfloat")


def test_confirmation_buff_and_backdated_wording(tool, monkeypatch):
    monkeypatch.setattr(server, "write_denied", lambda: None)
    out = server.assess_buy(NAME, market="csfloat", observed_price_brl=120)
    assert "Preço guardado como referência de csfloat por 14 dias" in out
    assert "vira a referência" not in server.record_trade("buy", FULL, 100, "buff")
    old = server.record_trade("buy", FULL, 110, "csfloat", date=db.utcnow().date().isoformat())
    assert "por até 14 dias a partir da data da compra" in old


def test_data_status_shows_pattern_pool_and_ratio_uses_it(tool, monkeypatch):
    monkeypatch.setattr(server, "write_denied", lambda: None)
    server.assess_buy(DOPPLER, market="csfloat", observed_price_brl=1500 * 0.9)  # 0.9x of R$ 1500
    assert "★ " in line(server.data_status(), "**Estimativa")
    cfg, ratios = config.load(), analysis.market_ratios(tool)
    q = {"id": -1, "A": 1.0, "pattern": True}
    r_pat, label = analysis.ratio(cfg, ratios, q, "csfloat", "buy")
    r_norm, label_norm = analysis.ratio(cfg, ratios, {**q, "pattern": False}, "csfloat", "buy")
    assert label.startswith("aprendido") and label_norm == "padrão do config" and r_pat != r_norm


def test_data_status_shows_accuracy_line(tool, monkeypatch):
    monkeypatch.setattr(server, "write_denied", lambda: None)
    assert "ainda sem checagens" in line(server.data_status(), "**Acerto das estimativas (30 d)")
    server.assess_buy(NAME, market="csfloat", observed_price_brl=120)
    out = line(server.data_status(), "**Acerto das estimativas (30 d)")
    assert "csfloat erro médio" in out and "1 checagens" in out and "padrão do config" in out
