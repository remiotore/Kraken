# Kraken

Telegram bot and Flask dashboard that scans the Kraken universe (spot, xStocks, forex, commodities, and indices) using an OpenCode agent and an external MCP that returns opportunities.

> Not financial advice. Paper mode is enabled by default (`PAPER_MODE=true`).

## Architecture

```
Telegram ──► app: bot + Flask :5002 ──HTTP (SDK)──► opencode-server :4096
                   │                                        │
                   └── ccxt ──► Kraken API                  └── remote MCP (e.g. :3607/mcp)
```

Two services in `docker-compose.yml`:

| Service | Container | Port | Role |
|---|---|---|---|
| `opencode-server` | `opencode-mcp` | `127.0.0.1:4096` | Runs `opencode serve`; runs the agent and registers the MCP `opencode-macro` |
| `app` | `kraken-app` | `0.0.0.0:5002` | Telegram bot, Flask dashboard, and broker (paper/live) |

The MCP is not part of this repo: it must be running and responding at the configured URL. It must expose an MCP endpoint at `/mcp` and the `run_macro_strategy` tool. The OpenCode container entrypoint registers it under the name `opencode-macro`, which is the name the app uses.

## Requirements

- Docker Engine and Docker Compose v2.
- Telegram bot token and chat ID.
- Model credentials inside the OpenCode container (see below).
- The MCP running on the configured port.

## Quick start

```bash
cp .env.template .env
# Edit .env with TELEGRAM_TOKEN, TELEGRAM_CHAT_ID, and the model credentials.
docker compose up --build -d
docker compose logs -f app
```

- Dashboard: http://localhost:5002
- OpenCode: http://localhost:4096 (localhost only; do not expose it to the Internet)
- Default MCP: `http://host.docker.internal:3607/mcp` (on the host)

Useful commands:

```bash
docker compose ps
docker compose logs -f opencode-server
docker compose exec opencode-server opencode mcp list
docker compose restart app
docker compose down
```

`docker compose down` removes the containers; `trades.json` is lost because it lives inside the `app` container. If you need to keep it, use `stop`/`start` or add a volume mount at `/app`.

## Configuration

All configurable values go in `.env` (not versioned):

| Variable | Default | Note |
|---|---|---|
| `TELEGRAM_TOKEN` | — | Bot token. Required. |
| `TELEGRAM_CHAT_ID` | `0` | Chat for background notifications. Optional. |
| `OPENCODE_MODEL` | `claude-sonnet-4-5` | Model the app uses; must exist in OpenCode. |
| `TRADE_SIZE_USD` | `100` | Size per trade. |
| `PAPER_MODE` | `true` | `true` sends no real orders. |
| `FLASK_PORT` | `5002` | Dashboard port. |
| `OPENCODE_SERVER_URL` | `http://localhost:54321` | Compose overrides it with `http://opencode-server:4096`; do not set it to `localhost` when using Compose. |
| `MCP_SERVER_URL` | `http://host.docker.internal:3607/mcp` | Read only by the OpenCode container. |
| `ANTHROPIC_API_KEY` | — | Optional; if present in `.env`, it is passed to the OpenCode container. |

To trade live, add `KRAKEN_API_KEY` and `KRAKEN_SECRET` to `.env` and set `PAPER_MODE=false`.

### Model credentials

Option A, key in `.env` (Compose passes it to the OpenCode container):

```bash
ANTHROPIC_API_KEY=sk-...
```

Option B, interactive login inside the container:

```bash
docker compose exec opencode-server opencode auth login
```

For another provider, set the corresponding variable and use `OPENCODE_MODEL=provider/model`.

## MCP

- By default the MCP is assumed to run on the host: `host.docker.internal:3607`. Compose adds `host.docker.internal:host-gateway`, required on Linux.
- If the MCP is another Compose service, set `MCP_SERVER_URL=http://<service>:3607/mcp` in `.env`.
- If it is remote, use its public URL.
- Verify with `docker compose exec opencode-server opencode mcp list`: it should show `opencode-macro` as available, not `failed`.
- The app expects the name `opencode-macro` and the tool `run_macro_strategy`. If you change them, edit `entrypoint-opencode.sh` and `MCP_SERVER_NAME`/`MCP_TOOL_NAME` in `app.py`.

The OpenCode container writes `~/.config/opencode/opencode.jsonc` on every startup with:

1. Full agent permissions (`"permission": { "*": "allow" }`, opencode 1.x V1 syntax) so it can run the commands and tools the strategy needs. If you upgrade to a V2 build, replace this block with the `permissions` array.
2. The `opencode-macro` MCP pointing to `$MCP_SERVER_URL`.

It then starts `opencode serve --hostname 0.0.0.0 --port 4096`. Full permissions are a deliberate and dangerous choice: the agent can run code and modify files inside the container with its network. If that is not acceptable, replace the permissions block in `entrypoint-opencode.sh` with an allowlist of commands/tools.

## Telegram usage

- `/scan` — two-phase scan: Phase 1 asks the MCP which tickers are affected by recent news (no price data). Phase 2 downloads OHLCV and computes indicators only for those candidates, then asks the MCP again for final opportunities. Replies with a numbered list.
- `/open <n|ticker>` — opens the scan result at position `n` (1-based) or matching `ticker` immediately; no confirmation step.
- `/close <id|ticker>` — closes a trade by ID, or the single open trade for `ticker`. If several open trades match a ticker, it lists their IDs.
- `/roi [id|ticker]` — ROI for all open trades, or for one trade (current price while open, exit price when closed).
- `/status` — open trades and ROI.
- `/start` — shows this help.
- `/list` — lists Kraken tickers grouped by category (crypto spot, xStocks spot/futures, forex, commodities, indices).

Use `/close <id>` when several trades share a ticker so the target is unambiguous.

## Two-phase scan (token savings)

The previous single-pass flow downloaded OHLCV and computed indicators for **every** symbol on Kraken and injected all of them into the MCP prompt. That is the largest token cost.

The `/scan` command now runs in two phases:

1. **Phase 1 — news filter.** Refreshes the Kraken universe and asks the MCP which tickers are affected by recent news. Only the ticker list is sent (no OHLCV/indicators), so the prompt is small.
2. **Phase 2 — indicator review.** Downloads OHLCV and computes indicators (EMA50/EMA200, ROC, ATR, CMF, Bollinger bands, RSI, SMA, volatility) **only for the candidates from Phase 1**, then asks the MCP again for final trade recommendations.

Result: price data is fetched and sent to the model only for a small subset of tickers instead of the whole Kraken universe.


## Without Docker

```bash
python -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt

# Terminal 1
opencode serve --hostname 127.0.0.1 --port 4096
opencode mcp add opencode-macro --url http://localhost:3607/mcp

# Terminal 2 (with OPENCODE_SERVER_URL=http://localhost:4096 exported)
python app.py
```

Note: the default in `app.py` is `http://localhost:54321`; with Docker, Compose sets it correctly.

## Verification

```bash
curl -fsS http://localhost:4096/health
docker compose exec opencode-server opencode mcp list
docker compose exec app python -c "import urllib.request; print(urllib.request.urlopen('http://opencode-server:4096/health').status)"
```

Then send `/scan` from Telegram. If the MCP does not respond, the scan will fail with a connection error in the logs.

## Troubleshooting

- **MCP `failed`**: wrong URL, MCP stopped, wrong port, or name/tool mismatch. On Linux, `host.docker.internal` works via `extra_hosts`; if the MCP is in another container, use the service name.
- **`ECONNREFUSED` app→opencode**: the `opencode-server` service is not up or `OPENCODE_SERVER_URL` points to `localhost` instead of `http://opencode-server:4096`.
- **Telegram 401/409**: invalid or replaced token; check `.env` and restart the `app` container.
- **Model not found / missing credentials**: configure the provider or use `opencode auth login`; check the model with `docker compose exec opencode-server opencode models`.
- **Port in use**: change the mapping in `docker-compose.yml` (5002 and 4096).
- **App restarts on its own**: check `docker compose logs app`; it is usually the Telegram token or a malformed variable.
- **`trades.json` lost**: removed with the `app` container.

## Files

- `Dockerfile.app` — Python 3.11, dependencies, and `app.py`.
- `Dockerfile.opencode` — Node 20, `opencode-ai`, and the entrypoint.
- `entrypoint-opencode.sh` — registers the MCP and starts the server.
- `docker-compose.yml` — services, internal network, and variables.
- `.env.template` — configuration template.
- `app.py` — bot, dashboard, and trading logic.

## Security

- OpenCode listens on `127.0.0.1:4096`, not the public interface. The app SDK sends no password, so do not set one; if you need remote access, put an authenticating proxy in front.
- The OpenCode container agent has full permissions (see above): do not expose it with sensitive data or real credentials without restricting that block.
- `.env` and `trades.json` are in `.gitignore`.
- Use paper mode until you validate the strategy.