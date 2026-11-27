from datetime import timedelta

import httpx
import pytest

from pricempire_mcp import api
from pricempire_mcp.db import iso, kv_get, utcnow


def client(status=200, body="[]", headers=None, counter=None):
    def handler(req):
        if counter is not None:
            counter.append(req)
        assert req.headers["Authorization"] == "Bearer test-key"
        return httpx.Response(status, text=body, headers=headers or {})
    return httpx.Client(base_url=api.BASE_URL, transport=httpx.MockTransport(handler))


def fill_ledger(conn, n, endpoint="/x", status=200, ago=timedelta(hours=1)):
    ts = iso(utcnow() - ago)
    conn.executemany("INSERT INTO call_ledger(ts_utc, endpoint, reason, status) VALUES(?,?,?,?)",
                     [(ts, endpoint, "manual", status)] * n)


def test_success_is_ledgered(conn):
    assert api.request(conn, "GET", "/v4/trader/declining", {"period": "7d"}, client=client(body='{"items":[]}')) == {"items": []}
    row = conn.execute("SELECT endpoint, status FROM call_ledger").fetchone()
    assert tuple(row) == ("/v4/trader/declining", 200)


def test_hard_stop_never_sends(conn):
    fill_ledger(conn, api.HARD_STOP_AT)
    sent = []
    with pytest.raises(api.QuotaError):
        api.request(conn, "GET", "/v4/trader/declining", client=client(counter=sent), force=True)
    assert sent == []


def test_force_needed_above_900(conn):
    fill_ledger(conn, api.FORCE_AT)
    with pytest.raises(api.QuotaError):
        api.request(conn, "GET", "/a", client=client())
    api.request(conn, "GET", "/a", client=client(), force=True)


def test_auto_stops_at_700(conn):
    fill_ledger(conn, api.AUTO_STOP_AT)
    with pytest.raises(api.QuotaError):
        api.request(conn, "GET", "/a", reason="auto", client=client())


def test_prices_min_gap(conn):
    fill_ledger(conn, 1, endpoint=api.PRICES, ago=timedelta(hours=3))
    with pytest.raises(api.QuotaError):  # automatic snapshots keep the 4h gap (manual: see test_manual_*)
        api.request(conn, "GET", api.PRICES, reason="auto", client=client(), force=True)


def test_failed_calls_still_count(conn):
    with pytest.raises(api.ApiError):
        api.request(conn, "GET", "/a", client=client(status=400, body="bad"))
    assert api.usage(conn)["used"] == 1


def test_429_backoff_then_cycle_lock(conn):
    with pytest.raises(api.ApiError):
        api.request(conn, "GET", "/a", client=client(status=429, body="slow down", headers={"Retry-After": "60"}))
    assert kv_get(conn, "lock_kind") == "backoff"
    conn.execute("DELETE FROM kv WHERE key='blocked_until'")  # pretend the backoff passed
    with pytest.raises(api.ApiError):
        api.request(conn, "GET", "/a", client=client(status=429, body="slow down"))
    assert kv_get(conn, "lock_kind") == "cycle"
    with pytest.raises(api.QuotaError):
        api.request(conn, "GET", "/a", client=client())


def test_quota_message_locks_immediately(conn):
    with pytest.raises(api.ApiError):
        api.request(conn, "GET", "/a", client=client(status=429, body='{"message":"Monthly quota exceeded"}'))
    assert kv_get(conn, "lock_kind") == "cycle"


def test_5xx_retried_once(conn):
    sent = []
    with pytest.raises(api.ApiError):
        api.request(conn, "GET", "/a", client=client(status=503, counter=sent))
    assert len(sent) == 2 and api.usage(conn)["used"] == 2


def test_in_flight_prices_call_blocks_second_download(conn):
    # A process killed mid-download leaves status NULL; it must still count for the 4h gap.
    conn.execute("INSERT INTO call_ledger(ts_utc, endpoint, reason, status) VALUES(?,?,?,NULL)",
                 (iso(utcnow() - timedelta(minutes=20)), api.PRICES, "auto"))
    with pytest.raises(api.QuotaError):
        api.request(conn, "GET", api.PRICES, client=client(), force=True)


def test_auto_list_fetch_is_deduped_across_processes(conn):
    api.request(conn, "GET", "/v4/trader/declining", {"period": "7d", "limit": 100}, reason="auto", client=client(body="{}"))
    with pytest.raises(api.QuotaError):
        api.request(conn, "GET", "/v4/trader/declining", {"limit": 100, "period": "7d"}, reason="auto", client=client())
    api.request(conn, "GET", "/v4/trader/declining", {"period": "1d", "limit": 100}, reason="auto", client=client(body="{}"))


def test_plain_rate_limit_429_is_short_backoff(conn):
    with pytest.raises(api.ApiError):
        api.request(conn, "GET", "/a", client=client(status=429, body='{"message":"Rate limit exceeded"}'))
    assert kv_get(conn, "lock_kind") == "backoff"


def test_auto_has_no_inline_retry(conn):
    sent = []
    with pytest.raises(api.ApiError):
        api.request(conn, "GET", "/a", reason="auto", client=client(status=503, counter=sent))
    assert len(sent) == 1


def test_check_is_dry(conn):
    api.check(conn, "/a")
    assert api.usage(conn)["used"] == 0
    fill_ledger(conn, api.HARD_STOP_AT)
    with pytest.raises(api.QuotaError):
        api.check(conn, "/a", force=True)


def test_auto_refresh_backs_off_after_failure(conn, monkeypatch):
    from pricempire_mcp import snapshot

    def boom(*a, **k):
        raise api.ApiError(500, "down")
    monkeypatch.setattr(snapshot, "run_snapshot", boom)
    monkeypatch.setattr(snapshot, "refresh_list", boom)
    out = snapshot.auto_refresh(conn)
    assert "falhou" in out[-1]
    assert snapshot.auto_refresh(conn)[0].startswith("em backoff")


def test_missing_key(conn, monkeypatch):
    monkeypatch.delenv("PRICEMPIRE_API_KEY")
    with pytest.raises(api.QuotaError):
        api.request(conn, "GET", "/a", client=client())


def _prices_row(conn, minutes_ago, reason):
    conn.execute("INSERT INTO call_ledger(ts_utc, endpoint, reason, status) VALUES(?,?,?,200)",
                 (iso(utcnow() - timedelta(minutes=minutes_ago)), api.PRICES, reason))


def test_manual_snapshot_needs_only_30_min(conn):
    _prices_row(conn, 29, "auto")
    with pytest.raises(api.QuotaError, match="30 min"):
        api.check(conn, api.PRICES, reason="manual")
    conn.execute("DELETE FROM call_ledger")
    _prices_row(conn, 31, "auto")
    api.check(conn, api.PRICES, reason="manual")  # allowed
    with pytest.raises(api.QuotaError, match="4h"):
        api.check(conn, api.PRICES, reason="auto")  # the automatic one still waits 4h


def test_manual_snapshots_capped_per_day(conn):
    now = utcnow()
    if now.hour == 0 and now.minute < 40:
        pytest.skip("rows would spill into yesterday (UTC)")
    for i in range(api.MANUAL_PRICES_PER_DAY):
        conn.execute("INSERT INTO call_ledger(ts_utc, endpoint, reason, status) VALUES(?,?,?,200)",
                     (iso(now.replace(hour=0, minute=1, second=i)), api.PRICES, "manual"))
    with pytest.raises(api.QuotaError, match="por dia"):
        api.check(conn, api.PRICES, reason="manual")
