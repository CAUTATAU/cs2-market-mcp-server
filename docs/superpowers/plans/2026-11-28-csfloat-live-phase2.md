# Estimativas fora do Buff — Fase 2: CSFloat ao vivo + medição do erro

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** quando o usuário pergunta sobre uma skin, buscar o **menor anúncio real da CSFloat** (com a chave
dele) e usar esse preço na conta; cada preço real (CSFloat ao vivo ou informado) também **mede o erro** do que
o modelo estimava, e o `data_status` mostra esse acerto por mercado.

**Architecture:** novo `pricempire_mcp/csfloat.py` (um GET por skin, só em `price` e `assess_buy`, cache de
15 min, máx. 60/dia, pausas em erro, nunca levanta exceção). O preço ao vivo entra pela mesma porta da Fase 1
(`analysis.observe`, fonte `"live"`), então já ensina o modelo. Antes de gravar qualquer preço real, a
previsão do modelo para aquele item é guardada numa tabela nova `est_check`; o `data_status` resume o erro.

**Tech Stack:** Python ≥3.11, SQLite, httpx (já instalado), pytest + `httpx.MockTransport`. Nenhuma
dependência nova; nenhuma chamada à Pricempire nova.

**Execução:** subagentes com revisão (`superpowers:subagent-driven-development`), branch
`feat/csfloat-live`, revisão final do conjunto, merge e **push na main** (deploy automático no Railway). No
início, copiar este arquivo para `docs/superpowers/plans/2026-11-28-csfloat-live-phase2.md` e commitar.

**Spec:** este arquivo (Contexto + Desenho) + escolha do usuário em 28/11: "CSFloat ao vivo + medir o erro".

## Contexto
A Fase 1 (já no ar, commit cd24e02) trocou a margem fixa por margens aprendidas com preços reais
(`market_obs` + `analysis.observe/market_ratios/ratio`), mas só aprende quando o usuário informa preços. A
CSFloat é o mercado de compra padrão e tem API: com ela o preço vira real na hora da consulta, e cada
consulta ensina o modelo sem esforço do usuário. A documentação oficial da CSFloat saiu do ar (o usuário
confirmou; em 27/11 `docs.csfloat.com` não resolvia mais) — o desenho usa o que a versão antiga e fontes
não oficiais descreviam e se protege contra formato diferente.

Fatos da API: `GET https://csfloat.com/api/v1/listings` com `market_hash_name`, `sort_by=lowest_price`,
`limit=1`, `type=buy_now`; header `Authorization: <chave>` (sem "Bearer", pesquisa de 27/11). Sem login
responde `403 {"code":1,"message":"You need to be logged in to search listings"}` (verificado de novo em
28/11 — o endpoint segue vivo; só a documentação saiu). **Formato com login verificado em 28/11** (usuário
abriu a URL logado): `{"data": [ {"id", "price": 11413, "type": "buy_now", "item": {"market_hash_name":
"★ Sport Gloves | Scarlet Shamagh (Field-Tested)", "float_value", "is_stattrak", "is_souvenir", …},
"reference": {"base_price", "predicted_price", "quantity", …}, "seller": {…}} ], "cursor": "…"}` — preço
inteiro em centavos de USD. A chave dá acesso à conta inteira (comprar com saldo, listar). Termos: uso
pessoal, proíbem coleta automática → só uma skin por vez, quando o usuário pergunta.

## Desenho

**Código atual que será reaproveitado** (`pricempire_mcp/analysis.py`): `fresh_ask(q)`, `observe(conn, q,
market, usd, source)` (faixa `BAND=(0.6,1.6)`, ask ≤12 h, `INSERT OR REPLACE` em `market_obs` com PK
`(market, item_id, day)`, coluna `src`), `market_ratios(conn)`, `ratio(cfg, ratios, q, market, side)`,
`SRC`; `snapshot._c` (centavos); `db.kv_get/kv_set`; em `server.py`: `ratio_fmt`, `write_denied`, o fluxo do
`assess_buy` que monta `ratios` antes de gravar o preço informado.

**1. Medição do erro** — tabela nova (sem migração; `CREATE TABLE IF NOT EXISTS`):
```sql
CREATE TABLE IF NOT EXISTS est_check(  -- what the model predicted just before a real price arrived
  ts TEXT, market TEXT, item_id INTEGER, real_usd REAL, pred_usd REAL, pred_src TEXT);
```
- `observe(conn, q, market, usd, source, predicted=None)`: novo argumento opcional `predicted =
  (ratio, rótulo)` vindo de `ratio(cfg, ratios_antes, q, market, "buy")`. Se o preço foi aceito e
  `predicted` veio, grava `pred_usd = q["A"] × ratio` e `pred_src` = `"config"` se o rótulo é "padrão do
  config", `"aprendida"` se começa com "aprendido de", senão `"item"` (previsão veio do preço recente do
  próprio item — grupo separado para não inflar o acerto da média aprendida). Sem `predicted`, nada muda.
- `analysis.estimate_errors(conn, days=30) -> {market: {"n": int, "mae": float, "config": (mae, n) | None,
  "aprendida": (mae, n) | None, "item": (mae, n) | None}}` com erro = `|pred_usd/real_usd − 1|` (média).
- `data_status` ganha a linha **"Acerto das estimativas (30 d)"**: `csfloat erro médio 3,1% em 24 checagens
  (padrão do config 6,0% · aprendida 2,8% · preço do item 1,2%)` (só os grupos com dados); sem dados:
  "ainda sem checagens".
- Quem passa `predicted`: o `assess_buy` com preço informado e a consulta ao vivo da CSFloat. Compras
  registradas não (fora do escopo).

**2. Cliente CSFloat** — `pricempire_mcp/csfloat.py`:
- `lowest(conn, q, predicted=None) -> tuple[float, str] | None` → `(usd, rótulo)`, rótulo "CSFloat ao vivo"
  (consulta agora ou cache `live`) ou "preço informado" (cache de linha `user`); **nunca levanta exceção**.
  As ferramentas mostram esse rótulo.
- Chave: `os.environ.get("CSFLOAT_API_KEY", "").strip()` lida a cada chamada; só vai no header; nunca em
  log, kv, banco ou texto de ferramenta. Fora do `call_ledger` (não conta como cota da Pricempire).
- Não envia nada se: sem chave; nome com fase (`") - "`, ex.: Doppler Ruby); `fresh_ask(q)` é None.
- Cache: linha de `market_obs` com `market='csfloat'` do mesmo item com ts ≤15 min, **de qualquer fonte**
  (`live` ou `user`) → devolve o `usd` dela sem chamar a API (e sem nova checagem de erro). Assim um preço
  informado agora não dispara consulta, e não há vaivém gastando o limite.
- Mesmo dia, mesmo item: vale o preço mais recente (a PK `(market, item_id, day)` da Fase 1 continua; sem
  migração). Uma consulta ao vivo pode substituir um preço informado mais cedo no mesmo dia, e vice-versa —
  os dois são preços reais. A mensagem da Fase 1 "Preço guardado como referência de csfloat…" ganha, só para
  csfloat, o complemento "(uma consulta ao vivo mais tarde substitui)".
- Limite: 60 tentativas por dia UTC em kv `csfloat_day` `{day, n}`, incrementado antes do envio dentro de
  `BEGIN IMMEDIATE … COMMIT` (as ferramentas rodam em threads); `COMMIT` antes da requisição HTTP.
- Requisição: `httpx.Client(transport=_transport, timeout=httpx.Timeout(5, connect=3))`, `GET URL` com
  params `market_hash_name=q["name"]`, `sort_by=lowest_price`, `limit=1`, `type=buy_now`; headers
  `Authorization: <chave>`, `User-Agent: pricempire-mcp/0.1`; sem retry; sem seguir redirect.
- Resposta (formato verificado): `rows = body["data"]`; `rows[0]["item"]["market_hash_name"] == q["name"]`;
  `usd = snapshot._c(rows[0]["price"]) / 100`; aceito só se `analysis.observe(conn, q, "csfloat", usd,
  "live", predicted)` aceitar; devolve `usd`.
- Pausas em kv `csfloat_blocked_until`: 401/403 → 24 h; 429 → 1 h; outro status, timeout, JSON inválido ou
  formato inesperado → 10 min. Lista vazia, outro item ou fora da faixa → sem pausa.
- `csfloat_last` = `"<ts> <resultado>"` (ok, HTTP 429, sem anúncio, outro item: <nome recebido>, fora de
  0,6–1,6× o Buff, resposta inesperada: <nomes das chaves, nunca valores>, <NomeDaExceção>).
- `status(conn) -> str`: "desligado (sem CSFLOAT_API_KEY)" | "ligado · n/60 hoje (UTC) · última <…>"
  [+ " · pausado até <ts>"].
- Docstring: só uma skin por chamada, iniciada pelo usuário (termos); a chave controla a conta inteira.

**3. Nas ferramentas** (`server.py`):
- `analysis.SRC` ganha `"live": "CSFloat ao vivo"` (rótulo de item: "CSFloat ao vivo há 2 h").
- `price`: `ratios = market_ratios(conn)` primeiro; se `"csfloat"` está em `user_markets`, `live =
  csfloat.lowest(conn, q, predicted=ratio(cfg, ratios, q, "csfloat", "buy"))`; com `live = (usd, rótulo)`,
  a linha csfloat mostra compra = `usd` e o rótulo devolvido; a venda continua da média (pool) de `ratios`. Sem
  `live`, a linha fica como na Fase 1 (fallback silencioso).
- `assess_buy`: `ratios` primeiro; se há `observed_price_brl` → fluxo da Fase 1, agora passando
  `predicted`; senão, se `market == "csfloat"` e `lowest(...)` devolve `(usd, rótulo)` → `observed_usd = usd`
  e a linha Compra mostra `(<rótulo>)` (sem regravar como "user"); a consulta ao vivo ensina mesmo em conexão só-leitura (o preço
  vem da CSFloat, não do cliente).
- `data_status`: linhas "CSFloat ao vivo: <status>" e "Acerto das estimativas (30 d): …".
- `INSTRUCTIONS` e docstrings de `price`/`assess_buy`: a CSFloat é consultada ao vivo uma skin por vez; sem
  "CSFloat ao vivo" na resposta, pedir ao usuário o menor preço que ele vê.
- **CS.Money e Youpin (sem API oficial — escolha do usuário em 28/11: "prints no chat ensinam")**: o
  `INSTRUCTIONS` ganha a regra: quando o usuário mandar um print/screenshot de anúncios de qualquer mercado,
  ler o **menor preço do item exato** (mesmo nome, desgaste, StatTrak/Souvenir) e chamar
  `assess_buy(query=<nome exato>, market=<mercado do print>, observed_price_brl=<preço em R$>)` uma vez por
  mercado; se o item, o desgaste ou o mercado não estiverem claros no print, perguntar antes; se o preço
  estiver em ¥ (Youpin), pedir o valor em R$ ao usuário (não há conversão de CNY no MCP). Sem código novo além
  do texto.
- README: variável opcional `CSFLOAT_API_KEY` no Railway (criar em csfloat.com/profile → aba developer;
  variável "sealed"; manter saldo baixo; apagar a variável desliga), o limite de 60/dia e a linha de acerto.
- `tests/conftest.py`: `os.environ["CSFLOAT_API_KEY"] = ""` antes dos imports.

## Global Constraints
- Nenhuma dependência nova; nenhuma chamada à Pricempire nova.
- CSFloat só em `price` e `assess_buy`; uma skin por chamada; máx. 60 tentativas/dia; nunca em lote, em
  `scan`/`find_dips`/`notify`/portfólio ou no loop automático.
- A chave nunca aparece em log, kv, banco, mensagem de erro ou saída de ferramenta.
- Sem chave (ou com a CSFloat fora do ar), todas as ferramentas funcionam como na Fase 1, sem erro na tela;
  só o `data_status` mostra o estado.
- Textos em pt-BR; preços em USD (BRL só na exibição); testes offline; os 72 testes atuais continuam passando.

## Review Focus
1. Anúncio de outro item (nome parecido, fase de Doppler) → nunca vira preço. Testes na Task 2.
2. CSFloat fora do ar, chave errada, limite estourado → ferramentas seguem com a estimativa; `data_status`
   mostra a pausa. Testes nas Tasks 2 e 3.
3. Duas consultas seguidas da mesma skin (`price` e depois `assess_buy`) → 1 chamada só (cache). Teste na Task 2.
4. A chave vazando em log, kv, banco ou saída. Teste na Task 2 (caplog + kv + banco) e Task 3 (saídas).
5. A checagem de erro contando a mesma consulta duas vezes (cache) ou medindo contra o próprio preço já
   gravado. Testes nas Tasks 1 e 2.

---

### Task 1: Medição do erro das estimativas

**Files:**
- Modify: `pricempire_mcp/db.py` (SCHEMA: `est_check`)
- Modify: `pricempire_mcp/analysis.py` (`observe(..., predicted=None)`, `estimate_errors`, `SRC["live"]`)
- Modify: `pricempire_mcp/server.py` (`assess_buy` passa `predicted` no preço informado; `data_status` linha "Acerto das estimativas (30 d)")
- Test: `tests/test_analysis.py`, `tests/test_tools_estimates.py`

**Interfaces — Produces:**
- `analysis.observe(conn, q, market, usd, source, predicted: tuple[float, str] | None = None) -> float | None`
- `analysis.estimate_errors(conn, days: int = 30) -> dict[str, dict]` (formato do Desenho §1)
- `analysis.SRC["live"] == "CSFloat ao vivo"`

- [ ] **Step 1: Testes que falham:**
  - `test_observe_records_prediction_check`: `observe(..., 0.9*A, "user", predicted=(0.97, "padrão do config"))` →
    1 linha em `est_check` com `pred_usd == 0.97*A`, `real_usd == 0.9*A`, `pred_src == "config"`.
  - `test_observe_without_prediction_or_rejected_writes_no_check`: sem `predicted` → 0 linhas; preço fora da
    faixa com `predicted` → 0 linhas.
  - `test_estimate_errors_by_source`: 2 checagens config (erros 10% e 6%), 1 aprendida (2%) e 1 de item (0%)
    em csfloat → `n == 4`, `mae == pytest.approx(0.045)`, `config == (pytest.approx(0.08), 2)`,
    `aprendida == (pytest.approx(0.02), 1)`, `item == (pytest.approx(0.0), 1)`; checagem com 31 d fica de fora.
  - `test_prediction_source_from_label`: rótulos "padrão do config" → "config", "aprendido de 3 item(ns)" →
    "aprendida", "CSFloat ao vivo há 2 h" / "preço informado há 1 d" → "item".
  - `test_data_status_shows_accuracy_line` (em `test_tools_estimates.py`): sem dados → "ainda sem
    checagens"; após um `assess_buy(..., market="csfloat", observed_price_brl=…)` → linha com "csfloat erro médio".
- [ ] **Step 2:** `.venv\Scripts\python -m pytest tests/test_analysis.py tests/test_tools_estimates.py -q` → FAIL.
- [ ] **Step 3:** implementar conforme Desenho §1 (rótulo → `pred_src`; percentual com vírgula via `ratio_fmt`-like).
- [ ] **Step 4:** `.venv\Scripts\python -m pytest -q` → tudo passa.
- [ ] **Step 5:** commit "Measure estimate error against real prices" (+ `Co-Authored-By`).

### Task 2: Cliente CSFloat sob demanda

**Files:**
- Create: `pricempire_mcp/csfloat.py`
- Create: `tests/test_csfloat.py`
- Modify: `tests/conftest.py` (`CSFLOAT_API_KEY=""` antes dos imports)

**Interfaces — Consumes:** `analysis.observe(..., predicted)`, `analysis.fresh_ask` (Task 1/Fase 1); `snapshot._c`; `db.kv_get/kv_set/iso/utcnow`.
**Produces:** `csfloat.lowest(conn, q, predicted=None) -> tuple[float, str] | None` (`(usd, rótulo)`); `csfloat.status(conn) -> str`;
`csfloat._transport = None`; `URL`, `DAILY_CAP = 60`, `CACHE = timedelta(minutes=15)`.

- [ ] **Step 1: Testes que falham** (chave via `monkeypatch.setenv("CSFLOAT_API_KEY", "k-teste")`; mock no
  formato real verificado: `{"data": [{"id": "1", "type": "buy_now", "price": 1800, "state": "listed",
  "reference": {"base_price": 1790, "predicted_price": 1760, "quantity": 710}, "item": {"market_hash_name":
  <nome>, "float_value": 0.3, "is_stattrak": false, "is_souvenir": false}}], "cursor": "x"}`):
  - `test_request_shape_parse_and_store`: GET na URL exata com exatamente os 4 params;
    `Authorization == "k-teste"`; retorna `(18.0, "CSFloat ao vivo")`; 1 linha `market_obs` com `src='live'`; `api.usage(conn)["used"] == 0`.
  - `test_cached_15_min`: 2ª chamada não envia e não cria nova checagem em `est_check`; com o ts recuado 16 min, envia de novo.
  - `test_recent_typed_price_counts_as_cache`: `observe(..., "csfloat", usd, "user")` agora → `lowest()` não
    envia e devolve `(usd, "preço informado")`.
  - `test_rejects_mismatch_garbage_implausible[...]`: outro nome, `[]`, `{"data": "x"}`, não-JSON, preço
    `"abc"`/`0`, 5×Buff → None e 0 linhas; só lixo/formato pausa; `csfloat_last` traz o motivo e, para
    formato inesperado/outro item, os nomes das chaves ou o nome recebido (nunca valores).
  - `test_skips_without_key_phase_name_or_stale_buff`: zero requisições nos três casos.
  - `test_failures_pause_and_never_leak_key[500,429,401,timeout]`: pausas 10 min / 1 h / 24 h / 10 min; retorna
    None; a chamada seguinte não envia; `status()` contém "pausado"; "k-teste" não aparece no caplog (DEBUG),
    em nenhum valor de kv nem em `market_obs`/`est_check`.
  - `test_daily_cap_counts_attempts_and_resets`: n=60 hoje → não envia; dia anterior → envia e grava n=1.
  - `test_live_price_records_prediction_check`: `lowest(conn, q, predicted=(0.97, "padrão do config"))` → 1 linha `est_check`.
- [ ] **Step 2:** `.venv\Scripts\python -m pytest tests/test_csfloat.py -q` → FAIL (módulo não existe).
- [ ] **Step 3:** implementar conforme Desenho §2 (`except Exception` → rollback se `conn.in_transaction`,
  pausa 10 min, guarda só `type(e).__name__`).
- [ ] **Step 4:** `.venv\Scripts\python -m pytest -q` → tudo passa.
- [ ] **Step 5:** commit "Add on-demand CSFloat lowest-listing lookup" (+ `Co-Authored-By`).

### Task 3: Ligar a CSFloat nas ferramentas + textos

**Files:**
- Modify: `pricempire_mcp/server.py` (`price`, `assess_buy`, `data_status`, `INSTRUCTIONS`, docstrings)
- Modify: `README.md`
- Test: `tests/test_tools_estimates.py`

**Interfaces — Consumes:** Task 1 (`observe(..., predicted)`, `estimate_errors`, `SRC["live"]`), Task 2 (`csfloat.lowest`, `csfloat.status`, `csfloat._transport`).

- [ ] **Step 1: Testes que falham:**
  - `test_assess_buy_uses_live_price`: CSFloat simulado a US$ 15,00 → saída contém "CSFloat ao vivo" e o
    preço em R$; não contém "ESTIMADO" nem a chave.
  - `test_price_shows_live_csfloat_and_falls_back_silently`: com mock ok → linha csfloat com "CSFloat ao
    vivo"; com 500 → linha com o rótulo da Fase 1, sem "HTTP"/"erro"; `data_status()` contém "pausado".
  - `test_live_lookup_teaches_even_read_only`: `server.write_denied` devolvendo mensagem → consulta ao vivo
    grava a linha `live` mesmo assim.
  - `test_bulk_paths_never_call_csfloat`: com `csfloat.lowest` trocado por uma função que levanta,
    `analysis.scan`, `portfolio.positions` e `notify.build` rodam sem erro.
  - `test_data_status_shows_csfloat_state`: sem chave → "desligado (sem CSFLOAT_API_KEY)".
  - `test_instructions_cover_screenshots`: `server.INSTRUCTIONS` menciona print/screenshot, `observed_price_brl`
    e `market=` (a ponte importa o mesmo texto).
- [ ] **Step 2:** `.venv\Scripts\python -m pytest tests/test_tools_estimates.py -q` → FAIL.
- [ ] **Step 3:** implementar conforme Desenho §3 e atualizar README/INSTRUCTIONS.
- [ ] **Step 4:** `.venv\Scripts\python -m pytest -q` → tudo passa.
- [ ] **Step 5:** commit "Use live CSFloat prices in price and assess_buy" (+ `Co-Authored-By`); revisão final
  do branch; merge na main e push.

## Verificação ponta a ponta
1. `.venv\Scripts\python -m pytest -q` → tudo verde.
2. Depois do deploy (sem chave): `data_status` via ponte mostra "CSFloat ao vivo: desligado (sem
   CSFLOAT_API_KEY)" e "Acerto das estimativas (30 d): ainda sem checagens"; os preços não mudaram.
3. Usuário cria a chave (csfloat.com/profile → developer) e adiciona `CSFLOAT_API_KEY` no Railway (sealed).
4. `price` da Scarlet Shamagh FT → linha csfloat "(CSFloat ao vivo)"; conferir com o menor anúncio no site;
   `data_status` mostra "1/60 hoje · última … ok" e a primeira checagem de erro. Se mostrar "resposta
   inesperada (…)" ou "outro item: …", ajustar o parser com os nomes de campos mostrados e novo deploy.
5. `assess_buy(... market="csfloat")` logo depois → "(CSFloat ao vivo)" sem nova chamada (contador continua 1/60).

## Riscos
- Chave com acesso à conta inteira num servidor na internet (só GET numa URL; testes provam que não vaza;
  variável sealed; saldo baixo; apagar a variável desliga).
- API sem documentação: o formato foi verificado em 28/11, mas pode mudar sem aviso; se mudar, a consulta
  cai na estimativa e o `data_status` mostra os nomes dos campos recebidos.
- As tarefas agendadas (insight diário) chamam `assess_buy(market="csfloat")` sozinhas — uso automático
  pequeno (≤60/dia), mas zona cinzenta dos termos; dá para tirar `market` do prompt se preferir.
- Itens de fase (Doppler/Fade com sufixo) nunca têm preço ao vivo.

## Fora do escopo
Qualquer chamada à CSFloat fora de `price`/`assess_buy`; varredura/amostragem em segundo plano; campos
`reference`/float/parâmetro `category`; leitura de `X-Ratelimit-*`; checagem de erro a partir de compras
registradas; Skinport e outras fontes; conversão de preço em ¥ (CNY); leitura de páginas da CS.Money/Youpin
pelo navegador; agregadores chineses (CSQAQ/SteamDT); escolha automática da base (ask × mediana 7d) — dá para fazer depois
com os dados de `est_check`.
