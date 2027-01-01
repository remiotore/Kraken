# Kraken

Telegram bot + Flask dashboard that scans Kraken markets and executes trades. An LLM agent (OpenCode or Kilo server) provides macro/strategy input; execution is deterministic.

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
- `/model` — list free models per server
- `/model <n>` — select model n (switches to its server too)
- `/mcp [opencode|kilo]` — switch server (uses that server's default model)
- `/scan`, `/open <ticker>`, `/close <id|ticker>`, `/roi [x]`, `/status`, `/list`

Default server is `kilo`. `/model` uses the free models from:
`https://opencode.ai/inference/v1/models` and `https://ai-gateway.kilo.ai/api/v1/models`.

## Services

| Service | Port | Role |
|---|---|---|
| `app` | 5002 | Telegram bot + dashboard |
| `opencode-server` | 4096 | OpenCode server |
| `kilo-server` | 4097 | Kilo server |

Both servers connect to the MCP at `$MCP_SERVER_URL` (default `http://host.docker.internal:3607/mcp`) and expose `run_macro_strategy`. The MCP must be running separately.

## Files

- `app/` — bot code (`app.py`), Dockerfile, requirements, tests
- `servers/opencode/` — OpenCode server Dockerfile + entrypoint
- `servers/kilo/` — Kilo server Dockerfile + entrypoint
- `docker-compose.yml` — services

## Main env vars

`OPENCODE_MODEL`, `KILO_MODEL` (default model per server), `OPENCODE_SERVER_URL`, `KILO_SERVER_URL`, `MCP_SERVER_URL`, `TRADE_SIZE_USD`, `PAPER_MODE`.

## Tests

```sh
cd app && python -m unittest discover -s tests
```