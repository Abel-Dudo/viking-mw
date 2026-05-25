"""全局错误处理。viking-mw 永远返回 200 + 明确的 status 字段，
故障对 Claude 透明、不阻塞。"""
from __future__ import annotations
import logging
import traceback

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse


log = logging.getLogger("viking-mw.errors")


def degraded(reason: str, hint_for_claude: str = "", **extra) -> dict:
    """构造 degraded 响应体。"""
    return {
        "status": "degraded",
        "reason": reason,
        "hint_for_claude": hint_for_claude or reason,
        **extra,
    }


def ok(**extra) -> dict:
    return {"status": "ok", **extra}


def install(app: FastAPI) -> None:
    @app.exception_handler(Exception)
    async def catch_all(request: Request, exc: Exception):
        tb = traceback.format_exc()
        log.error("unhandled exception at %s: %s\n%s", request.url.path, exc, tb)
        return JSONResponse(
            status_code=200,
            content=degraded(
                reason=f"viking-mw internal error: {type(exc).__name__}",
                hint_for_claude="viking-mw 内部异常，本次请求未生效；建议告知用户后继续工作",
            ),
        )
