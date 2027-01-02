# Kraken

Telegram bot + Flask dashboard that scans Kraken markets and executes trades. `/scan` selects entries with a local news pipeline; execution and time/price exits are deterministic. The OpenCode/Kilo LLM servers connect to the MCP for news-based exit checks via `ask_condition`.

## Run

```sh
cp .env.template .env
# edit .env: TELEGRAM_TOKEN, TELEGRAM_CHAT_ID, and KRAKEN_API_KEY/SECRET for live trades
docker compose up -d --build
docker compose logs -f app
```

Dashboard: http://localhost:5002

![Dashboard](docs/dashboard.png)

## Telegram commands

- `/help` — command list
- `/model <n>` — select model n (switches to its server too)
- `/mcp [opencode|kilo]` — switch server (uses that server's default model)
- `/scan`, `/open <ticker> [leverage]`, `/close <id|ticker>|all`, `/roi [x]`, `/status`, `/list`

Default server is `kilo`. `/model <n>` resolves against the free models from:
`https://opencode.ai/inference/v1/models` and `https://ai-gateway.kilo.ai/api/v1/models`.

## Telegram

```text
⚙️ Setup
  Universe    : 45 active (1441 spot · 208 futures)
  Threshold   : score ≥ 60.0
  Feeds       : 1 sources
  Hold policy : 24h
  Trade size  : $100
  Bot leverage: 1x
  Paper mode  : yes
  Auto-open   : intensity ≥ 5
  Auto-close  : intensity ≤ 4
  Timeframes  : 1h, 1d
  MCP         : kilo
  Pairs       :
    AAPLX/USD:USD, ADA/USD, AMZNX/USD:USD, APT/USD, ARB/USD, ATOM/USD, AVAX/USD
    BNB/USD, BTC/USD, CHF/USD:USD, COINX/USD:USD, CRCLX/USD:USD, DOGE/USD, DOT/USD
    ETH/USD, EUR/USD:USD, GBP/USD:USD, GLDX/USD:USD, GOOGLX/USD:USD, HOODX/USD:USD
    INJ/USD, LINK/USD, LTC/USD, METAX/USD:USD, MSTRX/USD:USD, NEAR/USD
    NVDAX/USD:USD, OP/USD, PEPE/USD, QQQX/USD:USD, SEI/USD, SHIB/USD, SOL/USD
    SPX/USD:USD, SPYX/USD:USD, SUI/USD, TIA/USD, TON/USD, TRX/USD, TSLAX/USD:USD
    US100/USD:USD, WIF/USD, XAG/USD:USD, XAU/USD:USD, XRP/USD

📰 Phase 1 · News
  Fetched 8 items · Resolved 8/8
  Matched tickers (8):
    AAPLX/USD:USD ← 1 news
    CRCLX/USD:USD ← 1 news
    GOOGLX/USD:USD ← 1 news
    METAX/USD:USD ← 1 news
    MSTRX/USD:USD ← 1 news
    NVDAX/USD:USD ← 1 news
    SPYX/USD:USD ← 1 news
    XAU/USD:USD ← 1 news

🎯 Phase 2 · Scoring — 1 opportunity(ies)
▼ MSTRX/USD:USD  SHORT
  score 75 · close 24h · leverage 3x
/open MSTRX 3
8 candidates · 1/8 passed ≥ 60.0 

🤖 Phase 3 · Close review — 0 open trades
```

## Workflow

```mermaid
flowchart TD
    Start[scan command] --> Refresh[Refresh Kraken universe]
    Refresh --> News[News pipeline RSS Atom VADER ChromaDB LONG SHORT rows]
    News --> Resolve[Resolve tickers on Kraken]
    Resolve --> Download[Download OHLCV 1d 1h]
    Download --> Score[Composite score direction indicators]
    Score --> Filter[Top TOP_N score threshold]
    Filter --> Post[Post opportunities list leverage per ticker]
    Post --> Open[User open n ticker leverage]
    Open --> Trade[Open trade paper futures]
    
    subgraph Monitor [Monitor loop every 10s]
    Price[Price time exit check] --> MCP{Custom exit?}
    MCP -->|Yes| Ask[Ask MCP condition]
    MCP -->|No| Close[Close trade]
    Ask --> Close
    end

    style Start fill:#161b22,stroke:#58a6ff,color:#fff
    style News fill:#161b22,stroke:#2ecc71,color:#fff
    style Score fill:#161b22,stroke:#f0a800,color:#fff
    style Post fill:#161b22,stroke:#2ecc71,color:#fff
    style Open fill:#161b22,stroke:#58a6ff,color:#fff
    style Trade fill:#0e1117,stroke:#8b949e,color:#e6e6e6
    style MCP fill:#161b22,stroke:#e74c3c,color:#fff
```

**Close behavior:** `/close` (no args) only *lists* open trades — it does not close anything. Use `/close <id|ticker>` to close one, or `/close all` to close every open trade at once.

**Autonomous scan:** the bot runs `/scan` on its own every `AUTO_TRADE_REFRESH_SECONDS` (default 1 hour / 3600 seconds, `0` disables) and publishes the result in `TELEGRAM_CHAT_ID` (same chat that receives auto-closes). Includes opportunities, MCP-suggested leverage, and close suggestions for open trades. Activates only if `TELEGRAM_CHAT_ID` is defined. To disable: set `AUTO_TRADE_REFRESH_SECONDS=0` or leave `TELEGRAM_CHAT_ID` undefined.

## Services

| Service | Port | Role |
|---|---|---|
| `app` | 5002 | Telegram bot + dashboard |
| `opencode-server` | 4096 | OpenCode server |
| `kilo-server` | 4097 | Kilo server |

```mermaid
flowchart TD
    User[Telegram user] -->|/scan /open /close| TG[Telegram Bot API]
    TG --> App[Kraken App Telegram bot handler]
    Web[Browser] -->|HTTP| Flask[Flask dashboard 5002]
    Flask --> App

    App -->|OpenCode SDK| OP[opencode-server 4096]
    App -->|OpenCode SDK| KILO[kilo-server 4097]
    OP -->|MCP client| MCPExt[(External MCP MCP_SERVER_URL)]
    KILO -->|MCP client| MCPExt

    App -->|REST| Kraken[(Kraken API market data orders)]
    App -->|local| News[News pipeline RSS Atom VADER]
    App -->|read/write| Trades[(trades.json root bind-mounted)]

    style App fill:#161b22,stroke:#58a6ff,color:#fff
    style OP fill:#161b22,stroke:#2ecc71,color:#fff
    style KILO fill:#161b22,stroke:#2ecc71,color:#fff
    style MCPExt fill:#161b22,stroke:#e74c3c,color:#fff
    style Kraken fill:#0e1117,stroke:#8b949e,color:#e6e6e6
    style News fill:#0e1117,stroke:#8b949e,color:#e6e6e6
    style Trades fill:#0e1117,stroke:#f0a800,color:#fff
```

Both LLM servers connect to the MCP at `$MCP_SERVER_URL` (default `http://host.docker.internal:3607/mcp`) and expose `run_macro_strategy`, but `/scan` no longer calls it. The MCP is required only for custom-condition exits via `ask_condition`; `/scan` entry selection is local. If the MCP is unavailable, those exits log an error and the monitor continues.

## Files

- `app/` — bot code (`app.py`, `src/news_pipeline.py`), Dockerfile, requirements, tests
- `app/tests/test_news.py` — news row/direction boundary tests
- `servers/opencode/` — OpenCode server Dockerfile + entrypoint
- `servers/kilo/` — Kilo server Dockerfile + entrypoint
- `docker-compose.yml` — services

## Main env vars

`OPENCODE_MODEL`, `KILO_MODEL` (default model per server), `OPENCODE_SERVER_URL`, `KILO_SERVER_URL`, `MCP_SERVER_URL`, `TRADE_SIZE_USD`, `LEVERAGE` (default `1`), `PAPER_MODE`, `AUTO_TRADE_REFRESH_SECONDS` (default `3600`/1h, `0` disables), `AUTO_TRADE_THRESHOLD_OPEN` (default `5`), `AUTO_TRADE_THRESHOLD_CLOSE` (default `4`).

## Tests

```sh
cd app && python -m unittest discover -s tests
```