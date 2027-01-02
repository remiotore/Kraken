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

## Telegram commands

- `/help` — command list
- `/model <n>` — select model n (switches to its server too)
- `/mcp [opencode|kilo]` — switch server (uses that server's default model)
- `/scan`, `/open <ticker> [leverage]`, `/close <id|ticker>|all`, `/roi [x]`, `/status`, `/list`

Default server is `kilo`. `/model <n>` resolves against the free models from:
`https://opencode.ai/inference/v1/models` and `https://ai-gateway.kilo.ai/api/v1/models`.

## Workflow

1. `/scan` refreshes the Kraken universe (spot/futures/main symbols).
2. The local news pipeline fetches recent RSS/Atom articles, extracts full text, normalizes/dedupes, scores sentiment with VADER, stores/updates narratives in ChromaDB, and matches symbol terms against the Kraken universe. It returns up to 10 `LONG`/`SHORT` rows with 1–5 intensity and 12h/24h exits.
3. `/scan` resolves those tickers on Kraken, downloads OHLCV for the 1d/1h macro/timing timeframes, and computes a deterministic composite score using the news direction. It keeps the top `TOP_N` (default 5) and filters `score >= SCORE_THRESHOLD` (default 60).
4. It posts an opportunities list; `/open <n|ticker> [leverage]` opens a trade with the news direction/intensity/hold/exit. `/scan` also asks the MCP for a suggested leverage per ticker, which becomes the default when you open without specifying one (explicit leverage overrides it). `/scan` does not execute trades automatically.
5. A monitor loop closes trades on price or time exits deterministically. Trades with a custom exit that is neither price- nor time-based call the MCP `ask_condition` check (with a cooldown); `/scan` rows use time-based exits, so entry selection does not require the MCP.

**Close behavior:** `/close` (no args) only *lists* open trades — it does not close anything. Use `/close <id|ticker>` to close one, or `/close all` to close every open trade at once.

**Autonomous scan:** the bot runs `/scan` on its own every `SCAN_INTERVAL_SECONDS` (default 4 hours) and publishes the result in `TELEGRAM_CHAT_ID` (same chat that receives auto-closes). Includes opportunities, MCP-suggested leverage, and close suggestions for open trades. Activates only if `TELEGRAM_CHAT_ID` is defined. To disable: set `SCAN_INTERVAL_SECONDS=0` or leave `TELEGRAM_CHAT_ID` undefined.

## News pipeline (replaces MCP macro strategy)

`/scan` no longer asks the MCP for a macro table or a second validation pass. `app/news_pipeline.py` fetches RSS/Atom feeds, extracts full text, normalizes/dedupes, scores sentiment with VADER, stores narratives in ChromaDB, and matches terms against the Kraken main universe. It returns LONG/SHORT rows with 1–5 intensity and 12h/24h time-based exits; `/scan` uses those rows directly.

- `NEWS_FEEDS` — pipe-separated feeds (default FT, Foreign Policy, Defense One)
- `NEWS_DAYS` — lookback window (default 30)
- `NEWS_CACHE_PATH` / `CHROMADB_PATH` — cache and narrative store (persisted in the `app-data` volume)

The first scan may be slower: it downloads the embedding model and extracts full text. `ask_condition` is used only by the exit monitor for custom, non-price/non-time exits; `/scan` entries use time-based exits.

## Services

| Service | Port | Role |
|---|---|---|
| `app` | 5002 | Telegram bot + dashboard |
| `opencode-server` | 4096 | OpenCode server |
| `kilo-server` | 4097 | Kilo server |

Both LLM servers connect to the MCP at `$MCP_SERVER_URL` (default `http://host.docker.internal:3607/mcp`) and expose `run_macro_strategy`, but `/scan` no longer calls it. The MCP is required only for custom-condition exits via `ask_condition`; `/scan` entry selection is local. If the MCP is unavailable, those exits log an error and the monitor continues.

## Files

- `app/` — bot code (`app.py`, `news_pipeline.py`), Dockerfile, requirements, tests
- `app/tests/test_news.py` — news row/direction boundary tests
- `servers/opencode/` — OpenCode server Dockerfile + entrypoint
- `servers/kilo/` — Kilo server Dockerfile + entrypoint
- `docker-compose.yml` — services

## Main env vars

`OPENCODE_MODEL`, `KILO_MODEL` (default model per server), `OPENCODE_SERVER_URL`, `KILO_SERVER_URL`, `MCP_SERVER_URL`, `TRADE_SIZE_USD`, `LEVERAGE` (default `1`), `PAPER_MODE`.

## Tests

```sh
cd app && python -m unittest discover -s tests
```