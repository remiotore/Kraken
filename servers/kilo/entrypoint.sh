#!/bin/sh
set -eu

CONFIG_DIR=/root/.config/kilo
mkdir -p "$CONFIG_DIR"

cat > "$CONFIG_DIR/kilo.jsonc" <<EOF
{
  "\$schema": "https://app.kilo.ai/config.json",
  "permission": {
    "*": "allow"
  },
  "plugin": [
    "@dietrichgebert/ponytail",
    "context-mode",
    "opencode-fast-apply",
    "opencode-snip@latest",
    "envsitter-guard@latest",
    "@codemem/opencode-plugin",
    "@slkiser/opencode-quota",
    "opencode-review"
  ],
  "mcp": {
    "opencode-macro": {
      "type": "remote",
      "url": "${MCP_SERVER_URL}"
    }
  }
}
EOF

exec kilo serve --hostname 0.0.0.0 --port 4097