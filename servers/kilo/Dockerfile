FROM node:20-slim

RUN apt-get update && apt-get install -y curl && rm -rf /var/lib/apt/lists/*

RUN curl -fsSL https://kilo.ai/cli/install | bash \
    && ln -sf /root/.kilo/bin/kilo /usr/local/bin/kilo

# Plugins para reducir consumo de tokens (algunos pueden no existir en npm;
# no romper el build si falta alguno).
RUN npm install -g \
    @dietrichgebert/ponytail \
    context-mode \
    opencode-fast-apply \
    opencode-snip@latest \
    envsitter-guard@latest \
    @codemem/opencode-plugin \
    @slkiser/opencode-quota \
    opencode-review \
    || true

COPY servers/kilo/entrypoint.sh /usr/local/bin/entrypoint-kilo.sh
RUN chmod +x /usr/local/bin/entrypoint-kilo.sh

ENV MCP_SERVER_URL=http://host.docker.internal:3607/mcp

EXPOSE 4097

ENTRYPOINT ["entrypoint-kilo.sh"]