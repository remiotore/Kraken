#!/bin/sh
set -eu

CONFIG_DIR=/root/.config/opencode
mkdir -p "$CONFIG_DIR"

cat > "$CONFIG_DIR/opencode.jsonc" <<EOF
{
  "\$schema": "https://opencode.ai/config.json",
  "permission": {
    "*": "allow"
  },
  "mcp": {
    "opencode-macro": {
      "type": "remote",
      "url": "${MCP_SERVER_URL}"
    }
  }
}
EOF

exec opencode serve --hostname 0.0.0.0 --port 4096