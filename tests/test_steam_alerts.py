import pytest
from conftest import price_entry

from pricempire_mcp import alerts, snapshot, steam


def test_parse_inventory_with_trade_protection():
    data = {"success": 1,
            "assets": [{"assetid": "111", "classid": "1", "instanceid": "0"},
                       {"assetid": "222", "classid": "2", "instanceid": "0"},
                       {"assetid": "bad", "classid": "1", "instanceid": "0"}],
            "descriptions": [
                {"classid": "1", "instanceid": "0", "market_hash_name": "AK-47 | Redline (Field-Tested)",
                 "tradable": 0, "marketable": 0,
                 "owner_descriptions": [{"value": "⇆ Tradable/Marketable After Dec 2, 2026 (8:00:00) GMT"}]},
                {"classid": "2", "instanceid": "0", "market_hash_name": "Kilowatt Case", "tradable": 1, "marketable": 1}]}
    items, complete = steam.parse_inventory(data)
    assert complete
    assert [i["assetid"] for i in items] == ["111", "222"]
    assert items[0]["protected_until"] == "2026-12-02T08:00:00+00:00"
    assert items[1]["protected_until"] is None
    assert steam.parse_inventory({**data, "more_items": 1})[1] is False


def test_private_inventory():
    with pytest.raises(ValueError):
        steam.parse_inventory({"success": 0})


def test_steam_id_from_urls():
    c = None  # numeric ids never touch the network
    assert steam.resolve_steam_id(c, "https://steamcommunity.com/profiles/76561198000000001/inventory/") == "76561198000000001"
    assert steam.resolve_steam_id(c, "76561198000000001") == "76561198000000001"
    with pytest.raises(ValueError):
        steam.resolve_steam_id(c, "https://evil.example/whatever/76561198000000002")


def test_apply_removes_sold_assets_only_on_complete_fetch(conn):
    snapshot.ingest(conn, [price_entry("Kilowatt Case", 50)])
    a = {"name": "Kilowatt Case", "tradable": 1, "marketable": 1, "protected_until": None}
    steam.apply(conn, [{**a, "assetid": "1"}, {**a, "assetid": "2"}], True)
    assert steam.apply(conn, [{**a, "assetid": "1"}], False)["removed"] == 0
    assert conn.execute("SELECT COUNT(*) FROM inventory").fetchone()[0] == 2
    import time; time.sleep(1.1)  # imported_at has 1 s resolution
    assert steam.apply(conn, [{**a, "assetid": "1"}], True)["removed"] == 1


def test_alert_fires_once(conn):
    snapshot.ingest(conn, [price_entry("AK-47 | Redline (Field-Tested)", 2000)])
    iid = conn.execute("SELECT id FROM items").fetchone()[0]
    alerts.add(conn, iid, "below", 21.0)
    alerts.add(conn, iid, "above", 30.0)
    assert alerts.check(conn) == 1
    assert alerts.check(conn) == 0
    fired = alerts.pop_unseen(conn)
    assert len(fired) == 1 and fired[0]["fired_price_usd"] == 20.0
    assert alerts.pop_unseen(conn) == []
