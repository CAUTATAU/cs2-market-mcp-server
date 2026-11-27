"""Settings. Defaults below; override any key in <data dir>/config.toml (re-read on every call)."""
import os
import tomllib
from pathlib import Path

ENV_FILE = Path(__file__).resolve().parent.parent / ".env"


def load_dotenv(path: Path = ENV_FILE) -> None:
    """Minimal .env reader (KEY=value lines). Real env vars win over the file."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        v = v.strip().strip('"').strip("'")
        if v:
            os.environ.setdefault(k.strip(), v)


load_dotenv()

DATA_DIR = Path(os.environ.get("PRICEMPIRE_MCP_HOME") or Path(os.environ.get("APPDATA", Path.home())) / "pricempire-mcp")

# Fee/ratio numbers are rough estimates — edit config.toml with what you really pay.
# ratio_buy = starting point for what you pay on that market / Buff163 lowest ask, used until real prices
# arrive (observed_price_brl in assess_buy, or record_trade buys). ratio_sell = how far below the Buff ask you sell.
DEFAULTS = {
    "user_markets": ["csfloat", "csmoney", "youpin", "buffmarket"],
    "default_buy_market": "csfloat",
    "default_funding": "pix",
    "min_price_usd": 3.0,
    "manual_usd_brl": 5.40,  # last-resort FX if the Banco Central PTAX is unreachable
    "snapshots_per_day": 3,
    "funding_pct": {"card_iof": 3.5, "pix": 1.5, "balance": 0.0},
    "markets": {
        "buff":       {"buy_fee": 0.0, "sell_fee": 2.5, "withdraw": 1.0, "fixed_in_brl": 0.0, "fixed_out_brl": 0.0, "ratio_buy": 1.00, "ratio_sell": 1.00},
        "buffmarket": {"buy_fee": 0.0, "sell_fee": 2.5, "withdraw": 2.0, "fixed_in_brl": 0.0, "fixed_out_brl": 0.0, "ratio_buy": 1.00, "ratio_sell": 1.00},
        "csfloat":    {"buy_fee": 0.0, "sell_fee": 2.0, "withdraw": 2.5, "fixed_in_brl": 0.0, "fixed_out_brl": 0.0, "ratio_buy": 1.05, "ratio_sell": 1.00},
        "youpin":     {"buy_fee": 0.0, "sell_fee": 1.0, "withdraw": 1.0, "fixed_in_brl": 0.0, "fixed_out_brl": 0.0, "ratio_buy": 1.00, "ratio_sell": 0.97},
        "csmoney":    {"buy_fee": 0.0, "sell_fee": 5.0, "withdraw": 3.0, "fixed_in_brl": 0.0, "fixed_out_brl": 0.0, "ratio_buy": 1.20, "ratio_sell": 1.05},
        "steam":      {"buy_fee": 0.0, "sell_fee": 15.0, "withdraw": 0.0, "fixed_in_brl": 0.0, "fixed_out_brl": 0.0, "ratio_buy": 1.35, "ratio_sell": 1.30},
    },
}


def load() -> dict:
    cfg = {k: (v.copy() if isinstance(v, dict) else v) for k, v in DEFAULTS.items()}
    cfg["markets"] = {m: dict(v) for m, v in DEFAULTS["markets"].items()}
    path = DATA_DIR / "config.toml"
    user = {}
    try:  # a typo in config must not break every tool
        if path.exists():
            with open(path, "rb") as f:
                user = tomllib.load(f)
        elif text := os.environ.get("PRICEMPIRE_CONFIG_TOML"):  # hosted: same TOML in an env var
            user = tomllib.loads(text)
    except (tomllib.TOMLDecodeError, OSError) as e:
        cfg["_config_error"] = str(e)
    if user:
        for k, v in user.items():
            if k == "markets":
                for m, mv in v.items():
                    cfg["markets"].setdefault(m, dict(DEFAULTS["markets"]["buff"])).update(mv)
            elif isinstance(v, dict) and isinstance(cfg.get(k), dict):
                cfg[k].update(v)
            else:
                cfg[k] = v
    return cfg
