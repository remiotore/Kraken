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

## Three-phase scan (token savings + deterministic execution)

The previous single-pass flow downloaded OHLCV and computed indicators for **every** symbol on Kraken and injected all of them into the MCP prompt. That is the largest token cost.

The `/scan` command now runs in three phases:

1. **Phase 1 — news filter.** Refreshes the Kraken universe and asks the MCP which tickers are affected by recent news. Only the ticker list is sent (no OHLCV/indicators), so the prompt is small. Candidates are then filtered to those that resolve on a live Kraken market (existence + venue). News decay (last 24h) and liquidity/volume-24h filters are applied here.
2. **Phase 2 — score & rank.** Downloads OHLCV only for the macro (`1d`) and timing (`1h`) timeframes of the candidates, computes the orthogonal base set (**EMA50/EMA200, RSI14, ATR14, volume**), calculates a composite score, ranks and keeps the top-N. A single MCP call is made with those indicators as **diagnosis only** (never a trade signal).
3. **Phase 3 — deterministic execution.** A rule (score ≥ threshold + liquidity) decides whether to surface the opportunity. No MCP call is made here.

Result: price data is fetched and sent to the model only for a small top-N subset instead of the whole Kraken universe, and the MCP never places trades.

## Telegram commands

- `/scan` — three-phase scan: Phase 1 asks the MCP which tickers are affected by recent news (no price data). Phase 2 downloads macro+timing OHLCV only for those candidates, computes an orthogonal score (EMA50/EMA200, RSI14, ATR14, volume), ranks and keeps the top-N, then validates with one MCP call using indicators as diagnosis only. Phase 3 applies a deterministic score-threshold + liquidity rule. Replies with a numbered list.
- `/open <n|ticker>` — opens the scan result at position `n` (1-based) or matching `ticker` immediately; no confirmation step.
- `/close <id|ticker>` — closes a trade by ID, or the single open trade for `ticker`. If several open trades match a ticker, it lists their IDs.
- `/roi [id|ticker]` — ROI for all open trades, or for one trade (current price while open, exit price when closed).
- `/status` — open trades and ROI.
- `/help` — lists all available Telegram commands.
- `/list` — lists Kraken tickers grouped by category (crypto spot, xStocks spot/futures, forex, commodities, indices).

Use `/close <id>` when several trades share a ticker so the target is unambiguous.

## Web UI

The Flask dashboard at http://localhost:5002 shows open trades and their ROI. It is served by the `app` container on port 5002.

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
| `SCORE_THRESHOLD` | `60` | Minimum composite score (0-100) to surface an opportunity (Phase 3). |
| `TOP_N` | `5` | Maximum candidates passed to the MCP and evaluated per scan. |

To trade live, add `KRAKEN_API_KEY` and `KRAKEN_SECRET` to `.env` and set `PAPER_MODE=false`.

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
