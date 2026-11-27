import json
from datetime import timedelta

import httpx
import pytest

from pricempire_mcp import analysis, api, csfloat
from pricempire_mcp.db import iso, kv_get, kv_set, utcnow

NAME = "AK-47 | Redline (Field-Tested)"
Q = {"id": 1, "name": NAME, "A": 20.0, "M7": 20.0, "upd": None}


def quote(**kw):
    return {**Q, "upd": iso(utcnow()), **kw}


def body(price=1800, name=NAME):
    return {"data": [{"id": "1", "type": "buy_now", "price": price, "state": "listed",
                      "reference": {"base_price": 1790, "predicted_price": 1760, "quantity": 710},
                      "item": {"market_hash_name": name, "float_value": 0.3, "is_stattrak": False,
                               "is_souvenir": False}}], "cursor": "x"}


@pytest.fixture
def http(monkeypatch):
    monkeypatch.setenv("CSFLOAT_API_KEY", "k-teste")
    calls = []
    state = {"resp": lambda: httpx.Response(200, json=body())}

    def handler(request):
        calls.append(request)
        return state["resp"]()

    monkeypatch.setattr(csfloat, "_transport", httpx.MockTransport(handler))
    return calls, state


def n_obs(conn):
    return conn.execute("SELECT COUNT(*) FROM market_obs").fetchone()[0]


def n_chk(conn):
    return conn.execute("SELECT COUNT(*) FROM est_check").fetchone()[0]


def test_request_shape_parse_and_store(conn, http):
    calls, _ = http
    assert csfloat.lowest(conn, quote()) == (18.0, "CSFloat ao vivo")
    req = calls[0]
    assert req.method == "GET" and str(req.url).split("?")[0] == csfloat.URL
    assert dict(req.url.params) == {"market_hash_name": NAME, "sort_by": "lowest_price", "limit": "1",
                                    "type": "buy_now"}
    assert req.headers["Authorization"] == "k-teste"
    assert [tuple(r) for r in conn.execute("SELECT src FROM market_obs")] == [("live",)]
    assert api.usage(conn)["used"] == 0
    assert "ok" in kv_get(conn, "csfloat_last")


def test_cached_15_min(conn, http):
    calls, _ = http
    csfloat.lowest(conn, quote(), predicted=(1.0, "padrão do config"))
    assert csfloat.lowest(conn, quote(), predicted=(1.0, "padrão do config")) == (18.0, "CSFloat ao vivo")
    assert len(calls) == 1 and n_chk(conn) == 1
    conn.execute("UPDATE market_obs SET ts=?", (iso(utcnow() - timedelta(minutes=16)),))
    csfloat.lowest(conn, quote())
    assert len(calls) == 2


def test_recent_typed_price_counts_as_cache(conn, http):
    calls, _ = http
    analysis.observe(conn, quote(), "csfloat", 17.0, "user")
    assert csfloat.lowest(conn, quote()) == (17.0, "preço informado")
    assert calls == []


@pytest.mark.parametrize("resp,pauses,last", [
    (lambda: httpx.Response(200, json=body(name="M4A1-S | Cyrex (Field-Tested)")), False, "outro item: M4A1-S"),
    (lambda: httpx.Response(200, json={"data": [], "cursor": "x"}), False, "sem anúncio"),
    (lambda: httpx.Response(200, json={"data": "x", "secret": 1}), True, "resposta inesperada: data, secret"),
    (lambda: httpx.Response(200, content=b"<html>"), True, "JSONDecodeError"),
    (lambda: httpx.Response(200, json=body(price="abc")), True, "resposta inesperada"),
    (lambda: httpx.Response(200, json=body(price=0)), True, "resposta inesperada"),
    (lambda: httpx.Response(200, json=body(price=10000)), False, "fora de 0,6–1,6"),
])
def test_rejects_mismatch_garbage_implausible(conn, http, resp, pauses, last):
    calls, state = http
    state["resp"] = resp
    assert csfloat.lowest(conn, quote()) is None
    assert n_obs(conn) == 0
    assert bool(kv_get(conn, "csfloat_blocked_until")) == pauses
    assert last in kv_get(conn, "csfloat_last")
    assert "pausado" in csfloat.status(conn) if pauses else "pausado" not in csfloat.status(conn)


def test_skips_without_key_phase_name_or_stale_buff(conn, http, monkeypatch):
    calls, _ = http
    stale = quote(upd=iso(utcnow() - timedelta(hours=13)))
    assert csfloat.lowest(conn, stale) is None
    assert csfloat.lowest(conn, quote(name="Doppler Ruby | ★ Karambit | Doppler (Factory New) - Ruby")) is None
    assert csfloat.lowest(conn, quote(name="★ Karambit | Doppler (Factory New) - Ruby")) is None
    monkeypatch.setenv("CSFLOAT_API_KEY", " ")
    assert csfloat.lowest(conn, quote()) is None
    assert calls == [] and "desligado" in csfloat.status(conn)


def _timeout():
    raise httpx.ReadTimeout("slow")


@pytest.mark.parametrize("resp,minutes", [
    (lambda: httpx.Response(500), 10), (lambda: httpx.Response(429), 60),
    (lambda: httpx.Response(401), 1440), (_timeout, 10)])
def test_failures_pause_and_never_leak_key(conn, http, caplog, resp, minutes):
    import logging
    caplog.set_level(logging.DEBUG)
    calls, state = http
    state["resp"] = resp
    assert csfloat.lowest(conn, quote()) is None
    until = kv_get(conn, "csfloat_blocked_until")
    from pricempire_mcp.db import parse_ts
    assert abs((parse_ts(until) - utcnow()).total_seconds() - minutes * 60) < 5
    assert csfloat.lowest(conn, quote()) is None and len(calls) == 1
    assert "pausado" in csfloat.status(conn)
    assert "k-teste" not in caplog.text
    dump = repr([tuple(r) for t in ("kv", "market_obs", "est_check") for r in conn.execute(f"SELECT * FROM {t}")])
    assert "csfloat_last" in dump
    assert "k-teste" not in dump


def test_daily_cap_counts_attempts_and_resets(conn, http):
    calls, _ = http
    today = utcnow().date().isoformat()
    kv_set(conn, "csfloat_day", {"day": today, "n": 60})
    assert csfloat.lowest(conn, quote()) is None and calls == []
    assert "60/60" in csfloat.status(conn)
    kv_set(conn, "csfloat_day", {"day": (utcnow() - timedelta(days=1)).date().isoformat(), "n": 60})
    assert csfloat.lowest(conn, quote()) == (18.0, "CSFloat ao vivo")
    assert kv_get(conn, "csfloat_day") == {"day": today, "n": 1}
    assert not conn.in_transaction


def test_live_price_records_prediction_check(conn, http):
    csfloat.lowest(conn, quote(), predicted=(0.97, "padrão do config"))
    assert n_chk(conn) == 1


def test_lowest_never_raises_even_if_error_bookkeeping_fails(conn, http, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("db locked")
    monkeypatch.setattr(csfloat.analysis, "observe", boom)
    monkeypatch.setattr(csfloat, "kv_set", boom)
    assert csfloat.lowest(conn, quote()) is None


def test_unexpected_shape_message_is_bounded(conn, http):
    _, state = http
    state["resp"] = lambda: httpx.Response(200, json={f"campo{i}": 1 for i in range(100)} | {"data": "x"})
    assert csfloat.lowest(conn, quote()) is None
    assert len(kv_get(conn, "csfloat_last").split(" ", 1)[1]) <= 80
