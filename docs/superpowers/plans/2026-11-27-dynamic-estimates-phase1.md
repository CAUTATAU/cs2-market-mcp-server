# Estimativas dinâmicas fora do Buff — Fase 1 (só código, sem API nova, sem custo)

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** a margem de CSFloat, CS.Money, Youpin e BuffMarket deixa de ser fixa e passa a ser aprendida
com preços reais que já chegam ao MCP (preço que o usuário informa e compras registradas), com o rótulo
de origem em cada estimativa.

**Architecture:** uma tabela `market_obs` guarda cada preço real visto fora do Buff junto com o ask e a
mediana 7d do Buff naquele momento. `analysis.market_ratios()` vira o modelo aprendido (preço do próprio
item ≤14 d → média do mercado, separada para itens de padrão → valor do config enquanto não há dados) e
`analysis.ratio()` passa a devolver razão + rótulo. A conta de edge/break-even não muda; sem dados, todos os
números ficam idênticos aos de hoje.

**Tech Stack:** Python ≥3.11, SQLite, pytest, mcp SDK 2.3. Nenhuma dependência e nenhuma API nova.

**Execução (escolhida pelo usuário):** subagentes com revisão (`superpowers:subagent-driven-development`);
no fim, revisão do branch inteiro, commit e **push na main** (o Railway faz o deploy sozinho). No início,
copiar este arquivo para `docs/superpowers/plans/2026-11-27-dynamic-estimates-phase1.md` e commitar.

**Spec:** este arquivo (Contexto + Desenho). Pedido do usuário em 27/11: solução simples agora, no próprio
código e sem custo; estratégias mais eficientes (APIs, CSFloat ao vivo) numa Fase 2.

## Contexto
O preço em outros mercados é estimado como `ask do Buff × fator fixo` (`config` `ratio_buy/ratio_sell`,
lido em `analysis.ratio()`). Na Scarlet Shamagh FT o fator 0,97 da CSFloat deu R$ 682 com o anúncio real a
R$ 645 (−5,4%); a pesquisa mostrou que nenhum fator fixo funciona (a diferença para o Buff muda por item e
por data). Hoje `ratio()` é chamado em `edge()` (2×), `portfolio.best_exit`, `server.price` (2×) e na linha
de posição do `assess_buy`; `market_ratios()` em `scan`, `positions`, `price`, `assess_buy` e
`record_trade`. As 2 trades reais não têm `buff_ask_usd`, então na prática tudo usa o fator fixo. (O
servidor usa csfloat 0,97/0,97 via `PRICEMPIRE_CONFIG_TOML`; esse valor vira só o ponto de partida.)

## Desenho
**Observações** — tabela nova (nasce no próximo `connect`, sem migração):
```sql
CREATE TABLE IF NOT EXISTS market_obs(  -- preços reais fora do Buff (USD) vs o Buff naquele momento
  day TEXT NOT NULL, item_id INTEGER NOT NULL, market TEXT NOT NULL, source TEXT NOT NULL, -- 'user' hoje
  ts TEXT NOT NULL, usd REAL NOT NULL, buff_usd REAL NOT NULL, buff_m7 REAL,
  PRIMARY KEY(item_id, market, source, day)) WITHOUT ROWID;
```
Compras registradas (`trades`, `side='buy'`, `buff_ask_usd>0`, mercado ≠ buff) entram direto na leitura
como fonte `trade`. Vendas não ensinam.

**Aceite (`observe`)**: mercado ≠ `buff`; ask do Buff com ≤12 h (`MAX_AGE`); `0 < usd < inf`;
`usd/A ∈ [0,6; 1,6]` (pega erro de digitação grosseiro, moeda ou item errado); `INSERT OR REPLACE` (mesmo
item/mercado/dia substitui → redigitar corrige).

**Modelo (`market_ratios`)** — janela 90 d; vale a última observação válida por (mercado, item):
- ≤14 d → entrada do **item** (só para preço de compra).
- Média do mercado por (mercado, `items.pattern_sensitive`): 1 voto por item, só itens com Buff ≥ US$ 3;
  mediana `m` de `usd/buff_usd` em `n` itens → razão `(n·m + 3·ratio_buy_config)/(n+3)` (com poucos itens
  fica perto do config; com muitos, vale o que foi visto).

**`ratio(cfg, ratios, q, market, side) -> (razão, rótulo)`** (sempre relativa ao ask atual `A`):
- `buff` → config, "Buff".
- Compra: item → preço atual = `usd × (M7_agora/buff_m7)` (ou `× A_agora/buff_usd` sem M7); razão =
  preço/A_agora; rótulo "preço informado há 2 d" / "sua compra há 5 d". Seguir a mediana 7d evita herdar
  picos do ask (o erro da Shamagh). Senão média → "aprendido de n item(ns)". Senão → "padrão do config".
- Venda: **nunca** o item (senão o preço pago se cancela e o edge deixa de depender dele); média do mercado
  × `ratio_sell/ratio_buy`; sem dados = `ratio_sell` exato.
- `assess_buy` monta o modelo **antes** de gravar o preço informado.

**Preço informado (`observed_price_brl` no `assess_buy`, com `market`)**: sempre usado na conta; só ensina
se `write_denied() is None` (conexão só-leitura, como a Cora, não ensina; aparece uma nota). Qualquer
mercado serve: `assess_buy(query, market="csmoney", observed_price_brl=745)` ensina a CS.Money.

**O que o usuário vê** (pt-BR):
- `price`: `- csfloat: R$ 651,20 / R$ 617,40 (preço informado há 2 d)` · `(aprendido de 3 item(ns))` ·
  `(padrão do config — informe o preço real)`.
- `assess_buy`, linha Compra: `(preço informado)` | `(ESTIMADO: Buff × 0,96, aprendido de 3 item(ns))` |
  `(ESTIMADO: padrão do config)`; linha Saída alvo acrescenta a origem da razão de venda.
- `record_trade` (compra fora do Buff): "Preço vs Buff ask: 0,917 — vira a referência do item em csfloat
  por 14 dias e entra na média do mercado." (ou "fora de 0,6–1,6× o Buff, não usado").
- `find_dips`: rodapé explica a ordem (preço real do item ≤14 d → média aprendida → config).
- `data_status`: linha "Estimativa (× ask Buff)" por mercado com origem e nº de itens com preço próprio.
- `INSTRUCTIONS` (vale também para a ponte): quando o usuário citar um preço visto em algum mercado,
  chamar `assess_buy(query, market=<mercado>, observed_price_brl=<preço>)` — usa e ensina a estimativa.

## Global Constraints
- Nenhuma dependência, API ou chamada à Pricempire nova; nenhum custo novo.
- Sem observações, todo número (preços, edge, break-even, portfólio) fica idêntico ao de hoje.
- Textos em pt-BR; preços guardados em USD (BRL só na exibição, via `fx.usd_brl`).
- Testes offline; os 56 testes atuais continuam passando.

## Review Focus
1. Preço digitado errado mas plausível (R$ 580 em vez de 645) → vale para o item por até 14 d; redigitar no
   mesmo dia substitui. Teste na Task 1 (`replaces_same_day`).
2. Conexão só-leitura (Cora) informando preço → usado na conta, não ensina. Teste na Task 2.
3. Preço pago se cancelando no edge → a venda nunca usa o item. Teste na Task 1 (`exit_never_uses_item_price`)
   e na Task 2 (`model_built_before_storing_typed_price`).
4. Item de padrão (★, Doppler) puxando a média de skins normais → médias separadas. Teste na Task 1 (`pool_…split_by_pattern…`).
5. Buff com ask velho (>12 h) ou item de centavos → não ensina / não entra na média. Testes na Task 1.

---

### Task 1: Modelo aprendido (observações + razão dinâmica)

**Files:**
- Modify: `pricempire_mcp/db.py` (SCHEMA: `market_obs`)
- Modify: `pricempire_mcp/analysis.py` (seção "market ratios" inteira e `edge()`)
- Modify: `pricempire_mcp/portfolio.py` (`best_exit` passa `q` para `ratio`)
- Modify: `pricempire_mcp/server.py` (mínimo para compilar: `price` e a linha de posição do `assess_buy`
  passam `q` a `ratio` e usam o rótulo no lugar de "calibrado"/"estimativa")
- Test: `tests/test_analysis.py`, `tests/test_portfolio.py`

**Interfaces — Produces:**
- `analysis.BAND = (0.6, 1.6)`, `ITEM_DAYS = 14`, `POOL_DAYS = 90`, `K_POOL = 3`, `PENNY_USD = 3.0`,
  `SRC = {"user": "preço informado", "trade": "sua compra"}`
- `analysis.fresh_ask(q: dict) -> float | None` (A se `q["upd"]` ≤ `MAX_AGE`)
- `analysis.observe(conn, q: dict, market: str, usd: float, source: str) -> float | None` (razão gravada ou None)
- `analysis.market_ratios(conn) -> dict`: `("item", market, item_id) -> {"usd","buff_usd","buff_m7","ts","src"}`,
  `("pool", market, pattern: bool) -> (median, n)`; `{}` = sem dados
- `analysis.ratio(cfg, ratios, q, market, side) -> tuple[float, str]`
- `analysis.edge(...)`: assinatura igual; resultado ganha `buy_src: str | None` (None com preço observado)
  e `exit_src: str`; `estimated = buy_market != "buff" and not observed_usd`

- [ ] **Step 1: Testes que falham** (`q` com `A`, `M7`, `upd` recente; `cfg_rb/cfg_rs` = razões do config):
  - `test_ratio_without_observations_is_config`: compra `== (cfg_rb, "padrão do config")`; venda `== cfg_rs` exato;
    `ratio(cfg,{},q,"buff","buy")[1] == "Buff"`.
  - `test_item_price_sets_buy_only_and_pool_shrinks_to_config`: `observe(conn,q,"csfloat",0.9*A,"user") == 0.9`;
    compra 0,9 com rótulo começando "preço informado"; venda `== ((0.9+3*cfg_rb)/4)*(cfg_rs/cfg_rb)`,
    rótulo "aprendido de 1 item(ns)".
  - `test_item_price_follows_buff_trend_not_spike`: obs `usd=645` com `A=703, M7=790`; depois `A=673, M7=785`
    → `ratio(...)[0]*673 == pytest.approx(645*785/790, abs=0.01)`.
  - `test_windows_14d_item_90d_pool`: obs com 15 d → compra vem da média; 91 d → config.
  - `test_pool_one_vote_per_item_split_by_pattern_skips_penny`: item visto em 3 dias conta só o último; item
    ★ só na média de padrão; item de US$ 2 tem entrada de item mas fica fora da média; mediana e encolhimento exatos.
  - `test_observe_rejects_buff_stale_and_implausible_and_replaces_same_day`: buff, ask com 13 h, NaN, inf, 0,
    −1, 0,5×A, 1,7×A → None e 0 linhas; duas obs válidas no mesmo dia → 1 linha com a última.
  - `test_buy_trades_teach_sell_trades_and_outliers_do_not` (`tests/test_portfolio.py`, via
    `portfolio.record_trade`): compra → rótulo "sua compra"; venda ou compra a 2×A → nada muda.
  - `test_exit_never_uses_item_price`: `ratios` montado à mão só com a entrada de item a 0,8 →
    `edge["p_buy"] == A*0.8` e `exit_target` igual ao calculado com a razão de venda do config.
  - Ajustar `test_estimated_market_price_is_labelled`: também `edge["buy_src"] == "padrão do config"`.
- [ ] **Step 2:** `.venv\Scripts\python -m pytest tests/test_analysis.py tests/test_portfolio.py -q` → FAIL (`observe` não existe).
- [ ] **Step 3:** implementar tabela, `fresh_ask`, `observe`, novo `market_ratios` (uma query: `market_obs`
  UNION ALL compras de `trades`, com `items.pattern_sensitive`, ordenada por ts), `ratio`, `_ago(ts)` ("agora"
  <5 min, "há N min", "há N h" <48 h, senão "há N d"), `buy_src/exit_src` no `edge`; apagar o corpo antigo de
  `market_ratios` e o booleano "calibrado"; ajustar `best_exit` e os 2 pontos do `server`.
- [ ] **Step 4:** `.venv\Scripts\python -m pytest -q` → tudo passa.
- [ ] **Step 5:** commit "Learn non-Buff price ratios from real observations" (+ `Co-Authored-By`).

### Task 2: Ferramentas, textos e documentação

**Files:**
- Modify: `pricempire_mcp/server.py` (`price`, `assess_buy`, `record_trade`, `find_dips`, `data_status`,
  `INSTRUCTIONS`, docstrings)
- Modify: `README.md` (limites; como ensinar a estimativa), `pricempire_mcp/config.py` e `config.example.toml`
  (comentários: `ratio_buy` = ponto de partida até haver preços reais; `ratio_sell/ratio_buy` = quanto
  abaixo do menor anúncio se vende)
- Test: `tests/test_tools_estimates.py` (novo; chama as funções das ferramentas direto, com
  `monkeypatch.setattr(server, "connect", lambda: db.connect(caminho_do_teste))`)

**Interfaces — Consumes:** Task 1 (`market_ratios`, `ratio`, `observe`, `edge["buy_src"/"exit_src"]`).

- [ ] **Step 1: Testes que falham:**
  - `test_typed_price_learned_only_with_write_scope`: `server.write_denied` devolvendo mensagem → saída com
    "não aprendido" e 0 linhas em `market_obs`; sem o patch → 1 linha `user` e saída com "(preço informado)".
  - `test_model_built_before_storing_typed_price`: o veredito/edge de `assess_buy(observed_price_brl=Y)`
    muda quando Y muda.
  - `test_price_shows_origin_labels`: sem dados → "padrão do config"; após um preço informado para csfloat →
    linha csfloat com "preço informado".
  - `test_record_trade_reports_ratio_and_band`: compra plausível → "vira a referência"; compra a 2×A → "não usado".
  - `test_data_status_shows_estimate_line`: contém "Estimativa (× ask Buff)".
- [ ] **Step 2:** `.venv\Scripts\python -m pytest tests/test_tools_estimates.py -q` → FAIL.
- [ ] **Step 3:** implementar conforme "O que o usuário vê" (no `assess_buy`: `ratios = market_ratios(conn)`
  primeiro, depois `observe`), atualizar README e comentários do config.
- [ ] **Step 4:** `.venv\Scripts\python -m pytest -q` → tudo passa.
- [ ] **Step 5:** commit "Show learned estimates and how to teach them" (+ `Co-Authored-By`); revisão
  final do branch por revisor independente; `git push origin main`.

## Verificação ponta a ponta
1. `.venv\Scripts\python -m pytest -q` → tudo verde.
2. Depois do deploy, via ponte: `data_status` mostra a linha de estimativas com "padrão do config" e
   nenhum número mudou (ainda sem observações).
3. `assess_buy("Scarlet Shamagh FT", market="csfloat", observed_price_brl=645)` → "Compra: R$ 645,00
   (preço informado)"; em seguida `price` da mesma skin → linha csfloat com "preço informado há …", e as
   outras luvas/facas passam a mostrar "aprendido de 1 item(ns)" na csfloat.
4. Pela Cora (só-leitura), o mesmo `assess_buy` mostra a nota "não aprendido".

## Riscos que continuam (Fase 1)
- O modelo só melhora quando chegam preços reais (você informando ou compras registradas); até lá, o
  rótulo "padrão do config — informe o preço real" deixa claro que é chute.
- Se o desconto de um item num mercado for permanente, o edge com venda no mesmo mercado fica um pouco
  otimista (a venda usa a média do mercado, não o item).
- Itens normais aprendem mais devagar se você consultar mais ★.

## Fase 2 (depois, com mais tempo)
- CSFloat ao vivo sob demanda com chave do usuário (desenho já feito em 27/11: `csfloat.py`, só em
  `price`/`assess_buy`, cache 15 min, 60/dia; chave = conta inteira; sem chave a API responde 403).
- Medir o erro das estimativas a cada preço real e escolher a melhor base (ask atual, mediana 7d,
  fechamento anterior) com dados.
- Outras referências automáticas (a API pública da Skinport respondeu 403 do Cloudflare em 27/11; reavaliar).
- Médias por tipo/faixa de preço, entrada de preço em CNY para a Youpin.

## Fora do escopo da Fase 1
Qualquer API externa nova; CSFloat ao vivo; pesos por recência; bandas ±; aprendizado do lado de venda;
ferramentas para editar/apagar observações; backfill das 2 trades antigas; mudar os prompts agendados.
