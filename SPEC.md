# Viking-Middleware SPEC

> 一个常驻 HTTP 中间件,对外伪装成 openviking MCP server,对内吃 Claude Code 的 hook 事件。
> 负责缓存原始素材、批量精炼、择优落盘到 openviking。
> **任何故障都不阻塞 Claude,只返回明确的"为什么没记住/没召回"。**

## 1. 名字与位置

- 项目代号: `viking-mw`
- 部署: docker compose,跟 ollama / openviking 同一个 compose 文件,加入 `openviking_net`
- 端口: `:9180`(避开 1933/8020/8317/11434/18083)
- 工作目录: `<CC_CONNECT_WORKDIR>/viking-mw/`

## 2. 对外暴露的接口

所有接口都是 HTTP,**错误模式统一**:永不抛 5xx 给 Claude,最差也返回 200 + 明确 status:

```json
{
  "status": "ok | degraded | skipped | noop",
  "reason": "...",
  "hint_for_claude": "..."
}
```

### 2.1 MCP 接口 (`POST /mcp`)

完整代理 openviking 的 9 个工具(search/store/read/list/grep/glob/forget/health/add_resource),
但对 search 和 store 行为加工:

| 工具 | 中间件介入逻辑 |
|---|---|
| `search` | 1) 同时查中间件缓存(最近 N 分钟未落盘的"热"内容)+ openviking 已落盘内容 2) 合并去重 3) 缓存里命中标记 `[cached]` |
| `store` | 标记为 `explicit`(高权重)写中间件缓存,**不立即转发** openviking,由批处理决定 |
| `read/list/grep/glob` | 透传 openviking |
| `forget` | 透传 + 中间件缓存里同步删 |
| `health` | 返回中间件 + openviking 双状态 |
| `add_resource` | 透传 |

`/mcp` 的 streamable HTTP 协议(initialize / Mcp-Session-Id)原样转发 openviking 的握手语义。

### 2.2 Hook 接收接口 (`POST /hook/<event>`)

| 路径 | 触发时机 | 行为 |
|---|---|---|
| `/hook/session-start` | SessionStart hook | 拉取最近偏好/未完成任务,**返回 markdown 给 stdout**(注入 Claude 上下文) |
| `/hook/prompt-submit` | UserPromptSubmit | 写 raw event:用户原始 prompt |
| `/hook/post-tool-use` | PostToolUse | 写 raw event:工具名/input/output(output 截断 8KB) |
| `/hook/stop` | Stop | 标记会话边界,立刻冲刷该会话的缓存 + 触发提炼 |
| `/hook/session-end` | SessionEnd | 关闭会话,最终清理 |
| `/hook/pre-compact` | PreCompact | 拉取相关 memory 注入到压缩前的上下文 |

**全部 best-effort**:超时 800ms(注入类)/ 3000ms(写入类),失败 hook 脚本静默返回 0,不影响 Claude。

### 2.3 运维接口

| 路径 | 用途 |
|---|---|
| `GET /health` | 中间件 + openviking + ollama 三家健康 |
| `GET /stats` | 缓存条数、待提炼队列、最近批处理结果 |
| `POST /flush` | 手动触发一次批处理(调试/紧急冲刷) |
| `GET /events?session=...` | 看某会话的 raw events |
| `GET /refined?since=...` | 看已落盘的精选记忆 |

## 3. 数据流

```
                       ┌──────────────────┐
   Claude MCP store ──▶│                  │── explicit ──▶┐
   Claude MCP search ──│  /mcp 路由层     │               │
   Hook prompt-submit ▶│                  │── raw ───────▶│
   Hook post-tool-use ▶│  /hook 路由层    │               │
   Hook stop ─────────▶│                  │── boundary ──▶│
                       └──────────────────┘               │
                                                          ▼
                                          ┌─────────────────────┐
                                          │  cache (SQLite)     │
                                          │   events 表          │
                                          │   sessions 表        │
                                          │   refined 表         │
                                          └─────────────────────┘
                                                  │
                                                  │ 批处理触发:
                                                  │  - 5 分钟周期
                                                  │  - Stop 即触发
                                                  │  - 数量阈值 50
                                                  ▼
                                          ┌─────────────────────┐
                                          │  refiner(异步)      │
                                          │  调 cli-proxy-api   │
                                          │  Claude opus 提炼    │
                                          └─────────────────────┘
                                                  │
                                                  │ 输出精选 memory
                                                  ▼
                                          ┌─────────────────────┐
                                          │  openviking         │
                                          │  /api/v1/.../store  │
                                          │  (走 user_key)      │
                                          └─────────────────────┘
```

## 4. 数据模型 (SQLite,单文件 `/data/cache.db`)

```sql
-- 原始事件
CREATE TABLE events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id TEXT NOT NULL,
  source TEXT NOT NULL,        -- 'mcp' | 'hook'
  kind TEXT NOT NULL,          -- 'store' | 'prompt' | 'tool_use' | 'boundary'
  weight TEXT NOT NULL,        -- 'explicit' | 'raw'
  payload JSON NOT NULL,
  created_at INTEGER NOT NULL,
  refined_at INTEGER,          -- NULL = 未处理
  refined_status TEXT          -- 'kept'|'merged'|'dropped'|NULL
);
CREATE INDEX idx_events_session ON events(session_id);
CREATE INDEX idx_events_unrefined ON events(refined_at) WHERE refined_at IS NULL;

-- 会话元数据
CREATE TABLE sessions (
  session_id TEXT PRIMARY KEY,
  cwd TEXT,
  started_at INTEGER,
  ended_at INTEGER,
  flushed_at INTEGER
);

-- 已落盘的精选记忆(写到 openviking 后的回执)
CREATE TABLE refined (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id TEXT,
  source_event_ids JSON,       -- [12, 15, 18]
  viking_uri TEXT,             -- viking://user/claude-code/memories/...
  title TEXT,
  abstract TEXT,
  created_at INTEGER
);
```

## 5. 提炼策略 (refiner 模块)

**输入**:一批未处理的 events(按 session_id 分组)

**步骤**:
1. 用 cli-proxy-api(claude opus) prompt:
   ```
   下面是用户和 AI 的若干原始事件,请挑出值得长期记忆的事实/决策/偏好。
   排除:闲聊、单次问答、临时调试、错误尝试。
   输出格式:JSON 数组 [{title, abstract, content (markdown), source_event_ids: [...]}]
   如果整批都不值得记,返回 []。
   ```
2. 拿到结构化结果后,逐条调 openviking `mcp::store`(用 messages 包装,role=assistant)
3. 写 `refined` 表 + 把对应 events 的 `refined_at`、`refined_status` 标好
4. 把没被选中的 events 标为 `dropped`(避免重复处理)

**触发条件 (OR)**:
- 每 5 分钟周期(BATCH_INTERVAL_SEC)
- 收到 Stop hook 立即触发该 session
- 单 session 累积 events ≥ 50(BATCH_THRESHOLD)

**保护**:
- 单次批最多 200 events,超出分批
- refiner 失败不删 events(下次重试)
- refiner 调用 token 数预算每 10 分钟报一次 stats
- 最多并发 1 个 refiner 任务,避免 LLM 重叠调用

## 6. 故障矩阵(关键章节)

按需求:**中间件挂了不要阻塞 Claude,只返回明确提示**。

| 失败点 | Claude 看到什么 | 后果 |
|---|---|---|
| 中间件进程死了 | `~/.claude.json` 里 mcpServers.openviking 连接失败 → MCP 列表显示 ❌ disconnected。Claude 收到 system-level error,回答时会说"openviking 当前不可用,本次回答未引用历史" | Claude 仍正常答; hook 脚本超时静默; 用户重启中间件后恢复 |
| openviking 挂了,中间件还在 | MCP 工具调用返回 `{"status":"degraded","reason":"openviking unreachable","hint_for_claude":"已记录到中间件缓存,等 openviking 恢复后会自动落盘"}` | Claude 知道并向用户说明 |
| ollama 挂了(影响 openviking embedding) | search 仍能工作(openviking BM25 fallback),但语义召回质量降 | hint 提示 Claude |
| cli-proxy-api 挂了(影响 refiner) | hook/MCP 完全正常,只是缓存堆积,stats 接口报警 | 不影响 Claude |
| SQLite 写失败(磁盘满等) | hook 返回 `{"status":"skipped","reason":"cache full"}`; MCP 透传 openviking | 用户看到提示 |
| 中间件本身 bug 抛异常 | 全局 error handler 捕获 → 返回 200 + degraded | 永不 5xx |

**Claude 端的提示渠道**:
- MCP 工具的返回 JSON 里有 `hint_for_claude` 字段,模型会自然读到
- system_prompt 里加一段:"如果工具返回 status != ok,请向用户简述并继续工作"

## 7. Hook 脚本(最小集,bash)

```bash
#!/bin/bash
# session-start.sh / prompt-submit.sh / post-tool-use.sh / stop.sh / session-end.sh / pre-compact.sh
# 仅 ENDPOINT 不同,其它全一样
ENDPOINT="${1:-session-start}"
exec curl -sS --max-time 1 \
  -X POST "http://127.0.0.1:9180/hook/${ENDPOINT}" \
  -H 'Content-Type: application/json' \
  --data-binary @- 2>/dev/null
# stdout 自动作为 Claude 上下文注入(对 SessionStart / PreCompact 有意义)
# 失败:curl 返回非 0,hook 视为无注入,继续
```

## 8. 配置(环境变量)

| 变量 | 默认 | 说明 |
|---|---|---|
| `VIKING_MW_PORT` | 9180 | 监听端口 |
| `VIKING_MW_DB` | /data/cache.db | SQLite 路径 |
| `OPENVIKING_URL` | http://openviking:1933 | 上游 |
| `OPENVIKING_API_KEY` | (来自 secrets) | claude-code user_key |
| `REFINER_BACKEND` | http://cli-proxy-api:8317 | LLM 提炼后端 |
| `REFINER_MODEL` | claude-opus-4-7 | |
| `REFINER_AUTH_TOKEN` | (来自 secrets) | cli-proxy-api 鉴权 |
| `BATCH_INTERVAL_SEC` | 300 | 周期触发 |
| `BATCH_THRESHOLD` | 50 | 数量触发 |
| `BATCH_MAX_PER_RUN` | 200 | 单次批上限 |
| `EVENT_RETENTION_DAYS` | 7 | 已落盘 events 保留期 |
| `LOG_LEVEL` | info | |

## 9. 技术栈

- **语言**:Python 3.11 + FastAPI
  原因:openviking 是 Python,开发风格统一; ASGI 异步好; MCP streamable HTTP 现成库
- **数据库**:SQLite + WAL 模式
- **HTTP 客户端**:httpx
- **后端调用 Claude**:直接走 cli-proxy-api 的 `/v1/messages` 端点
- **MCP 协议层**:用 `mcp` 官方 Python SDK 的 streamable HTTP transport,做"代理 + 拦截"

## 10. 部署

主 `docker-compose.yml` 新增:

```yaml
viking-mw:
  build: ./viking-mw
  container_name: viking-mw
  restart: unless-stopped
  ports: ["9180:9180"]
  networks: [openviking_net]
  volumes:
    - ./viking-mw-data:/data
  environment:
    - OPENVIKING_API_KEY=${VIKING_MW_OPENVIKING_KEY}
    - REFINER_BACKEND=http://cli-proxy-api:8317
    - REFINER_AUTH_TOKEN=${REFINER_AUTH_TOKEN}
  depends_on: [openviking, ollama]
```

切换 `~/.claude.json`:
```diff
- "url": "http://127.0.0.1:1933/mcp"
+ "url": "http://127.0.0.1:9180/mcp"
```

切换 cc-connect 项目级 `.claude/settings.json` 加 hooks 段(含 6 个 hook)。

## 11. 验收标准

1. 中间件容器跑起来,`claude mcp list` 显示 openviking ✓ Connected(实际接的是 9180)
2. 9 个工具列表跟原 openviking 完全一致
3. 飞书发"测试 store"消息,30 秒后 list `/events` 能看到 raw event
4. 5 分钟后 list `/refined` 能看到提炼出来的条目
5. **故障演练**:
   - `docker stop openviking` → 飞书继续聊天 → Claude 工具调用回复带 `degraded` 提示,不挂; 恢复后批处理自动补写
   - `docker stop viking-mw` → Claude `mcp list` 显示 disconnected → cc-connect 仍能聊天 → Claude 的回答里会说"openviking 当前不可用"
6. 重启 viking-mw 后,所有缓存中的 events 仍在(SQLite 持久卷)

