FROM node:20-slim

RUN npm install -g opencode-ai@1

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

COPY servers/opencode/entrypoint.sh /usr/local/bin/entrypoint-opencode.sh
RUN chmod +x /usr/local/bin/entrypoint-opencode.sh

ENV MCP_SERVER_URL=http://host.docker.internal:3607/mcp

EXPOSE 4096

ENTRYPOINT ["entrypoint-opencode.sh"]