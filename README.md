# Pricempire MCP — oportunidades de skins CS2 no tier grátis

MCP local (Python) que deixa o Claude responder "quanto vale X?", "o que caiu de preço?", "vale comprar X por R$ Y?" e acompanhar seu portfólio, usando o tier **Trader (grátis)** da Pricempire: 1.000 chamadas/mês.

## Como cabe em 1.000 chamadas
- Uma chamada a `/v4/trader/items/prices` traz **o mercado inteiro** (~49,6 mil itens, ~30 MB). O servidor faz isso ~3x/dia e salva em SQLite.
- **Todas as perguntas no chat são respondidas pelo cache e gastam 0 chamadas.** Uso típico: ~8 a 10 chamadas/dia, ~230/mês.
- Cada chamada é registrada antes de sair. O servidor avisa em 500, para as automáticas em 700, exige `force` em 900 e recusa tudo em 950.

**Limites do tier Trader (verificados):**
- Preços vêm **só do Buff163 e do Skins.com**. A API recusa outras fontes com HTTP 400, e não tem bid nem volume.
- Preços em CSFloat, csmoney e Youpin são **estimados** a partir do Buff. Cada linha mostra a origem da razão (padrão do config, aprendido de n itens, preço informado, sua compra). Os números do config são só o ponto de partida: preços reais passam a valer sozinhos.
- Para uma decisão de compra, informe ao `assess_buy` o preço que você está vendo no mercado (`observed_price_brl`).
- **Como ensinar a estimativa:** com permissão de escrita, o preço informado (e cada compra registrada com `record_trade`) vira a referência daquele item no mercado por 14 dias e entra na média do mercado (mediana, 90 dias; só preços entre 0,6× e 1,6× o Buff, com Buff atualizado). Fora disso o preço é ignorado e a resposta avisa "não aprendido". Conexão somente leitura não ensina.
- **CSFloat ao vivo (opcional):** com `CSFLOAT_API_KEY` configurada, `price` e `assess_buy(market="csfloat")` consultam o menor anúncio da skin na CSFloat, uma skin por vez (máx. 60 por dia, resultado válido por 15 min); a consulta também ensina a estimativa, mesmo em conexão somente leitura. `data_status` mostra o estado e a linha "Acerto das estimativas (30 d)" (erro médio da estimativa contra preços reais). Sem a chave, tudo continua estimado.
- **CS.Money e Youpin** não têm API: mande um print dos anúncios no chat e o Claude lê o menor preço e ensina a estimativa (Youpin em ¥: informe o valor em R$).

## Instalação
```powershell
cd "C:\Users\User\OneDrive\Documents\Projects\Pricempire MCP"
python -m venv .venv
.\.venv\Scripts\pip install -e ".[dev]"
```
Coloque a chave em `.env` (`PRICEMPIRE_API_KEY=...`). O arquivo está no `.gitignore`.

Aviso no celular (opcional): crie uma tarefa na nuvem com acionamento **API** e as instruções de
`prompts/aviso-nuvem.md`, e coloque no `.env` a URL de disparo e o token dela:
`COWORK_TRIGGER_URL=https://api.anthropic.com/v1/claude_code/routines/trig_.../fire` e
`COWORK_TRIGGER_TOKEN=sk-ant-oat01-...`. Depois de cada snapshot, se houver alerta disparado ou
COMPRA CANDIDATA nova (liquidez A/B, R$ 50–1.500, cada item no máximo 1x por dia), o MCP dispara a
tarefa com o texto pronto. Reinicie o Claude Desktop depois de editar o `.env`.

### Claude Code
```powershell
claude mcp add pricempire -- "C:\Users\User\OneDrive\Documents\Projects\Pricempire MCP\.venv\Scripts\python.exe" -m pricempire_mcp.server
```

### Claude Desktop
Em Settings → Developer → Edit Config, adicione:
```json
{
  "mcpServers": {
    "pricempire": {
      "command": "C:\\Users\\User\\OneDrive\\Documents\\Projects\\Pricempire MCP\\.venv\\Scripts\\python.exe",
      "args": ["-m", "pricempire_mcp.server"]
    }
  }
}
```

### Opcional: snapshots com o Claude fechado
Para o histórico continuar crescendo mesmo com o Claude fechado:
```powershell
schtasks /Create /TN "Pricempire snapshot" /SC DAILY /ST 08:00 /RI 360 /DU 13:00 /TR "\"C:\Users\User\OneDrive\Documents\Projects\Pricempire MCP\.venv\Scripts\python.exe\" -m pricempire_mcp.snapshot"
```
Esse comando roda às 08:00, 14:00 e 20:00. Ele usa a mesma trava de cota do servidor: se o snapshot ainda estiver recente, não gasta nada.

## Hospedar no Railway (HTTP + OAuth, para claude.ai, celular e Cora)
Com `MCP_TRANSPORT=http` o servidor fala streamable HTTP em `/mcp` e é o próprio servidor OAuth 2.1
(registro dinâmico de clientes, PKCE, refresh token rotativo). Cada cliente que conecta cai na página
`/oauth/approve`, que pede a **senha do dono**; ali você escolhe só leitura ou leitura + escrita.

| Escopo | Libera |
|---|---|
| `pricempire:read` | price, find_dips, assess_buy, portfolio, alerts (listar), data_status (status/backtest), prévia do inventário |
| `pricempire:write` | record_trade, alerts add/remove, import_steam_inventory com apply, data_status refresh (gasta cota) |

1. Novo projeto no Railway a partir deste repositório (usa o `Dockerfile`).
2. Adicione um **Volume** montado em `/data` (é onde fica o SQLite).
3. Gere um domínio público em Settings → Networking.
4. Variáveis:
   - `PUBLIC_URL` = `https://<seu-app>.up.railway.app` (sem barra no fim)
   - `MCP_OWNER_PASSWORD` = senha longa (mínimo 12 caracteres)
   - `PRICEMPIRE_API_KEY`
   - opcional: `CSFLOAT_API_KEY` (crie em csfloat.com/profile → aba developer; marque a variável como "sealed" no Railway e mantenha saldo baixo na conta, pois a chave dá acesso à conta toda; apagar a variável desliga a consulta)
   - opcionais: `COWORK_TRIGGER_URL`, `COWORK_TRIGGER_TOKEN` (aviso na nuvem) e
     `PRICEMPIRE_CONFIG_TOML` (o conteúdo do seu `config.toml`, ex.: razões e `snapshots_per_day`)
5. Conecte o cliente com a URL `https://<seu-app>.up.railway.app/mcp` (claude.ai: conector personalizado;
   Cora: cadastrar conector só com a URL e clicar em Conectar).

Na página de aprovação, confira o **endereço em destaque** (para onde a autorização vai): o nome do app
é escolhido por quem se registrou e pode ser falso. A escrita vem desmarcada; marque só para quem precisa.

**Dados:** o Volume começa vazio (histórico, portfólio, alertas e contador de cota do mês zerados; o
contador da Pricempire continua contando as chamadas já feitas pelo PC). Recrie os alertas pelo chat.

### Claude Desktop sem conector personalizado (ponte local)
Se a organização não deixa adicionar conector personalizado, a ponte `pricempire_mcp.bridge` faz o Desktop
usar o servidor hospedado como se fosse um MCP local:
```powershell
& ".\.venv\Scripts\python.exe" -m pricempire_mcp.bridge login
```
(abre o navegador na página de aprovação; o endereço em destaque deve ser `127.0.0.1:33418`). No
`claude_desktop_config.json`, o `pricempire` passa a rodar `python -m pricempire_mcp.bridge`. Os tokens
ficam em `%APPDATA%\pricempire-mcp\bridge_auth.json` e renovam sozinhos; se a ponte disser "sem login
válido", rode o `login` de novo. Outra URL: variável `PRICEMPIRE_REMOTE_URL`.

Depois que o Railway estiver no ar, **desligue tudo que baixa snapshot ou manda aviso no PC** — senão a
cota é gasta em dobro e os avisos chegam duplicados:
- tire o `pricempire` do `claude_desktop_config.json` (use o conector remoto);
- no Claude Code: `claude mcp remove pricempire` e
  `claude mcp add --transport http pricempire https://<seu-app>.up.railway.app/mcp`;
- apague a tarefa agendada do Windows, se criou: `schtasks /Delete /TN "Pricempire snapshot" /F`;
- e remova `COWORK_TRIGGER_URL`/`COWORK_TRIGGER_TOKEN` do `.env` local.

## Tools
| Tool | O que faz | Chamadas |
|---|---|---|
| `price` | Preço atual em BRL, nº de anúncios, medianas 7/30/90d e estimativa nos seus mercados | 0 |
| `find_dips` | Varre o mercado: o que caiu abaixo da própria mediana, sem armadilhas, ranqueado | 0 |
| `assess_buy` | Veredito COMPRA CANDIDATA / ESPERAR / EVITAR / DADOS INSUFICIENTES, com a conta completa | 0 |
| `record_trade` | Registra compra ou venda (FIFO), com taxa, IOF e custo fixo; `float_value`/`seed`/`phase` guardam um exemplar e a venda dele baixa o lote certo | 0 |
| `portfolio` | Posições, P&L em BRL separado em variação do item e do câmbio, trade protection, exemplares com float/seed | 0 |
| `sell_plan` | Por posição: líquido em venda rápida, melhor saída hoje e alvo conservador vs seu custo, dias de posse e tendência | 0 |
| `category_index` | Tendência de facas ou luvas (ou de um recorte, ex.: "scarlet shamagh"): mediana entre itens, quem mais subiu e caiu | 0 |
| `import_steam_inventory` | Importa o inventário público da Steam (datas de trade protection) | 0 Pricempire |
| `alerts` | Alertas de preço locais, checados a cada snapshot | 0 |
| `data_status` | Cota, idade do cache, `refresh` manual, `backtest` dos vereditos | 0 / 1 |

Exemplos no chat:
- "quanto vale a AK Redline FT?"
- "o que caiu nos últimos 30 dias entre R$ 50 e R$ 500?"
- "vale comprar MAG-7 Sand Dune MW por R$ 27,50 no CSFloat?"
- "registra compra de 1 AK Redline FT por R$ 125 no csfloat"
- "meu portfólio"

## Como o veredito funciona
1. **Filtros de armadilha** (descartam antes do ranking): preço < US$3, menos de 10 anúncios, preço com mais de 12h, média de 7d muito diferente da mediana de 7d (manipulação) e pump.
2. **Sinais de faca caindo:**
   - queda em escada (7d < 30d < 90d);
   - Skins.com caindo junto com o Buff;
   - oferta crescendo;
   - 3 fechamentos diários seguidos em queda;
   - presença no top de queda da Pricempire.
3. **Sinais de barganha:**
   - queda recente sobre uma base estável;
   - queda só no Buff;
   - oferta estável;
   - liquidez alta.
4. **Edge líquido:** compra no mercado escolhido somando taxa e IOF; saída na mediana menor de 30d/90d, descontando taxa e saque. O resultado é penalizado pela tendência dos ~7 dias de trade protection.

Os limiares são **heurísticas não testadas**. Todo veredito é registrado, e depois de ~60 dias o `data_status(action="backtest")` mostra o retorno real de 7 e 14 dias por tipo de veredito.

Dados: Pricempire.com. Uso pessoal e informativo, não é recomendação financeira.

## Testes
```powershell
.\.venv\Scripts\python -m pytest -q
```
Os testes não fazem nenhuma chamada à API.
