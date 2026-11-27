import os
import tempfile

# Must run before pricempire_mcp is imported: isolate data dir and never use the real key.
os.environ["PRICEMPIRE_MCP_HOME"] = tempfile.mkdtemp(prefix="pmcp-test-")
os.environ["PRICEMPIRE_API_KEY"] = "test-key"
os.environ["CSFLOAT_API_KEY"] = ""

import pytest  # noqa: E402

from pricempire_mcp import api, db, fx  # noqa: E402


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setattr(fx, "_fetch_ptax", lambda day: (5.0, day))
    monkeypatch.setattr(api, "_sleep", lambda s: None)
    c = db.connect(tmp_path / "t.sqlite")
    yield c
    c.close()


def price_entry(name, ask_c, count=200, med=None, skins_c=None, updated="now"):
    from pricempire_mcp.db import iso, utcnow
    upd = iso(utcnow()) if updated == "now" else updated
    med = med or {}
    p = {"provider_key": "buff163", "price": ask_c, "count": count, "updated_at": upd,
         "avg_7": med.get(7, ask_c), "median_7": med.get(7, ask_c), "median_30": med.get(30, ask_c),
         "median_60": med.get(60, ask_c), "median_90": med.get(90, ask_c)}
    prices = [p]
    if skins_c is not None:
        prices.append({"provider_key": "skins", "price": skins_c, "count": 20, "updated_at": upd,
                       "median_30": med.get("s30", skins_c)})
    return {"market_hash_name": name, "prices": prices}
