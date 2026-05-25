#!/bin/bash
# viking-mw hook: 通用调度器
# 用法: viking-hook.sh <event-name>
# 行为:
#   1. 读 stdin 的 JSON payload (Claude Code hook 格式)
#   2. POST 到 viking-mw 对应端点
#   3. 把响应 .inject_text 字段输出到 stdout (注入对话上下文)
#   4. 任何失败都 exit 0,不阻塞 claude
#
# 设计取舍:
#   - 短超时 (注入类 1.5s, 写入类 3s) — viking-mw 应该快,慢就放弃
#   - jq 用得少,容错足 — 即使没 jq 也能 inject 空字符串退出
#   - stderr 走 /dev/null — hook 失败时不污染 claude 终端

set -u
EVENT="${1:-unknown}"
ENDPOINT="http://127.0.0.1:9180/hook/${EVENT}"

# 注入类 hook 给上下文返回 stdout,允许 1.5s
# 写入类 hook 不需要返回,允许 3s
case "$EVENT" in
  session-start|pre-compact)
    TIMEOUT=2
    INJECT=1
    ;;
  *)
    TIMEOUT=3
    INJECT=0
    ;;
esac

# 读 stdin 全部内容
PAYLOAD="$(cat 2>/dev/null || true)"
[ -z "$PAYLOAD" ] && PAYLOAD='{}'

# POST 到 viking-mw,失败静默
RESP="$(curl -sS --max-time "$TIMEOUT" \
  -X POST "$ENDPOINT" \
  -H 'Content-Type: application/json' \
  --data-binary "$PAYLOAD" 2>/dev/null || true)"

# 注入类 hook 把 inject_text 输出到 stdout
if [ "$INJECT" = "1" ] && [ -n "$RESP" ]; then
  # 优先用 python (一定有,不假设 jq)
  if command -v python3 >/dev/null 2>&1; then
    python3 -c "
import sys, json
try:
    d = json.loads('''$RESP''')
    text = d.get('inject_text', '') or ''
    if text:
        sys.stdout.write(text)
except Exception:
    pass
" 2>/dev/null || true
  fi
fi

exit 0
