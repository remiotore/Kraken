FROM node:20-slim

RUN npm install -g opencode-ai@1

COPY entrypoint-opencode.sh /usr/local/bin/entrypoint-opencode.sh
RUN chmod +x /usr/local/bin/entrypoint-opencode.sh

ENV MCP_SERVER_URL=http://host.docker.internal:3607/mcp

EXPOSE 4096

ENTRYPOINT ["entrypoint-opencode.sh"]