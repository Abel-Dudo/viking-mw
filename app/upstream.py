"""openviking 上游封装。
- mcp_call(): 用 streamable HTTP 协议调 openviking 的 9 个 MCP 工具
- rest_*(): REST API（备用，主要给 search/store 使用）
所有调用 timeout 5s，失败抛 OpenvikingUnavailable，由上层降级。
"""
from __future__ import annotations
import json
import logging
from typing import Any

import httpx

from app.config import SETTINGS


log = logging.getLogger("viking-mw.upstream")


class OpenvikingUnavailable(Exception):
    """openviking 调不通时抛出。上层应返回 degraded 响应。"""


def _headers() -> dict[str, str]:
    return {
        "X-API-Key": SETTINGS.openviking_api_key,
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }


async def health() -> dict:
    async with httpx.AsyncClient(timeout=3.0) as client:
        try:
            r = await client.get(f"{SETTINGS.openviking_url}/health")
            r.raise_for_status()
            return r.json()
        except (httpx.HTTPError, ValueError) as e:
            raise OpenvikingUnavailable(f"health: {e}") from e


# ---------- MCP streamable HTTP transport ----------

async def _mcp_initialize(client: httpx.AsyncClient) -> str:
    """握手得到 Mcp-Session-Id。"""
    r = await client.post(
        f"{SETTINGS.openviking_url}/mcp",
        headers=_headers(),
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "viking-mw", "version": "0.1"},
            },
        },
    )
    r.raise_for_status()
    sid = r.headers.get("mcp-session-id")
    if not sid:
        raise OpenvikingUnavailable("openviking did not return Mcp-Session-Id")
    # initialized notification
    await client.post(
        f"{SETTINGS.openviking_url}/mcp",
        headers={**_headers(), "Mcp-Session-Id": sid},
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
    )
    return sid


def _parse_sse_or_json(text: str) -> dict:
    """openviking 返回可能是 JSON 也可能是 SSE 格式 'event: message\\ndata: {...}'"""
    text = text.strip()
    if text.startswith("event:") or text.startswith("data:"):
        for line in text.splitlines():
            if line.startswith("data:"):
                return json.loads(line[5:].strip())
    return json.loads(text)


async def mcp_tools_list() -> list[dict]:
    """返回 openviking 的 9 个工具的完整定义。"""
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            sid = await _mcp_initialize(client)
            r = await client.post(
                f"{SETTINGS.openviking_url}/mcp",
                headers={**_headers(), "Mcp-Session-Id": sid},
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            )
            r.raise_for_status()
            data = _parse_sse_or_json(r.text)
            return data.get("result", {}).get("tools", [])
    except (httpx.HTTPError, ValueError, KeyError) as e:
        raise OpenvikingUnavailable(f"tools/list: {e}") from e


async def mcp_call(tool: str, arguments: dict) -> dict:
    """调用某个 MCP 工具，返回 result（不是整个 jsonrpc 包）。"""
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            sid = await _mcp_initialize(client)
            r = await client.post(
                f"{SETTINGS.openviking_url}/mcp",
                headers={**_headers(), "Mcp-Session-Id": sid},
                json={
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": tool, "arguments": arguments},
                },
            )
            r.raise_for_status()
            data = _parse_sse_or_json(r.text)
            if "error" in data:
                raise OpenvikingUnavailable(f"tool error: {data['error']}")
            return data.get("result", {})
    except (httpx.HTTPError, ValueError, KeyError) as e:
        raise OpenvikingUnavailable(f"tools/call {tool}: {e}") from e


# ---------- 直接 MCP 转发整个 jsonrpc 请求（最透明） ----------

async def mcp_proxy_raw(body: bytes, headers_in: dict[str, str]) -> tuple[int, bytes, dict[str, str]]:
    """
    完整透传一次 MCP HTTP 请求到 openviking。
    透传的 header：Content-Type, Accept, Mcp-Session-Id（如有）
    强制覆盖：X-API-Key（用 viking-mw 自己的）
    返回 (status_code, body_bytes, response_headers_dict)。
    """
    # 收集需要透传的请求头
    fwd_headers = {
        "X-API-Key": SETTINGS.openviking_api_key,
        "Content-Type": headers_in.get("content-type", "application/json"),
        "Accept": headers_in.get("accept", "application/json, text/event-stream"),
    }
    sid = headers_in.get("mcp-session-id")
    if sid:
        fwd_headers["Mcp-Session-Id"] = sid

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            r = await client.post(
                f"{SETTINGS.openviking_url}/mcp",
                headers=fwd_headers,
                content=body,
            )
            # 把 openviking 的关键响应头透传回去（特别是 Mcp-Session-Id）
            resp_headers = {}
            for k in ("content-type", "mcp-session-id"):
                if k in r.headers:
                    resp_headers[k] = r.headers[k]
            return r.status_code, r.content, resp_headers
    except httpx.HTTPError as e:
        log.warning("mcp_proxy_raw failed: %s", e)
        raise OpenvikingUnavailable(f"upstream: {e}") from e
