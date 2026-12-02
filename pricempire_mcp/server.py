"""MCP server: stdio (local) or streamable HTTP with OAuth (MCP_TRANSPORT=http, e.g. on Railway). Read tools answer from the local SQLite cache and never call Pricempire.
Only data_status(action='refresh') and the background auto-refresh spend API quota."""
import logging
import os
import sys
import threading
import time
from contextlib import closing
from datetime import datetime, timezone
from typing import Literal

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver import MCPServer

from . import alerts as alerts_mod
from . import analysis, api, config, csfloat, fx, oauth, portfolio as pf, snapshot, steam
from .db import connect, kv_get, kv_set, parse_ts, utcnow

log = logging.getLogger("pricempire_mcp")

HTTP = os.environ.get("MCP_TRANSPORT") == "http"
_auth = {}
if HTTP:
    _raw = os.environ.get("PUBLIC_URL", "")
    _base = _raw.strip().strip("'\"").rstrip("/")  # dashboards paste stray spaces/quotes
    if _base and "://" not in _base:
        _base = "https://" + _base
    if not _base.startswith("https://") and not _base.startswith("http://localhost"):
        raise SystemExit(f"Defina PUBLIC_URL com a URL pública https:// do servidor (ex.: https://x.up.railway.app). "
                         f"Recebido: {_raw!r}")
    _provider = oauth.Provider(_base, _base + "/mcp", oauth.owner_password())
    _auth = {"auth_server_provider": _provider, "auth": AuthSettings(
        issuer_url=_base, resource_server_url=_base + "/mcp", validate_token_resource=True,
        client_registration_options=ClientRegistrationOptions(
            enabled=True, valid_scopes=oauth.SCOPES, default_scopes=oauth.SCOPES),
        revocation_options=RevocationOptions(enabled=True), required_scopes=[oauth.READ])}

INSTRUCTIONS = (
        "Ferramentas de mercado de skins CS2 com dados da Pricempire (tier Trader: só Buff163 e Skins.com). "
        "Preços em BRL. Todas as consultas usam um cache local (0 chamadas de API); só data_status(action='refresh') "
        "gasta cota (1.000/mês). Preços em CSFloat/csmoney/Youpin são ESTIMADOS a partir do Buff "
        "(cada linha diz a origem: padrão do config, aprendido de preços reais ou preço informado); peça ao usuário "
        "o preço que ele vê no mercado e chame assess_buy(query, market=<mercado onde o preço foi visto>, "
        "observed_price_brl=<preço>) (sem market vale o padrão, csfloat) antes de afirmar que algo é bom negócio. Esse preço "
        "informado, e as compras registradas, ensinam a estimativa: vira a referência do item por 14 dias e entra "
        "na média do mercado. A CSFloat é consultada ao vivo, uma skin por vez, em price e em assess_buy(market='csfloat') "
        "sem preço informado; sem 'CSFloat ao vivo' na resposta, peça ao usuário o menor preço que ele vê. "
        "Quando o usuário mandar um print/screenshot de anúncios de qualquer mercado (ex.: CS.Money, Youpin), leia o "
        "menor preço do item exato (mesmo nome, desgaste, StatTrak/Souvenir) e chame assess_buy(query=<nome exato>, "
        "market=<mercado do print>, observed_price_brl=<preço em R$>) uma vez por mercado; se o item, o desgaste ou o "
        "mercado não estiverem claros no print, pergunte antes; se o preço estiver em ¥ (Youpin), peça o valor em R$ "
        "(não há conversão de CNY aqui). Nada aqui é recomendação financeira.")
mcp = MCPServer("pricempire", instructions=INSTRUCTIONS, **_auth)
if HTTP:
    oauth.setup(mcp, _provider)


def write_denied() -> str | None:
    """Over HTTP every write needs the pricempire:write scope; stdio is the local owner."""
    if not HTTP:
        return None
    token = get_access_token()
    if token and oauth.WRITE in token.scopes:
        return None
    return "Sem permissão: esta ação exige o escopo pricempire:write (reconecte e marque 'permitir alterar')."

Market = Literal["buff", "buffmarket", "csfloat", "csmoney", "youpin", "steam"]
Funding = Literal["card_iof", "pix", "balance"]


# ---------- formatting helpers ----------

def brl(v):
    if v is None:
        return "—"
    s = f"{v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"R$ {s}"


def ratio_fmt(v, digits=2):
    return f"{v:.{digits}f}".replace(".", ",")


def pct(v, signed=True):
    return "n/a" if v is None else (f"{v:+.1f}%" if signed else f"{v:.1f}%").replace(".", ",")


def _age(ts):
    if not ts:
        return "nunca"
    h = (utcnow() - parse_ts(ts)).total_seconds() / 3600
    return f"{h * 60:.0f} min" if h < 1 else f"{h:.1f} h"


def wrap(conn, body: str) -> str:
    """Prefix fired alerts, append quota warning + attribution footer."""
    head = ""
    fired = alerts_mod.pop_unseen(conn)
    if fired:
        rate, _ = fx.usd_brl(conn)
        head = "🔔 **Alertas disparados:**\n" + "\n".join(
            f"- {a['name']}: {brl(a['fired_price_usd'] * rate)} ({'≤' if a['op'] == 'below' else '≥'} {brl(a['price_usd'] * rate)})"
            for a in fired) + "\n\n"
    last = conn.execute("SELECT MAX(ts_utc) FROM snapshots").fetchone()[0]
    u = api.usage(conn)
    warn = f"\n⚠️ Cota: {u['used']}/1000 chamadas usadas." if u["used"] >= api.WARN_AT else ""
    rate, src = fx.usd_brl(conn)
    fx_note = {"ptax": "PTAX", "ptax_prev": "PTAX do último dia útil", "carry": "⚠️ último câmbio salvo",
               "manual": "⚠️ câmbio manual do config"}.get(src, src)
    return (f"{head}{body}{warn}\n\n_Dados: Pricempire.com (Buff163/Skins.com), snapshot há {_age(last)}; "
            f"US$ 1 = {brl(rate)} ({fx_note}). Informativo, não é recomendação financeira._")


def no_data(conn):
    if conn.execute("SELECT 1 FROM snapshots LIMIT 1").fetchone():
        return None
    if snapshot.lease_active(conn):
        return "Primeiro snapshot sendo baixado agora; tente de novo em ~1 minuto."
    return "Ainda não há snapshot. Rode data_status(action='refresh')."


def pick(conn, query):
    """(item, None) or (None, message listing candidates)."""
    item, cands = analysis.resolve(conn, query)
    if item:
        return item, None
    if not cands:
        return None, f"Nenhum item encontrado para “{query}”."
    return None, "Mais de um item combina; especifique:\n" + "\n".join(f"- {c['name']}" for c in cands)


def bad_market(cfg, *markets):
    """Message if any market is missing from config, else None (tools return text, never raise)."""
    missing = [m for m in markets if m not in cfg["markets"]]
    return f"Mercado sem configuração: {', '.join(missing)}. Mercados: {', '.join(cfg['markets'])}." if missing else None


def cell(name: str) -> str:
    return name.replace("|", "·").replace("\n", " ")  # item names contain '|', which breaks markdown tables


# ---------- tools ----------

@mcp.tool()
def price(query: str) -> str:
    """Preço atual de uma skin CS2 (ex.: "redline ft", "karambit doppler fn", "st ak vulcan mw").
    Mostra ask do Buff163 e Skins.com em BRL, nº de anúncios (liquidez), medianas 7/30/90d e preço
    estimado de compra/venda líquida nos mercados do usuário, com a origem de cada razão vs Buff
    (padrão do config, aprendido, preço informado). Usa o cache: 0 chamadas à Pricempire. A CSFloat é
    consultada ao vivo (uma skin por vez, até 60/dia); sem "CSFloat ao vivo" na linha, peça o menor preço que o usuário vê."""
    cfg = config.load()
    with closing(connect()) as conn:
        if msg := no_data(conn):
            return msg
        item, msg = pick(conn, query)
        if msg:
            return wrap(conn, msg)
        rate, _ = fx.usd_brl(conn)
        q = analysis.load_quotes(conn, [item["id"]]).get(item["id"], {})
        if not q.get("A"):
            return wrap(conn, f"**{item['name']}**: sem anúncio no Buff163 no último snapshot.")
        ratios = analysis.market_ratios(conn)
        live = None
        if "csfloat" in cfg["user_markets"]:
            live = csfloat.lowest(conn, q, predicted=analysis.ratio(cfg, ratios, q, "csfloat", "buy"))
        lines = [f"**{q['name']}** ({q['cls']})",
                 f"Buff163: **{brl(q['A'] * rate)}** (US$ {q['A']:.2f}) · {q['N']} anúncios · liquidez {analysis.grade(q['N'])}"]
        if q.get("S"):
            lines.append(f"Skins.com: {brl(q['S'] * rate)} ({q.get('Sn', 0)} anúncios)")
        meds = [f"{k} {brl(q[m] * rate)} ({pct((q['A'] / q[m] - 1) * 100)})" for k, m in (("7d", "M7"), ("30d", "M30"), ("90d", "M90")) if q.get(m)]
        if meds:
            lines.append("Medianas Buff (ask atual vs mediana): " + " · ".join(meds))
        lines.append("\nEstimativa nos seus mercados (compra / venda líquida após taxas):")
        for m in cfg["user_markets"] + ["steam"]:
            if m not in cfg["markets"]:
                continue
            mk = cfg["markets"][m]
            rb, cb = analysis.ratio(cfg, ratios, q, m, "buy")
            rs, cs = analysis.ratio(cfg, ratios, q, m, "sell")
            buy_usd = q["A"] * rb
            if m == "csfloat" and live:
                buy_usd, cb = live
            net = q["A"] * rs * (1 - mk["sell_fee"] / 100) * (1 - mk["withdraw"] / 100)
            tag = f"compra: {cb.replace('config', 'config — informe o preço real')}; venda: {cs}"
            extra = " — saldo Steam, não é dinheiro" if m == "steam" else ""
            lines.append(f"- {m}: {brl(buy_usd * rate)} / {brl(net * rate)} ({tag}){extra}")
        owned = pf.open_qty(conn, item["id"])
        if owned:
            lines.append(f"\nVocê tem {owned} unidade(s) registrada(s).")
        if q["pattern"]:
            lines.append("⚠️ Item sensível a padrão/fase/float: o menor ask é o exemplar mais barato, não o seu.")
        return wrap(conn, "\n".join(lines))


@mcp.tool()
def find_dips(window: Literal["7d", "30d", "90d"] = "30d", min_drop_pct: float = 10.0,
              price_min_brl: float | None = None, price_max_brl: float | None = None,
              category: Literal["any", "knife", "glove", "rifle", "sniper", "pistol", "smg", "heavy",
                                "sticker", "case", "charm", "other"] = "any",
              buy_market: Market | None = None, exit_market: Market | None = None,
              funding: Funding | None = None, include_avoid: bool = False, limit: int = 15) -> str:
    """Varre o mercado inteiro (cache) atrás de skins cujo ask no Buff caiu abaixo da própria mediana
    da janela, descarta armadilhas (pouca oferta, preço velho, manipulação) e ranqueia por score com
    veredito rápido. Responde "o que caiu de preço?". 0 chamadas de API."""
    cfg = config.load()
    with closing(connect()) as conn:
        if msg := no_data(conn):
            return msg
        rate, _ = fx.usd_brl(conn)
        rows, skipped, n = analysis.scan(
            conn, cfg, rate, window=window, min_drop_pct=min_drop_pct,
            price_min_usd=price_min_brl / rate if price_min_brl else None,
            price_max_usd=price_max_brl / rate if price_max_brl else None,
            category=category, buy_market=buy_market, exit_market=exit_market, funding=funding,
            include_avoid=include_avoid, limit=max(1, min(limit, 30)))
        if not rows:
            body = f"Nenhuma oportunidade entre {n} itens com queda ≥ {min_drop_pct:.0f}% ({window})."
        else:
            hdr = "| Item | Ask Buff | Queda " + window + " | vs 90d | Liq (anúncios) | Faca/Barg | Edge aj. | Score | Veredito |\n|---|---|---|---|---|---|---|---|---|"
            body = hdr + "\n" + "\n".join(
                f"| {cell(r['name'])}{' ⚠️padrão' if r['q']['pattern'] else ''} | {brl(r['q']['A'] * rate)} | {pct(r['drop_window'])} | {pct((r['q']['A'] / r['q']['M90'] - 1) * 100)} "
                f"| {r['signals']['grade']} ({r['q']['N']}) | {len(r['knife'])}/{len(r['bargain'])} | {pct(r['edge']['edge_adj'] * 100)} "
                f"| {r['score']} | {r['verdict']} |" for r in rows)
            body += f"\n\n{n} itens caíram ≥ {min_drop_pct:.0f}%; mostrando {len(rows)}."
        if skipped:
            body += "\nDescartados: " + "; ".join(f"{k} ({v})" for k, v in skipped.most_common(6)) + "."
        body += ("\n⚠️padrão = preço depende de fase/padrão/float; o ask é o exemplar mais barato."
                 "\nUse assess_buy nos melhores para ver os números completos. "
                 "Heurística ainda não validada por backtest.\n"
                 "Preços fora do Buff são estimativas: preço real do item nos últimos 14 dias, senão média aprendida "
                 "do mercado, senão padrão do config. Informe o preço que você vê (assess_buy com observed_price_brl) "
                 "para ensinar a estimativa.")
        return wrap(conn, body)


@mcp.tool()
def assess_buy(query: str, market: Market | None = None, observed_price_brl: float | None = None,
               exit_market: Market | None = None, funding: Funding | None = None,
               my_buy_price_brl: float | None = None) -> str:
    """Veredito para UMA skin: COMPRA CANDIDATA / ESPERAR / EVITAR (faca caindo ou armadilha) /
    DADOS INSUFICIENTES, com todos os números (sinais, edge líquido após taxas e IOF, break-even,
    risco nos ~7 dias de trade protection). Passe observed_price_brl = preço que o usuário vê no
    mercado de compra (com permissão de escrita ele é guardado e ensina a estimativa). Sem ele, em
    market='csfloat' a CSFloat é consultada ao vivo (uma skin por vez); sem "CSFloat ao vivo" na resposta, peça o
    menor preço que o usuário vê. Com my_buy_price_brl avalia uma posição que ele já tem (segurar ou vender). 0 chamadas."""
    cfg = config.load()
    market = market or cfg["default_buy_market"]
    exit_market = exit_market or market
    funding = funding or cfg["default_funding"]
    with closing(connect()) as conn:
        if msg := no_data(conn) or bad_market(cfg, market, exit_market):
            return msg
        item, msg = pick(conn, query)
        if msg:
            return wrap(conn, msg)
        rate, _ = fx.usd_brl(conn)
        quotes = analysis.load_quotes(conn, [item["id"]])
        analysis.attach_history(conn, quotes)
        q = quotes.get(item["id"], {"name": item["name"]})
        ratios = analysis.market_ratios(conn)
        observed_usd = observed_price_brl / rate if observed_price_brl else None
        live = None
        if not observed_usd and market == "csfloat":  # live lookup stores itself and learns even when read-only
            live = csfloat.lowest(conn, q, predicted=analysis.ratio(cfg, ratios, q, market, "buy")) if q.get("id") else None
            observed_usd = live[0] if live else None
        r = analysis.evaluate(q, cfg, ratios, rate, buy_market=market, exit_market=exit_market,
                              funding=funding, observed_usd=observed_usd,
                              declining=analysis.declining_names(conn), backtest_ready=analysis.backtest_ready(conn))
        lines = [f"## {q['name']}", f"**{r['verdict']}** — {r['reason']} _(veredito de entrada)_"]
        if observed_usd and not live:  # after the model is built, so the typed price does not feed its own verdict
            if write_denied():
                lines.append("ℹ️ Preço informado não aprendido: conexão somente leitura.")
            elif analysis.observe(conn, q, market, observed_usd, "user",
                                  predicted=analysis.ratio(cfg, ratios, q, market, "buy")) is None:
                lines.append("ℹ️ Preço informado não aprendido: fora de 0,6–1,6× o Buff, Buff desatualizado ou mercado Buff.")
            else:
                conn.commit()
                lines.append(f"ℹ️ Preço guardado como referência de {market} por {analysis.ITEM_DAYS} dias "
                             "(redigite hoje para corrigir)"
                             + (" (uma consulta ao vivo mais tarde substitui)." if market == "csfloat" and csfloat.enabled() else "."))
        if my_buy_price_brl and q.get("A"):
            mk = cfg["markets"][exit_market]
            net_now = q["A"] * analysis.ratio(cfg, ratios, q, exit_market, "sell")[0] * (1 - mk["sell_fee"] / 100) * (1 - mk["withdraw"] / 100) * rate
            lines.append(f"**Sua posição**: pagou {brl(my_buy_price_brl)}, venda líquida hoje em {exit_market} ≈ {brl(net_now)} "
                         f"({pct((net_now / my_buy_price_brl - 1) * 100)}).")
        if "edge" in r:
            e, s = r["edge"], r["signals"]
            buy_tag = (f"({live[1]})" if live else "(preço informado)" if observed_usd else
                       "(ESTIMADO: padrão do config)" if e["buy_src"] == "padrão do config" else
                       f"(ESTIMADO: Buff × {ratio_fmt(e['p_buy'] / q['A'])}, {e['buy_src']})" if e["estimated"] else "")
            if q.get("A"):
                analysis.log_verdict(conn, item["id"], "assess_buy", r, q["A"])
            lines += [
                f"Confiança: {r['confidence']} ({q.get('hist_days', 0)} dias de histórico local) · score {r['score']}",
                f"\n**Preço** Buff ask {brl(q['A'] * rate)} · {q['N']} anúncios (liquidez {s['grade']})",
                f"Queda vs mediana 7d {pct(s['drop7'])} · 30d {pct(s['drop30'])} · tendência 7d/30d {pct(s['trend7v30'])} · 30d/90d {pct(s['trend30v90'])}",
                f"Skins.com vs mediana 30d: {pct(s['skins_drop30'])} · oferta vs 7d atrás: {s['supply_7d'] or 'n/a'}",
                f"Últimos fechamentos: {', '.join(brl(c * rate) for c in (q.get('closes') or [])[-7:]) or 'n/a'}",
                "\n**Sinais de faca caindo:** " + ("; ".join(r["knife"]) or "nenhum"),
                "**Sinais de barganha:** " + ("; ".join(r["bargain"]) or "nenhum"),
            ]
            if r["na"]:
                lines.append("Sem dados ainda: " + "; ".join(r["na"]))
            lines += [
                f"\n**Conta ({market} → {exit_market}, funding {funding})**",
                f"Compra: {brl(e['p_buy'] * rate)} {buy_tag} → custo total {brl(e['cost_in'] * rate)}",
                f"Saída alvo (mediana, líquida; razão: {e['exit_src']}): {brl(e['exit_target'] * rate)} → edge {pct(e['edge_target'] * 100)}; ajustado à tendência {pct(e['edge_adj'] * 100)}",
                f"Saída rápida (~8% abaixo do ask): {brl(e['exit_quick'] * rate)} → {pct(e['edge_quick'] * 100)}",
                f"Break-even de venda: {brl(e['break_even'] * rate)} · preço possível em 8 dias se a tendência seguir: {brl(e['downside_8d'] * rate)}",
            ]
            if q.get("pattern"):
                lines.append("⚠️ Item sensível a padrão/fase/float: o menor ask é o exemplar mais barato.")
            lines.append("_Heurística ainda não validada por backtest._")
        return wrap(conn, "\n".join(lines))


@mcp.tool()
def record_trade(side: Literal["buy", "sell"], query: str, unit_price: float, market: Market,
                 qty: int = 1, currency: Literal["BRL", "USD"] = "BRL", date: str | None = None,
                 fee_pct: float | None = None, funding_pct: float | None = None,
                 fixed_cost_brl: float = 0.0, note: str = "", float_value: float | None = None,
                 seed: int | None = None, phase: str | None = None) -> str:
    """Registra uma compra ou venda no portfólio local (FIFO). unit_price é o preço unitário pago/recebido
    (antes das taxas). date = AAAA-MM-DD (padrão hoje). fee_pct/funding_pct (IOF, spread) usam os padrões
    do config se omitidos. Só compras fora do Buff ensinam a estimativa de preço do mercado.
    float_value (0–1), seed (pattern) e phase (texto livre, ex.: "Fade 95%") identificam UM exemplar (qty=1): na
    compra ficam guardados; na venda, com float_value/seed, baixa exatamente aquele exemplar em vez do mais antigo.
    Digite o float inteiro como na compra. 0 chamadas."""
    if msg := write_denied():
        return msg
    cfg = config.load()
    with closing(connect()) as conn:
        if msg := no_data(conn) or bad_market(cfg, market):
            return msg
        item, msg = pick(conn, query)
        if msg:
            return wrap(conn, msg + "\n(O registro exige um item exato.)")
        when = None
        if date:
            try:
                d = datetime.fromisoformat(date).date()
            except ValueError:
                return wrap(conn, f"Data inválida “{date}”: use AAAA-MM-DD.")
            now = utcnow()
            if d > now.date():
                return wrap(conn, "Data no futuro.")
            # Today = now (keeps order vs. undated trades); past days = end of that day.
            when = now if d == now.date() else datetime(d.year, d.month, d.day, 23, 59, 59, tzinfo=timezone.utc)
        try:
            t = pf.record_trade(conn, cfg, side=side, item_id=item["id"], qty=qty, unit_price=unit_price,
                                currency=currency, market=market, when=when, fee_pct=fee_pct,
                                funding_pct=funding_pct, fixed_brl=fixed_cost_brl, note=note,
                                float_val=float_value, seed=seed, phase=phase)
        except ValueError as e:
            return wrap(conn, f"Não registrado: {e}")
        ex = ", ".join(s for s in (f"float {float_value}" if float_value is not None else "",
                                   f"seed {seed}" if seed is not None else "", phase or "") if s)
        lines = [f"Registrado #{t['id']}: {side} {qty}× **{item['name']}**{f' ({ex})' if ex else ''} a {unit_price:.2f} "
                 f"{currency} em {market} (câmbio {t['fx']:.4f}).", f"Posição aberta agora: {pf.open_qty(conn, item['id'])}."]
        if rs := t["ratio_sample"]:
            head = f"Preço vs Buff ask: {ratio_fmt(rs, 3)}"
            if side == "sell" or market == "buff":
                lines.append(head + ".")
            elif not analysis.BAND[0] <= rs <= analysis.BAND[1]:
                lines.append(head + " — fora de 0,6–1,6× o Buff, não usado.")
            else:
                days = f"por até {analysis.ITEM_DAYS} dias a partir da data da compra" if date else f"por {analysis.ITEM_DAYS} dias"
                lines.append(head + f" — vira a referência do item em {market} {days} e entra na média do mercado.")
        return wrap(conn, "\n".join(lines))


@mcp.tool()
def portfolio(mark: Literal["best_net_exit", "quick", "ask"] = "best_net_exit") -> str:
    """Portfólio local: posições, custo médio, valor atual (padrão: melhor venda líquida nos seus
    mercados), P&L em BRL separado em variação do item e do câmbio, concentração, itens em trade
    protection, itens importados da Steam sem custo e total vendido no mês. 0 chamadas."""
    cfg = config.load()
    with closing(connect()) as conn:
        p = pf.positions(conn, cfg, mark=mark)
        if not p["positions"] and not p["no_cost"] and not p["errors"]:
            return wrap(conn, "Portfólio vazio. Use record_trade ou import_steam_inventory.")
        rows = sorted(p["positions"], key=lambda x: -(x.get("value_brl") or 0))
        priced = [x for x in rows if x.get("value_brl") is not None]
        unpriced = [x for x in rows if x.get("value_brl") is None]
        total_v = sum(x["value_brl"] for x in priced)
        total_c = sum(x["cost_brl"] for x in priced)  # unpriced positions would show up as a fake 100% loss
        lines = ["| Item | Qtd | Custo médio | Valor | P&L | item / câmbio | Marcado em |", "|---|---|---|---|---|---|---|"]
        for x in rows:
            prot = f" 🔒 até {x['protected_until'][:10]}" if x.get("protected_until") else ""
            lines.append(f"| {cell(x['name'])}{prot} | {x['qty']} | {brl(x['avg_cost_brl'])} | {brl(x.get('value_brl'))} | "
                         f"{brl(x.get('pnl_brl'))} ({pct(x.get('pnl_pct'))}) | {brl(x.get('pnl_item_brl'))} / {brl(x.get('pnl_fx_brl'))} | {x.get('mark_market') or '—'} |")
        lines.append(f"\n**Total (itens com preço)**: investido {brl(total_c)} · valor {brl(total_v)} · não realizado {brl(total_v - total_c)} "
                     f"· realizado {brl(p['realized_brl'])} · vendido no mês {brl(p['sold_month_brl'])}")
        if unpriced:
            lines.append("Sem preço no snapshot (fora do total): " + ", ".join(
                f"{x['name']} ×{x['qty']} (custo {brl(x['cost_brl'])})" for x in unpriced))
        if p["errors"]:
            lines.append("⚠️ Histórico inconsistente: " + "; ".join(p["errors"]))
        if total_v and rows:
            top = rows[0]
            share = (top.get("value_brl") or 0) / total_v * 100
            if share > 25:
                lines.append(f"⚠️ Concentração: {top['name']} é {pct(share, False)} do portfólio.")
        ex = [(x["name"], e) for x in rows for e in x["exemplars"]]
        if ex:
            lines.append("\n**Exemplares registrados** (custo real de cada um):\n" + "\n".join(
                f"- {x}: " + ", ".join(s for s in (f"float {e['float_val']}" if e["float_val"] is not None else "",
                                                   f"seed {e['seed']}" if e["seed"] is not None else "", e["phase"] or "") if s)
                + f" · custo {brl(e['cost_brl'])}" for x, e in ex))
        if any(x.get("pattern") for x in rows):
            lines.append("⚠️ Itens sensíveis a padrão/fase estão marcados pelo exemplar mais barato; "
                         "um exemplar com float/seed bom pode valer mais que o valor mostrado.")
        if p["no_cost"]:
            lines.append("\n**Na Steam sem custo registrado** (fora do P&L): " + ", ".join(
                f"{x['name']} ×{x['qty']} ({brl(x['value_brl'])} no ask Buff)" for x in p["no_cost"][:15]))
        return wrap(conn, "\n".join(lines))


@mcp.tool()
def category_index(category: Literal["knife", "glove"] = "knife", name_contains: str | None = None) -> str:
    """Tendência do mercado de facas ou luvas inteiro (ou de um recorte: name_contains="scarlet shamagh",
    "karambit", "doppler"). Mediana, entre os itens, de ask vs mediana 30d e das tendências 7d→30d e 30d→90d, com
    % de itens subindo/caindo e os que mais subiram/caíram. Ignora itens baratos ou com poucos anúncios. Mostra
    se a categoria está esquentando ou esfriando, não o preço de um exemplar. 0 chamadas."""
    cfg = config.load()
    with closing(connect()) as conn:
        if msg := no_data(conn):
            return msg
        r = analysis.category_trend(conn, cfg, category, name_contains)
        label = ("facas" if category == "knife" else "luvas") + (f" “{name_contains}”" if name_contains else "")
        if not r:
            return wrap(conn, f"Nenhum item de {label} com preço recente, ≥ 5 anúncios e ≥ US${cfg['min_price_usd']:.0f}.")

        def line(name, a):
            return (f"- {name}: mediana **{pct(a['median'] * 100)}** · {a['up'] * 100:.0f}% dos itens subindo, "
                    f"{a['down'] * 100:.0f}% caindo")

        def movers(rows):
            return "; ".join(f"{cell(m['name'])} ({pct(m['t30v90'] * 100)}, {m['N']} anúncios)" for m in rows)
        lines = [f"**{label}**: {r['n']} itens analisados (Buff163)",
                 line("Ask de hoje vs mediana 30d", r["ask_vs_30d"]),
                 line("Mediana 7d vs 30d (tendência curta)", r["t7v30"]),
                 line("Mediana 30d vs 90d (tendência longa)", r["t30v90"])]
        if r["risers"]:
            lines.append("\nMais subiram (30d vs 90d, ≥ 10 anúncios): " + movers(r["risers"]))
        if r["fallers"]:
            lines.append("Mais caíram: " + movers(r["fallers"]))
        lines.append("\n_Mediana entre itens: não pondera por valor. Item raro pode andar diferente da categoria._")
        return wrap(conn, "\n".join(lines))


@mcp.tool()
def sell_plan() -> str:
    """Plano de venda do que você guarda: para cada posição, líquido por unidade após taxas em três cenários
    (venda rápida ~8% abaixo do ask; melhor saída hoje; alvo conservador na mediana 30/90d) contra o seu custo,
    com dias de posse, tendência 7d→30d e 30d→90d e trade protection. Não diz "venda": mostra os números para
    você decidir. O preço é o do menor ask do nome; exemplar com float/seed bom pode valer mais. 0 chamadas."""
    cfg = config.load()
    with closing(connect()) as conn:
        rows, errors = pf.sell_plan(conn, cfg)
        if not rows and not errors:
            return wrap(conn, "Nenhuma posição aberta. Use record_trade.")
        lines = ["| Item | Qtd | Custo médio | Venda rápida | Hoje (melhor saída) | Alvo conservador | Posse | 7d→30d / 30d→90d |",
                 "|---|---|---|---|---|---|---|---|"]

        def sc(r, k):
            s = (r["scen"] or {}).get(k)
            return f"{brl(s[0])} ({pct((s[0] / r['avg_cost_brl'] - 1) * 100)})" + (f" {s[1]}" if k != "quick" else "") if s else "—"
        for r in sorted(rows, key=lambda r: -r["cost_brl"]):
            prot = f" 🔒 até {r['protected_until'][:10]}" if r.get("protected_until") else ""
            tr = f"{pct(r['trend7v30'] * 100) if r.get('trend7v30') is not None else 'n/a'} / {pct(r['trend30v90'] * 100)}" if r["scen"] else "—"
            lines.append(f"| {cell(r['name'])}{prot} | {r['qty']} | {brl(r['avg_cost_brl'])} | {sc(r, 'quick')} | "
                         f"{sc(r, 'now')} | {sc(r, 'target')} | {r['days']} d | {tr} |")
        if any(not r["scen"] for r in rows):
            lines.append("Sem preço/medianas recentes (—): " + ", ".join(r["name"] for r in rows if not r["scen"]))
        if errors:
            lines.append("⚠️ Histórico inconsistente: " + "; ".join(errors))
        if any(r["exemplars"] for r in rows):
            lines.append("⚠️ Há exemplares com float/seed: o preço é do exemplar mais barato do nome; confira o seu "
                         "no mercado (assess_buy com observed_price_brl, ou o menor anúncio parecido).")
        lines.append("Fora do Buff o preço é estimado (razão do config ou aprendida). "
                     "Percentuais: líquido após taxas vs custo médio (com taxas e IOF da compra). "
                     "Alvo = menor mediana 30/90d com desconto de liquidez; é uma conta, não uma previsão.")
        return wrap(conn, "\n".join(lines))


@mcp.tool()
def import_steam_inventory(steam_id: str | None = None, apply: bool = False) -> str:
    """Lê o inventário CS2 PÚBLICO da Steam (SteamID64, nome do perfil ou URL) com datas de trade
    protection. apply=false mostra uma prévia; apply=true grava. Não gasta cota da Pricempire.
    Itens importados ficam sem custo até você registrar a compra com record_trade."""
    if apply and (msg := write_denied()):
        return msg
    with closing(connect()) as conn:
        steam_id = steam_id or kv_get(conn, "steam_id")
        if not steam_id:
            return "Informe steam_id (SteamID64, nome do perfil ou URL)."
        if msg := no_data(conn):
            return msg
        try:
            sid, assets, complete = steam.fetch(steam_id)
        except Exception as e:  # untrusted remote: any parse/network error is reported, never crashes the server
            return wrap(conn, f"Falha ao ler inventário: {e}")
        rate, _ = fx.usd_brl(conn)
        names = {}
        for a in assets:
            names[a["name"]] = names.get(a["name"], 0) + 1
        prot = [a for a in assets if a["protected_until"]]
        lines = [f"Inventário {sid}: {len(assets)} itens ({len(names)} distintos), {len(prot)} em trade protection."]
        if apply:  # only a write call may change which inventory later imports use
            kv_set(conn, "steam_id", sid)
            r = steam.apply(conn, assets, complete)
            lines.append(f"Gravado: {r['matched']} itens · removidos (não estão mais no inventário): {r['removed']} · "
                         f"sem preço no cache: {len(r['unmatched'])}.")
            if not complete:
                lines.append("Inventário veio parcial (muito grande); nada foi removido.")
        else:
            quotes = analysis.load_quotes(conn)
            by_name = {q["name"]: q for q in quotes.values()}
            total = sum((by_name.get(n, {}).get("A") or 0) * c for n, c in names.items())
            lines.append(f"Valor no ask do Buff: {brl(total * rate)}. Rode com apply=true para gravar.")
            lines += [f"- {n} ×{c}" for n, c in sorted(names.items(), key=lambda kv: -((by_name.get(kv[0], {}).get('A') or 0) * kv[1]))[:20]]
        lines.append("_Float, pattern e stickers não vêm desse endpoint._")
        return wrap(conn, "\n".join(lines))


@mcp.tool()
def alerts(action: Literal["list", "add", "remove"] = "list", query: str | None = None,
           op: Literal["below", "above"] = "below", price_brl: float | None = None,
           alert_id: int | None = None) -> str:
    """Alertas de preço locais (checados a cada snapshot e mostrados na próxima resposta).
    add: query + op (below/above) + price_brl. remove: alert_id. 0 chamadas."""
    if action != "list" and (msg := write_denied()):
        return msg
    with closing(connect()) as conn:
        rate, _ = fx.usd_brl(conn)
        if action == "add":
            if not query or not price_brl or price_brl <= 0:
                return "add precisa de query e price_brl positivo."
            if msg := no_data(conn):
                return msg
            item, msg = pick(conn, query)
            if msg:
                return wrap(conn, msg)
            aid = alerts_mod.add(conn, item["id"], op, price_brl / rate)
            return wrap(conn, f"Alerta #{aid}: {item['name']} {'≤' if op == 'below' else '≥'} {brl(price_brl)} "
                              "(guardado em USD; o nível em BRL varia com o câmbio).")
        if action == "remove":
            ok = alert_id is not None and alerts_mod.remove(conn, alert_id)
            return wrap(conn, "Removido." if ok else "Alerta não encontrado.")
        rows = alerts_mod.listing(conn)
        if not rows:
            return wrap(conn, "Nenhum alerta.")
        lines = []
        for a in rows:
            cur = a["price_c"] / 100 if a["price_c"] else None
            dist = f" ({pct((a['price_usd'] / cur - 1) * 100)} do atual)" if cur else ""
            state = f" — disparou em {a['fired_at'][:16]}" if a["fired_at"] else ""
            lines.append(f"#{a['id']} {a['name']} {'≤' if a['op'] == 'below' else '≥'} {brl(a['price_usd'] * rate)}; "
                         f"atual {brl(cur * rate if cur else None)}{dist}{state}")
        return wrap(conn, "\n".join(lines))


def _background_snapshot(force):
    with closing(connect()) as conn:
        try:
            log.info("snapshot: %s", snapshot.run_snapshot(conn, reason="manual", force=force))
        except Exception as e:  # thread must never die silently
            log.warning("snapshot failed: %s", e)
            kv_set(conn, "last_error", f"{utcnow().isoformat(timespec='seconds')} {e}")


@mcp.tool()
def data_status(action: Literal["status", "refresh", "backtest"] = "status",
                target: Literal["prices", "declining"] = "prices",
                period: Literal["1d", "7d", "30d", "90d"] = "7d", force: bool = False) -> str:
    """Saúde do cache e da cota da API. status: chamadas usadas no mês, idade dos dados, bloqueios.
    refresh: ÚNICA forma manual de gastar cota (prices = snapshot do mercado inteiro, roda em segundo
    plano, pode ser pedido 30 min depois do último, até 10 por dia; declining = top 100 em queda da Pricempire). backtest: retorno real 7/14 dias por veredito."""
    if action == "refresh" and (msg := write_denied()):
        return msg
    with closing(connect()) as conn:
        if action == "backtest":
            bt = analysis.backtest(conn)
            if not bt:
                return wrap(conn, "Ainda sem dados: o backtest precisa de vereditos com ≥7 dias.")
            return wrap(conn, "\n".join(f"- {k}: n={v['n']}, retorno médio {pct(v['retorno_medio_%'])}, "
                                         f"subiu em {v['subiu_%']}%" for k, v in bt.items()))
        if action == "refresh":
            if target == "prices":
                if snapshot.lease_active(conn):
                    return wrap(conn, "Já tem um snapshot sendo baixado.")
                try:  # same gate the download will hit, run now so the user gets the real reason
                    api.check(conn, api.PRICES, snapshot.PRICE_PARAMS, force=force)
                except api.QuotaError as e:
                    return wrap(conn, f"Não iniciado: {e}")
                threading.Thread(target=_background_snapshot, args=(force,), daemon=True).start()
                return wrap(conn, "Snapshot iniciado em segundo plano (~10–30 s). Consulte de novo em instantes.")
            try:
                n = snapshot.refresh_list(conn, "declining", period, force=force)
                return wrap(conn, f"declining {period}: {n} itens atualizados.")
            except (api.QuotaError, api.ApiError) as e:
                return wrap(conn, f"Não atualizado: {e}")
        u = api.usage(conn)
        snaps = conn.execute("SELECT COUNT(*), MAX(ts_utc), MAX(item_count) FROM snapshots").fetchone()
        lists = conn.execute("SELECT kind, period, MAX(fetched_at) FROM server_lists GROUP BY kind, period").fetchall()
        by_ep = conn.execute("SELECT endpoint, reason, COUNT(*) FROM call_ledger WHERE ts_utc >= ? GROUP BY 1,2",
                             (utcnow().replace(day=1, hour=0, minute=0, second=0).isoformat(timespec="seconds"),)).fetchall()
        days = conn.execute("SELECT COUNT(DISTINCT day) FROM daily").fetchone()[0]
        blocked = kv_get(conn, "blocked_until")
        cfg = config.load()
        ratios = analysis.market_ratios(conn)
        est = []
        for m in cfg["user_markets"]:
            if m in cfg["markets"]:
                rb, cb = analysis.ratio(cfg, ratios, {}, m, "buy")
                n = sum(1 for k in ratios if k[0] == "item" and k[1] == m)
                txt = f"{m} {ratio_fmt(rb)}× ({cb}; {n} item(ns) com preço próprio)"
                if ("pool", m, True) in ratios:
                    rp, cp = analysis.ratio(cfg, ratios, {"pattern": True}, m, "buy")
                    txt += f" · ★ {ratio_fmt(rp)}× ({cp})"
                est.append(txt)
        acc = []
        for m, d in analysis.estimate_errors(conn).items():
            parts = [f"{name} {ratio_fmt(d[k][0] * 100, 1)}%" for k, name in
                     (("config", "padrão do config"), ("aprendida", "aprendida"), ("item", "preço do item")) if d[k]]
            acc.append(f"{m} erro médio {ratio_fmt(d['mae'] * 100, 1)}% em {d['n']} checagens ({' · '.join(parts)})")
        lines = [f"**Cota**: {u['month']} no mês (UTC) · {u['rolling30']} em 30 dias · limite 1000 "
                 f"(aviso {api.WARN_AT}, automáticas param em {api.AUTO_STOP_AT}, recusa total em {api.HARD_STOP_AT}).",
                 "Por endpoint: " + (", ".join(f"{e} [{r}] {n}" for e, r, n in by_ep) or "nenhuma"),
                 f"**Snapshots**: {snaps[0]} · último há {_age(snaps[1])} · {snaps[2] or 0} itens · {days} dias de histórico local.",
                 "**Estimativa (× ask Buff)**: " + "; ".join(est),
                 f"**CSFloat ao vivo**: {csfloat.status(conn)}",
                 "**Acerto das estimativas (30 d)**: " + ("; ".join(acc) or "ainda sem checagens"),
                 "Listas: " + (", ".join(f"{k} {p} há {_age(t)}" for k, p, t in lists) or "nenhuma")]
        if blocked and utcnow() < parse_ts(blocked):
            lines.append(f"⛔ API bloqueada até {blocked} ({kv_get(conn, 'lock_kind')}).")
        if err := kv_get(conn, "last_error"):
            lines.append(f"Último erro: {err}")
        if backoff := kv_get(conn, "auto_backoff_until"):
            if utcnow() < parse_ts(backoff):
                lines.append(f"Atualização automática em pausa até {backoff} após falhas.")
        if cfg_err := config.load().get("_config_error"):
            lines.append(f"⚠️ config.toml inválido (usando padrões): {cfg_err}")
        return wrap(conn, "\n".join(lines))


def _auto_loop():
    # Short sessions (e.g. one Claude Code command) should not start a 30 MB download that gets killed on exit.
    time.sleep(60)
    while True:
        try:
            with closing(connect()) as conn:
                for line in snapshot.auto_refresh(conn):
                    log.info("auto: %s", line)
        except Exception as e:
            log.warning("auto loop error: %s", e)
        time.sleep(30 * 60)


def main():
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(asctime)s %(name)s %(message)s")
    threading.Thread(target=_auto_loop, daemon=True).start()
    if HTTP:
        mcp.run("streamable-http", host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
    else:
        mcp.run("stdio")


if __name__ == "__main__":
    main()
