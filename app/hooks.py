"""6 个 /hook/* 端点。Claude Code 触发时自动调用。

行为约束：
- 全部 best-effort，超时 < 3s
- 失败也返回 200（hook 脚本 curl 失败时本就静默，但中间件层面也保证不抛 5xx）
- session-start / pre-compact 在响应体里返回 inject_text，hook 脚本会 echo 到 stdout
  让 Claude 把它注入到当前对话上下文
"""
from __future__ import annotations
import logging
from typing import Any

from fastapi import APIRouter, Request

from app import db
from app.errors import ok, degraded
from app.upstream import mcp_call, OpenvikingUnavailable


log = logging.getLogger("viking-mw.hooks")
router = APIRouter()


async def _read_json(request: Request) -> dict:
    try:
        return await request.json()
    except Exception:
        return {}


def _session_id(data: dict) -> str:
    return data.get("session_id") or data.get("sessionId") or "unknown"


def _cwd(data: dict) -> str | None:
    return data.get("cwd") or data.get("project")


# ---------- session-start ----------

@router.post("/hook/session-start")
async def hook_session_start(request: Request):
    data = await _read_json(request)
    session_id = _session_id(data)
    await db.upsert_session(session_id, cwd=_cwd(data))

    # 拉历史注入：调 openviking search 用一个通用 query
    inject_text = ""
    try:
        # 拉最近的"用户偏好"和"未完成事项"两类记忆
        result = await mcp_call("search", {"query": "user preference", "limit": 5})
        for block in result.get("content", []):
            if block.get("type") == "text":
                inject_text = block.get("text", "")
                break
    except OpenvikingUnavailable as e:
        log.info("session-start: openviking unavailable, no inject: %s", e)
        inject_text = (
            "[viking-mw 提示] openviking 当前不可达，本次会话开始无历史注入。"
            "继续工作，必要时告知用户。"
        )

    return ok(inject_text=inject_text, session_id=session_id)


# ---------- prompt-submit ----------

@router.post("/hook/prompt-submit")
async def hook_prompt_submit(request: Request):
    data = await _read_json(request)
    session_id = _session_id(data)
    prompt = data.get("prompt", "")
    if not prompt:
        return ok(skipped=True, reason="empty prompt")
    await db.upsert_session(session_id, cwd=_cwd(data))
    event_id = await db.insert_event(
        session_id=session_id,
        source="hook",
        kind="prompt",
        weight="raw",
        payload={"prompt": prompt[:8000]},
    )
    return ok(event_id=event_id)


# ---------- post-tool-use ----------

def _truncate(value: Any, limit: int = 8000) -> Any:
    if isinstance(value, str):
        return value[:limit] + ("…[truncated]" if len(value) > limit else "")
    if isinstance(value, (dict, list)):
        s = str(value)
        if len(s) > limit:
            return s[:limit] + "…[truncated]"
    return value


@router.post("/hook/post-tool-use")
async def hook_post_tool_use(request: Request):
    data = await _read_json(request)
    session_id = _session_id(data)
    tool_name = data.get("tool_name", "")
    if not tool_name:
        return ok(skipped=True, reason="no tool_name")
    payload = {
        "tool_name": tool_name,
        "tool_input": _truncate(data.get("tool_input", {})),
        "tool_output": _truncate(data.get("tool_response") or data.get("tool_output", "")),
    }
    event_id = await db.insert_event(
        session_id=session_id,
        source="hook",
        kind="tool_use",
        weight="raw",
        payload=payload,
    )
    return ok(event_id=event_id)


# ---------- stop ----------

@router.post("/hook/stop")
async def hook_stop(request: Request):
    data = await _read_json(request)
    session_id = _session_id(data)
    await db.upsert_session(session_id, ended=True)
    # 触发该 session 的批处理（异步，不等待）
    from app.refiner import schedule_session_flush
    await schedule_session_flush(session_id)
    return ok(session_id=session_id, scheduled_flush=True)


# ---------- session-end ----------

@router.post("/hook/session-end")
async def hook_session_end(request: Request):
    data = await _read_json(request)
    session_id = _session_id(data)
    await db.upsert_session(session_id, ended=True)
    from app.refiner import schedule_session_flush
    await schedule_session_flush(session_id)
    return ok(session_id=session_id)


# ---------- pre-compact ----------

@router.post("/hook/pre-compact")
async def hook_pre_compact(request: Request):
    """压缩前注入相关 memory，让模型在压缩后还能记住关键事实。"""
    data = await _read_json(request)
    session_id = _session_id(data)
    inject_text = ""
    try:
        # 拉关键决策类记忆
        result = await mcp_call("search", {"query": "decision configuration setup", "limit": 8})
        for block in result.get("content", []):
            if block.get("type") == "text":
                inject_text = block.get("text", "")
                break
    except OpenvikingUnavailable as e:
        log.info("pre-compact: openviking unavailable: %s", e)
    return ok(inject_text=inject_text, session_id=session_id)
