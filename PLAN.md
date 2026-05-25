# Viking-MW 实施计划

> 配套 SPEC.md。本文件记录每一步的产物、验证、风险、回滚。

## 0. 已确认的关键决策

| 决策 | 选项 |
|---|---|
| Q1 cli-proxy-api 访问 | `host.docker.internal:8317` + `extra_hosts: host-gateway`(单网络可达) |
| Q2 部署位置 | 自成一体: `/home/abel/.hermes/workspaces/cc-connect-claude/viking-mw/` |
| Q3 凭证管理 | 拷贝到 `viking-mw/.env`(0600),不读 host 上别的文件 |
| Refiner 模型 | claude-opus(走 cli-proxy-api,模型名取自 cliproxy.env 的 OPUS_MODEL) |
| MCP store 行为 | 严格按 SPEC,store 全部进缓存等批处理,不立即透传 openviking |
| Hook 集 | 6 个全集: SessionStart / UserPromptSubmit / PostToolUse / Stop / SessionEnd / PreCompact |

## 1. 目录结构(规划)

```
viking-mw/
├── SPEC.md                     # 已完成
├── PLAN.md                     # 本文件
├── README.md                   # 部署/运维说明(最后写)
├── .env                        # 凭证(0600,不入仓)
├── .env.example                # 字段示例,可入仓
├── .gitignore                  # 排除 .env / data/
├── Dockerfile
├── docker-compose.yml
├── pyproject.toml              # 依赖
├── app/
│   ├── __init__.py
│   ├── main.py                 # FastAPI app 入口
│   ├── config.py               # 环境变量加载
│   ├── db.py                   # SQLite 初始化 + 连接池
│   ├── mcp_proxy.py            # /mcp 代理逻辑(initialize/tools/list/tools/call)
│   ├── hooks.py                # /hook/* 6 个端点
│   ├── ops.py                  # /health /stats /flush /events /refined
│   ├── refiner.py              # 异步批处理 + 调 cli-proxy-api 提炼
│   ├── upstream.py             # 调 openviking 的封装
│   └── errors.py               # 全局错误处理(永不 5xx)
├── hooks/                      # bash hook 脚本(部署到 cc-connect work_dir)
│   ├── session-start.sh
│   ├── prompt-submit.sh
│   ├── post-tool-use.sh
│   ├── stop.sh
│   ├── session-end.sh
│   └── pre-compact.sh
└── data/                       # SQLite 持久卷(不入仓)
    └── cache.db
```

## 2. 实施步骤(按顺序)

### Step A: 目录骨架 + 依赖清单 + .env

**产物**:
- `viking-mw/.env`(从 cliproxy.env 抽 ANTHROPIC_API_KEY、OPUS 模型名;从 ~/.claude.json 抽 OPENVIKING_API_KEY)
- `viking-mw/.env.example`
- `viking-mw/.gitignore`
- `viking-mw/pyproject.toml`(fastapi, httpx, uvicorn, mcp)

**验证**:`cat .env | wc -l` 字段齐全(至少 8 个)

**风险**:.env 误入仓 → .gitignore 必须先到位

---

### Step B: app/config.py + app/db.py + 全局错误处理

**产物**:
- `app/config.py`:从环境变量读所有配置,带默认值
- `app/db.py`:SQLite 连接 + 建表 + 索引(WAL 模式)
- `app/errors.py`:全局 exception handler,任何异常→200 + degraded JSON
- `app/main.py`:FastAPI app 骨架,挂 errors handler

**验证**:`uvicorn app.main:app` 能启动(本地不入容器),`curl /health` 返回 ok

**风险**:数据库 schema 写错 → 用 sqlite3 命令行直接看表结构

---

### Step C: app/upstream.py - openviking 封装

**产物**:
- 函数:`mcp_initialize() -> session_id`、`mcp_call(tool, args) -> result`
- 函数:`rest_get(...)`、`rest_post(...)`(带 X-API-Key)
- 全部 timeout < 5s,失败抛特定异常给上层降级

**验证**:写个 ad-hoc python repl,跑 `mcp_initialize()` 和 `mcp_call("health", {})`,返回正常

**风险**:Mcp-Session-Id 流程没处理对 → 参考 SPEC 第 2.1 节,用 mcp Python SDK 现成实现

---

### Step D: app/mcp_proxy.py - /mcp 代理 + 拦截

**产物**:
- POST /mcp 入口,把请求转发到 openviking
- 拦截 `tools/call` 中的 `store`:写本地 events 表(weight=explicit,kind=store),返回成功
- 拦截 `tools/call` 中的 `search`:同时查 events 表 + 调 openviking,合并结果(本地命中标 [cached])
- 其它 7 个工具透传
- `forget` 透传 + 删本地 events 中匹配的(payload.uri == 参数 uri)

**验证**:
- `claude --mcp-config /tmp/test-mcp.json mcp list` 显示 9 tools
- 手工调 store 后,sqlite3 看 events 表新增一行
- 调 search 返回里有 [cached] 标记的项

**风险**:streamable HTTP 协议握手细节(Mcp-Session-Id 头转发)

---

### Step E: app/hooks.py - 6 个 /hook/* 端点

**产物**:
- /hook/session-start:写 sessions 表; 调 openviking search 拉历史,返回 markdown 给 stdout
- /hook/prompt-submit:写 events(kind=prompt, weight=raw)
- /hook/post-tool-use:写 events(kind=tool_use, weight=raw,output 截断 8KB)
- /hook/stop:更新 sessions.ended_at; 触发该 session 立即批处理(refiner.flush_session)
- /hook/session-end:类似 stop,但发"会话结束"信号
- /hook/pre-compact:类似 session-start,拉相关 memory 注入

**验证**:每个端点 curl 一次,看 sqlite3 events 表对应行

**风险**:hook stdout 注入,JSON 转 markdown 的格式; 用 SPEC 第 7 节给的 bash 模板

---

### Step F: app/refiner.py - 批处理提炼

**产物**:
- 后台 asyncio 任务,每 BATCH_INTERVAL_SEC 跑一轮
- 函数 `flush_session(session_id)`:被 Stop hook 调
- 调 cli-proxy-api `/v1/messages`(走 host.docker.internal:8317,带 ANTHROPIC_API_KEY,模型 OPUS)
- prompt 见 SPEC 第 5 节
- LLM 输出 JSON 数组,逐条调 openviking mcp store,写 refined 表
- 标记原 events.refined_at + refined_status

**验证**:
- 手动 POST /flush 触发一次
- 看 refined 表是否有新行
- 看 openviking `/api/v1/admin/...` 是否有新 memory 文件

**风险**:
- LLM 不返回严格 JSON → prompt 加约束 + 解析容错
- cli-proxy-api 鉴权失败 → /stats 报警
- 并发批处理 → 全局 asyncio.Lock 保证最多 1 个

---

### Step G: app/ops.py - 运维端点

**产物**:/health、/stats、/flush、/events、/refined

**验证**:5 个 curl 一气跑通,返回结构合理

---

### Step H: Dockerfile + docker-compose.yml

**产物**:
- Dockerfile:python:3.11-slim 基础,装依赖,COPY app/,uvicorn 启动
- docker-compose.yml:
  - 加入 `openviking_net`(external: true)
  - `extra_hosts: host.docker.internal:host-gateway`
  - 挂 ./data:/data
  - env_file: .env
  - ports: 9180:9180

**验证**:`docker compose up -d` 跑起来,`docker ps` 看到 viking-mw 健康

**风险**:network external 引用可能找不到 → 先 `docker network ls` 确认 openviking_net 存在

---

### Step I: hook 脚本写到 cc-connect work_dir

**产物**:6 个 bash 脚本放 `/home/abel/.hermes/workspaces/cc-connect-claude/.claude/hooks/`

**验证**:手工 `echo '{"session_id":"test"}' | bash session-start.sh`,看 viking-mw events 表

**风险**:权限 → chmod +x

---

### Step J: 切换接入点

**产物**:
- 备份 ~/.claude.json
- 改 mcpServers.openviking.url 从 1933 → 9180
- 备份 cc-connect 项目级 .claude/settings.json(如有)
- 加 hooks 段引用 6 个脚本

**验证**:`claude mcp list` 显示 ✓ Connected(实际打到 9180)

**风险**:settings.json 格式错误 → JSON parse 失败时 claude 不读取,先 jq 校验

---

### Step K: 端到端验证(SPEC §11)

1. claude mcp list ✓ 9 tools
2. 飞书发"测试 store"(等会话切换后才生效;在此之前手工模拟)
3. 30s 后 GET /events 看 raw event
4. POST /flush 立即触发提炼
5. GET /refined 看精选条目
6. GET openviking /api/v1/admin/... 看 memory 落地
7. **故障演练**:
   - docker stop openviking → 飞书继续聊 → Claude 看 degraded hint
   - docker stop viking-mw → claude mcp list 显 disconnected → 飞书继续聊 OK
   - 重启 viking-mw → 缓存仍在(SQLite 持久卷),恢复批处理

---

## 3. 风险登记

| 风险 | 应对 |
|---|---|
| MCP streamable HTTP 协议实现细节 | 用 mcp 官方 SDK,不从零实现 |
| LLM JSON 输出不稳定 | prompt 强约束 + JSON parse 容错 + 失败重试 |
| SQLite 高并发 | WAL 模式 + 单连接(asyncio 限流) |
| host.docker.internal 在某些 docker 版本不工作 | 已验证当前主机可用; fallback 走 172.17.0.1 |
| 中间件 bug 阻塞 Claude | errors.py 全局 catch,永不 5xx; hook 脚本超时 1-3s 静默 |
| 切换接入点导致当前会话断开 | cc-connect 不重启就不会切; 用户手动重启时无感 |
| .env 误入仓 | .gitignore 在 Step A 第一时间到位 |

## 4. 回滚方案

- **MCP 接入点回滚**:`~/.claude.json` 备份还原 → mv 覆盖
- **Hook 脚本回滚**:删 `.claude/settings.json` 的 hooks 段或整个删掉 settings.json
- **viking-mw 容器**:`docker compose down -v` 一行清掉
- **彻底删**:`rm -rf /home/abel/.hermes/workspaces/cc-connect-claude/viking-mw/`

## 5. 不在本期范围

- viking-mw 鉴权(目前仅监听 127.0.0.1,假设单机可信)
- 多用户隔离(只服务 claude-code 一个 user)
- 备份/复制(SQLite 单文件,可外挂任何备份方案)
- Web 管理界面(用 curl 命令行运维已足够)
- prometheus metrics(/stats 是 ad-hoc JSON,够用)
