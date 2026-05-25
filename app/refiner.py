"""异步批处理：定期/按需把 events 缓存里的素材交给 cli-proxy-api（claude opus）
提炼，逐条调 openviking store 落盘。

触发条件（OR）：
- 每 BATCH_INTERVAL_SEC 秒周期性
- 收到 Stop hook 立即触发该 session
- 单 session 累积 events ≥ BATCH_THRESHOLD（开机时检测，未实现实时计数）

并发：全局 asyncio.Lock 保证最多 1 个 refiner 任务运行。
"""
from __future__ import annotations
import asyncio
import json
import logging
import time

import httpx

from app import db
from app.config import SETTINGS
from app.upstream import mcp_call, OpenvikingUnavailable


log = logging.getLogger("viking-mw.refiner")

_lock = asyncio.Lock()
_pending_sessions: set[str] = set()


REFINE_PROMPT = """你是记忆精炼助手。输入是一批用户和 AI 的原始事件（用户消息、工具调用、明确的 store 请求）。

任务：从中挑出值得长期记忆的事实/决策/偏好/重要状态。

判断标准：
- 保留：明确的用户偏好、配置决策、工具/系统状态、未完成任务、关键学到的知识、显式 store 请求
- 排除：闲聊、重复的同类信息、临时调试、错误尝试、单次问答（除非有重要事实）、噪声、空白

如果整批都不值得记，返回空数组 []。

输出严格 JSON 数组（不要 markdown 代码块、不要解释），格式：
[
  {
    "title": "短标题（≤50 字符）",
    "abstract": "一句话摘要（≤120 字符）",
    "content": "完整 markdown 内容，包含必要细节",
    "source_event_ids": [12, 15]
  }
]

如果一个事件被升格为 memory，把它的 id 放进 source_event_ids。
多个事件可以合并为一条 memory。
显式 store（weight=explicit）权重最高，几乎一定保留。
raw 类事件作为补充上下文，可以聚合。"""


def _format_events(events: list[dict]) -> str:
    """事件列表渲染成 prompt 可读的形式。"""
    lines = []
    for ev in events:
        eid = ev["id"]
        kind = ev["kind"]
        weight = ev["weight"]
        ts = ev["created_at"]
        payload = ev["payload"]
        ts_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))
        lines.append(f"--- event#{eid} [{kind}/{weight}] {ts_str} ---")
        if kind == "store":
            for m in payload.get("messages", []):
                lines.append(f"  {m.get('role','?')}: {m.get('content','')}")
        elif kind == "prompt":
            lines.append(f"  user: {payload.get('prompt','')}")
        elif kind == "tool_use":
            lines.append(f"  tool: {payload.get('tool_name','?')}")
            ti = payload.get("tool_input", {})
            to = payload.get("tool_output", "")
            lines.append(f"  input: {ti}")
            lines.append(f"  output: {to}")
        else:
            lines.append(f"  {payload}")
    return "\n".join(lines)


async def _call_refiner_llm(events_text: str) -> list[dict]:
    """调 cli-proxy-api 的 /v1/messages，让 claude opus 输出 JSON。"""
    headers = {
        "x-api-key": SETTINGS.refiner_api_key,
        "anthropic-version": "2023-06-01",
        "Content-Type": "application/json",
    }
    body = {
        "model": SETTINGS.refiner_model,
        "max_tokens": 4096,
        "system": REFINE_PROMPT,
        "messages": [
            {"role": "user", "content": f"原始事件：\n\n{events_text}"}
        ],
    }
    async with httpx.AsyncClient(timeout=120.0) as client:
        r = await client.post(
            f"{SETTINGS.refiner_backend}/v1/messages",
            headers=headers,
            json=body,
        )
        r.raise_for_status()
        data = r.json()
        # 取 content[0].text
        text = ""
        for block in data.get("content", []):
            if block.get("type") == "text":
                text = block.get("text", "")
                break
        if not text:
            return []
        # 容错：去 markdown 代码块
        text = text.strip()
        if text.startswith("```"):
            # 去掉 ```json...``` 包围
            lines = text.splitlines()
            text = "\n".join(lines[1:-1] if lines[-1].strip() == "```" else lines[1:])
        try:
            parsed = json.loads(text)
            if isinstance(parsed, list):
                return parsed
            return []
        except json.JSONDecodeError as e:
            log.warning("refiner LLM did not return valid JSON: %s\nraw: %.500s", e, text)
            return []


async def _persist_to_openviking(memory: dict) -> str | None:
    """把一条精炼出来的 memory 写到 openviking。返回 viking_uri 或 None。"""
    title = memory.get("title", "untitled")
    content = memory.get("content", "")
    # 用 store MCP 工具，role=assistant 表示这是助手梳理的记忆
    try:
        result = await mcp_call("store", {
            "messages": [
                {"role": "user", "content": f"请记住：{title}"},
                {"role": "assistant", "content": content},
            ]
        })
        # openviking 的 store 返回 text 形式，没有明确 uri；这里用 title 作为标识
        return f"viking://refined/{title[:50]}"
    except OpenvikingUnavailable as e:
        log.warning("persist failed for memory %s: %s", title, e)
        return None


async def _refine_batch(session_id: str | None) -> dict:
    """处理一批 unrefined 事件。返回统计。"""
    events = await db.fetch_unrefined(session_id, limit=SETTINGS.batch_max_per_run)
    if not events:
        return {"events": 0, "memories": 0, "skipped": True}

    log.info("refiner: processing %d events for session=%s", len(events), session_id)

    # 调 LLM 提炼
    try:
        memories = await _call_refiner_llm(_format_events(events))
    except httpx.HTTPError as e:
        log.error("refiner LLM call failed: %s", e)
        return {"events": len(events), "memories": 0, "error": f"llm: {e}"}

    log.info("refiner: LLM returned %d memories", len(memories))

    # 落盘到 openviking
    persisted_count = 0
    used_event_ids: set[int] = set()
    failed_persist = False
    for mem in memories:
        uri = await _persist_to_openviking(mem)
        if uri is None:
            failed_persist = True
            continue
        ids = mem.get("source_event_ids", [])
        if not isinstance(ids, list):
            ids = []
        ids = [i for i in ids if isinstance(i, int)]
        await db.insert_refined(
            session_id=session_id,
            source_event_ids=ids,
            viking_uri=uri,
            title=mem.get("title", "")[:200],
            abstract=mem.get("abstract", "")[:500],
        )
        persisted_count += 1
        used_event_ids.update(ids)

    # 标记 events 状态
    all_event_ids = [ev["id"] for ev in events]
    if not failed_persist:
        kept = list(used_event_ids)
        dropped = [i for i in all_event_ids if i not in used_event_ids]
        await db.mark_refined(kept, "kept")
        await db.mark_refined(dropped, "dropped")
    else:
        log.warning("refiner: some persists failed, will retry next round")

    return {
        "events": len(events),
        "memories": len(memories),
        "persisted": persisted_count,
        "failed_persist": failed_persist,
    }


async def schedule_session_flush(session_id: str) -> None:
    """Stop/SessionEnd hook 调用：标记此 session 需要立即处理。"""
    _pending_sessions.add(session_id)
    # 立即触发一次 refiner（不等周期）
    asyncio.create_task(_refine_one_pending())


async def _refine_one_pending() -> None:
    """从 _pending_sessions 取一个出来处理。"""
    if not _pending_sessions:
        return
    session_id = _pending_sessions.pop()
    if _lock.locked():
        # 已在跑，重新放回队列等下次
        _pending_sessions.add(session_id)
        return
    async with _lock:
        try:
            await _refine_batch(session_id)
        except Exception as e:
            log.exception("flush_session %s failed: %s", session_id, e)


async def manual_flush(session_id: str | None = None) -> dict:
    """运维端点 /flush 调用。"""
    async with _lock:
        return await _refine_batch(session_id)


async def periodic_loop() -> None:
    """启动时跑这个 task，定期处理所有未处理 events。"""
    while True:
        try:
            await asyncio.sleep(SETTINGS.batch_interval_sec)
            async with _lock:
                await _refine_batch(None)
            # 顺便清理过期 events
            removed = await db.cleanup_old_events(SETTINGS.event_retention_days)
            if removed:
                log.info("cleaned %d old refined events", removed)
        except Exception as e:
            log.exception("periodic_loop iteration failed: %s", e)
