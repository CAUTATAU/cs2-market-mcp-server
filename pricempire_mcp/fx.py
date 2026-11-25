"""USD→BRL from the Banco Central PTAX (free, no key). Weekends/holidays use the last business day."""
import logging
import time
from datetime import date, timedelta

import httpx

from . import config

log = logging.getLogger("pricempire_mcp.fx")

PTAX_URL = ("https://olinda.bcb.gov.br/olinda/servico/PTAX/versao/v1/odata/"
            "CotacaoDolarPeriodo(dataInicial=@dataInicial,dataFinalCotacao=@dataFinalCotacao)")
SOFT_TTL_S = 3600
_soft: dict[str, tuple[float, str, float]] = {}  # day -> (rate, source, monotonic) for rates that may still change


def _fetch_ptax(day: date) -> tuple[float, date] | None:
    """(rate, quote date) of the last PTAX on or before `day`."""
    start = day - timedelta(days=10)
    params = {"@dataInicial": f"'{start:%m-%d-%Y}'", "@dataFinalCotacao": f"'{day:%m-%d-%Y}'", "$format": "json"}
    try:
        r = httpx.get(PTAX_URL, params=params, timeout=15)
        r.raise_for_status()
        body = r.json()
        values = body.get("value") if isinstance(body, dict) else None
        if not isinstance(values, list) or not values or not isinstance(values[-1], dict):
            return None
        rate = float(values[-1]["cotacaoVenda"])
        quoted = date.fromisoformat(str(values[-1]["dataHoraCotacao"])[:10])
        return (rate, quoted) if 1 < rate < 50 else None  # sanity bound on untrusted data
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as e:
        log.warning("PTAX fetch failed: %s", e)
        return None


def usd_brl(conn, day: date | None = None) -> tuple[float, str]:
    """Rate for `day` (default today) and its source: ptax | ptax_prev (last business day) | carry | manual."""
    day = day or date.today()
    key = day.isoformat()
    row = conn.execute("SELECT usd_brl, source FROM fx WHERE day=?", (key,)).fetchone()
    if row:
        return row[0], row[1]
    soft = _soft.get(key)
    if soft and time.monotonic() - soft[2] < SOFT_TTL_S:
        return soft[0], soft[1]
    got = _fetch_ptax(day)
    if got:
        rate, quoted = got
        # Final only if the quote is for that exact day, or the day is in the past (weekend/holiday won't change).
        if quoted == day or day < date.today():
            conn.execute("INSERT OR REPLACE INTO fx(day, usd_brl, source) VALUES(?,?,?)", (key, rate, "ptax"))
            return rate, "ptax"
        result = (rate, "ptax_prev")
    else:
        row = conn.execute("SELECT usd_brl FROM fx WHERE day<=? ORDER BY day DESC LIMIT 1", (key,)).fetchone()
        result = (row[0], "carry") if row else (float(config.load()["manual_usd_brl"]), "manual")
    _soft[key] = (result[0], result[1], time.monotonic())
    return result
