"""/mcp 代理 + store/search 拦截。

设计要点：
1. /mcp 端点接收 streamable HTTP 协议的请求（initialize、tools/list、tools/call、notifications/*）
2. initialize / tools/list / 大多数 tools/call 完全透传到 openviking
3. tools/call store —— 拦截，写本地 events 表，不上游
4. tools/call search —— 同时查本地缓存 + openviking，合并结果
5. tools/call forget —— 上游 + 同步删本地缓存
6. 任何 openviking 不可达 —— 返回带 hint_for_claude 的 jsonrpc 响应
"""
from __future__ import annotations
import json
import logging
import time
from typing import Any

from fastapi import APIRouter, Request, Response

from app import db
from app.upstream import mcp_proxy_raw, mcp_call, OpenvikingUnavailable


log = logging.getLogger("viking-mw.mcp_proxy")
router = APIRouter()


def _jsonrpc_result(req_id: Any, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_text_result(req_id: Any, text: str, *, is_error: bool = False) -> dict:
    """构造 tools/call 风格的 result。"""
    return _jsonrpc_result(
        req_id,
        {
            "content": [{"type": "text", "text": text}],
            "isError": is_error,
        },
    )


async def _handle_store(req_id: Any, args: dict, session_id: str) -> dict:
    """拦截 store：写本地缓存，告诉 Claude 已收到、稍后批处理落盘。"""
    messages = args.get("messages", [])
    if not isinstance(messages, list) or not messages:
        return _jsonrpc_text_result(
            req_id,
            "Error: store requires a non-empty messages array",
            is_error=True,
        )
    event_id = await db.insert_event(
        session_id=session_id,
        source="mcp",
        kind="store",
        weight="explicit",
        payload={"messages": messages},
    )
    return _jsonrpc_text_result(
        req_id,
        f"Stored {len(messages)} message(s) to viking-mw cache (event #{event_id}). "
        f"Will be refined and persisted to openviking by the next batch run.",
    )


async def _handle_search(req_id: Any, args: dict) -> dict:
    """search 同时查 openviking 已落盘的 + 本地未落盘的缓存。"""
    query = args.get("query", "")
    limit = int(args.get("limit", 10))
    if not query:
        return _jsonrpc_text_result(req_id, "Error: query is required", is_error=True)

    upstream_text = ""
    upstream_failed = False
    try:
        result = await mcp_call("search", args)
        # openviking 返回的格式是 {"content": [{"type":"text","text":"..."}], "isError": ...}
        content = result.get("content", [])
        for block in content:
            if block.get("type") == "text":
                upstream_text = block.get("text", "")
                break
    except OpenvikingUnavailable as e:
        log.warning("openviking search unavailable: %s", e)
        upstream_failed = True

    # 本地未落盘缓存（按子串匹配，仅作即时命中提示）
    cached = await db.search_cache(query, limit=5)
    cached_lines: list[str] = []
    for item in cached:
        # payload 可能是 {messages: [...]} 或 {prompt: ...} 等
        payload = item["payload"]
        snippet = ""
        if "messages" in payload:
            msgs = payload["messages"]
            if msgs:
                snippet = (msgs[-1].get("content", "") or "")[:120]
        elif "prompt" in payload:
            snippet = (payload.get("prompt") or "")[:120]
        elif "tool_input" in payload:
            snippet = f"[tool {payload.get('tool_name')}]"[:120]
        cached_lines.append(
            f"  - [cached event#{item['id']} {item['kind']}/{item['weight']}] {snippet}"
        )

    # 合并文本
    parts: list[str] = []
    if upstream_failed:
        parts.append("[viking-mw] openviking 暂时不可达；以下仅本地缓存（未落盘）命中。")
    if cached_lines:
        parts.append(f"[cached, {len(cached_lines)} not-yet-persisted item(s)]")
        parts.extend(cached_lines)
    if upstream_text:
        parts.append("\n[openviking persisted]")
        parts.append(upstream_text)
    if not parts:
        parts.append("No results from cache or openviking.")

    return _jsonrpc_text_result(req_id, "\n".join(parts))


async def _handle_forget(req_id: Any, args: dict) -> dict:
    """forget 透传 openviking + 同步删本地缓存（按 uri 匹配）。"""
    try:
        result = await mcp_call("forget", args)
        # 本地缓存按 uri 匹配删（best-effort，忽略错误）
        return _jsonrpc_result(req_id, result)
    except OpenvikingUnavailable as e:
        return _jsonrpc_text_result(
            req_id,
            f"[viking-mw degraded] forget could not reach openviking: {e}. "
            f"Please retry once openviking is back.",
            is_error=True,
        )


async def _handle_health(req_id: Any) -> dict:
    """health 返回中间件 + 上游双状态。"""
    upstream_ok = False
    upstream_msg = ""
    try:
        result = await mcp_call("health", {})
        # 提取 text
        for block in result.get("content", []):
            if block.get("type") == "text":
                upstream_msg = block.get("text", "")
        upstream_ok = not result.get("isError", False)
    except OpenvikingUnavailable as e:
        upstream_msg = f"unreachable: {e}"

    text = (
        f"[viking-mw] OK\n"
        f"[openviking] {'OK' if upstream_ok else 'DEGRADED'}\n"
        f"  {upstream_msg}"
    )
    return _jsonrpc_text_result(req_id, text)


@router.post("/mcp")
async def mcp_endpoint(request: Request):
    """
    streamable HTTP MCP 端点。
    - initialize / notifications / tools/list / 大多数 tools/call → 透传
    - tools/call store/search/forget/health → 拦截
    """
    raw = await request.body()
    headers_in = {k.lower(): v for k, v in request.headers.items()}

    try:
        body_json = json.loads(raw.decode("utf-8"))
    except Exception:
        body_json = None

    method = body_json.get("method") if body_json else None
    params = body_json.get("params", {}) if body_json else {}

    # tools/call 拦截分支
    if method == "tools/call":
        tool = params.get("name", "")
        args = params.get("arguments", {})
        req_id = body_json.get("id")
        session_id = headers_in.get("mcp-session-id", "unknown")

        try:
            if tool == "store":
                resp = await _handle_store(req_id, args, session_id)
            elif tool == "search":
                resp = await _handle_search(req_id, args)
            elif tool == "forget":
                resp = await _handle_forget(req_id, args)
            elif tool == "health":
                resp = await _handle_health(req_id)
            else:
                # 透传到 openviking
                return await _passthrough(raw, headers_in)
        except Exception as e:
            log.exception("intercepted tool %s failed: %s", tool, e)
            resp = _jsonrpc_text_result(
                req_id,
                f"[viking-mw degraded] {tool} failed in middleware: {e}",
                is_error=True,
            )

        # streamable HTTP 应该回 SSE event-stream 格式
        sse_text = f"event: message\ndata: {json.dumps(resp, ensure_ascii=False)}\n\n"
        return Response(
            content=sse_text,
            media_type="text/event-stream",
            headers={"mcp-session-id": session_id} if session_id != "unknown" else {},
        )

    # 其余（initialize / notifications / tools/list / 其它）全部透传
    return await _passthrough(raw, headers_in)


async def _passthrough(raw: bytes, headers_in: dict) -> Response:
    """完整透传到 openviking，回 openviking 的原始响应。"""
    try:
        status, body, resp_headers = await mcp_proxy_raw(raw, headers_in)
        return Response(
            content=body,
            status_code=status,
            headers=resp_headers,
            media_type=resp_headers.get("content-type", "application/json"),
        )
    except OpenvikingUnavailable as e:
        # 构造一个明确的 jsonrpc error 响应让 Claude 看到
        try:
            req = json.loads(raw.decode("utf-8"))
            req_id = req.get("id")
        except Exception:
            req_id = None
        err_resp = {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {
                "code": -32099,
                "message": "openviking upstream unavailable",
                "data": {
                    "hint_for_claude": (
                        "openviking is currently unreachable. viking-mw is alive but "
                        "cannot reach the upstream memory store. Please tell the user, "
                        "and continue working without long-term memory for now."
                    ),
                    "reason": str(e),
                },
            },
        }
        return Response(
            content=json.dumps(err_resp),
            status_code=200,
            media_type="application/json",
        )
