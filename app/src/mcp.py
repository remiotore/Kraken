"""OpenCode/Kilo MCP client.

Autocontenido: solo importa de config y libs externas.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Optional

import httpx

from app.src import config as _cfg
from app.src.config import (
    MCP_DEFAULTS,
    MCP_SERVER_NAME,
    MCP_SERVERS,
    MCP_TIMEOUT_SECONDS,
    logger,
)

try:  # opencode_agent_sdk es opcional en entornos de test
    from opencode_agent_sdk import SDKClient, AgentOptions
except Exception:  # pragma: no cover - permite importar sin el SDK instalado
    SDKClient = None  # type: ignore[assignment]
    AgentOptions = None  # type: ignore[assignment]


class OpenCodeMCP:
    def __init__(self):
        self._client: Optional[Any] = None

    async def _ensure_client(self) -> Any:
        if self._client is None:
            if SDKClient is None or AgentOptions is None:
                raise RuntimeError("opencode_agent_sdk no está instalado")
            server = _cfg.MCP_SERVERS[_cfg.MCP_ACTIVE]
            options = AgentOptions(
                model=server["model"],
                server_url=server["url"],
                mcp_servers={MCP_SERVER_NAME: {"enabled": True}},
                allowed_tools=[f"mcp__{MCP_SERVER_NAME}__{'run_macro_strategy'}"],
            )
            self._client = SDKClient(options=options)
            await self._client.connect()
        return self._client

    def switch(self, name: str) -> bool:
        if name not in _cfg.MCP_SERVERS:
            return False
        _cfg.MCP_ACTIVE = name
        self._client = None
        return True

    async def _collect(self, client: Any) -> str:
        chunks: List[str] = []
        async for msg in client.receive_response():
            if hasattr(msg, "content"):
                for block in msg.content:
                    if hasattr(block, "text"):
                        chunks.append(block.text)
        return "".join(chunks)

    async def _run(self, prompt: str) -> str:
        last_error = None
        preview = prompt if len(prompt) <= 4000 else prompt[:4000] + "…"
        logger.info("MCP request payload (%d chars): %s", len(prompt), preview)
        for attempt in range(2):
            try:
                client = await self._ensure_client()
                await asyncio.wait_for(client.query(prompt), timeout=MCP_TIMEOUT_SECONDS)
                return await asyncio.wait_for(self._collect(client), timeout=MCP_TIMEOUT_SECONDS)
            except (httpx.ConnectError, asyncio.TimeoutError) as e:
                last_error = e
                logger.warning("MCP call attempt %d failed: %s", attempt + 1, type(e).__name__)
                # The keep-alive connection to the OpenCode server went stale
                # (for example after a long market-data download). Drop the
                # cached client and retry once on a fresh connection.
                self._client = None
        if last_error:
            raise RuntimeError(f"MCP call failed after 2 attempts: {type(last_error).__name__}")
        raise RuntimeError("MCP call failed")

    async def run_macro_prompt(self, prompt: str) -> str:
        return await self._run(prompt)

    async def ask_condition(self, condition: str) -> bool:
        prompt = ("Based on the latest news, reply ONLY with 'YES' or 'NO' "
                  f"to the following condition: {condition}")
        text = (await self._run(prompt)).strip().upper()
        return text.startswith("YES") or text.startswith("SI")
