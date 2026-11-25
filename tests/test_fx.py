from datetime import date, timedelta

from pricempire_mcp import fx


def test_previous_business_day_rate_is_not_cached_as_today(conn, monkeypatch):
    fx._soft.clear()
    today = date.today()
    monkeypatch.setattr(fx, "_fetch_ptax", lambda day: (5.5, day - timedelta(days=1)))
    assert fx.usd_brl(conn, today) == (5.5, "ptax_prev")
    assert conn.execute("SELECT COUNT(*) FROM fx").fetchone()[0] == 0
    monkeypatch.setattr(fx, "_fetch_ptax", lambda day: (5.5, day - timedelta(days=1)))
    past = today - timedelta(days=10)  # a past weekend/holiday won't change: cache it
    assert fx.usd_brl(conn, past) == (5.5, "ptax")
    fx._soft.clear()


def test_fallback_when_ptax_down(conn, monkeypatch):
    fx._soft.clear()
    monkeypatch.setattr(fx, "_fetch_ptax", lambda day: None)
    rate, src = fx.usd_brl(conn, date.today())
    assert src == "manual" and rate > 1
    fx._soft.clear()
