import pytest

from pricempire_mcp import alerts, analysis, notify, snapshot

from conftest import price_entry


def _cand(iid, name="Sport Gloves | Scarlet Shamagh (Field-Tested)", grade="A", verdict="COMPRA CANDIDATA"):
    return {"name": name, "verdict": verdict, "score": 80, "drop_window": -12.0, "signals": {"grade": grade},
            "q": {"id": iid, "A": 112.65, "pattern": False}, "edge": {"edge_adj": 0.1, "break_even": 110.0}}


@pytest.fixture
def setup(conn, monkeypatch):
    monkeypatch.setenv("COWORK_TRIGGER_URL", "https://example.invalid/fire")
    monkeypatch.setenv("COWORK_TRIGGER_TOKEN", "t")
    sent = []
    monkeypatch.setattr(notify, "send", sent.append)
    rows = []
    monkeypatch.setattr(analysis, "scan", lambda *a, **k: (list(rows), None, len(rows)))
    snapshot.ingest(conn, [price_entry("AK-47 | Redline (Field-Tested)", 2000)])
    return conn, sent, rows


def test_quiet_when_nothing_new(setup):
    conn, sent, rows = setup
    rows.append(_cand(1, grade="C"))  # weak liquidity: ignored
    rows.append(_cand(2, verdict="ESPERAR"))
    assert notify.run(conn) == "sem novidades" and sent == []


def test_candidate_sent_once_per_day_and_new_alert_reported(setup):
    conn, sent, rows = setup
    rows.append(_cand(1))
    assert notify.run(conn) == "notificação enviada"
    assert "🎯" in sent[0] and "R$ 563,25" in sent[0] and "checar no csfloat até R$ 550,00" in sent[0]
    assert notify.run(conn) == "sem novidades"  # same item, same day: not repeated

    iid = conn.execute("SELECT id FROM items").fetchone()[0]
    alerts.add(conn, iid, "below", 21.0)
    alerts.check(conn)
    assert notify.run(conn) == "notificação enviada" and sent[-1].startswith("🔔 Alerta: AK-47")
    assert notify.run(conn) == "sem novidades"


def test_failed_send_is_retried_next_time(setup, monkeypatch):
    conn, sent, rows = setup
    rows.append(_cand(1))

    def boom(text):
        raise OSError("offline")
    monkeypatch.setattr(notify, "send", boom)
    assert notify.run(conn).startswith("notificação falhou")
    monkeypatch.setattr(notify, "send", sent.append)
    assert notify.run(conn) == "notificação enviada" and len(sent) == 1


def test_off_without_env(conn, monkeypatch):
    monkeypatch.delenv("COWORK_TRIGGER_URL", raising=False)
    assert notify.run(conn).startswith("notificação desligada")
