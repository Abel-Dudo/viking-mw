# viking-mw

> Viking Memory Middleware — 给 Claude Code 通过 cc-connect 接入 openviking 的中间件。
> 缓存原始事件、批量精炼、择优落盘。任何故障都不阻塞 Claude。

## 是什么

cc-connect → claude → MCP/Hook → **viking-mw** → openviking + cli-proxy-api(opus)

- **MCP 拦截**：Claude 主动调 `store/search/forget/health` 时，viking-mw 在中间做加工
- **Hook 自动捕获**：Claude Code 生命周期事件（SessionStart / UserPromptSubmit / PostToolUse / Stop / SessionEnd / PreCompact）通过 hook 脚本写到 viking-mw 缓存
- **批量精炼**：周期/Stop/数量阈值触发 → 调 claude opus 把缓存里的素材提炼成结构化 memory → 写到 openviking
- **故障静默**：上游任一组件挂了，viking-mw 返回带 `hint_for_claude` 的 200 响应，Claude 看到提示后告知用户继续工作

设计文档：[`SPEC.md`](SPEC.md) · 实施记录：[`PLAN.md`](PLAN.md)

## 目录结构

```
viking-mw/
├── SPEC.md                # 设计文档
├── PLAN.md                # 实施步骤记录
├── README.md              # 本文件（运维手册）
├── .env                   # 凭证（0600，不入仓）
├── .env.example           # 字段示例
├── .gitignore
├── Dockerfile
├── docker-compose.yml
├── pyproject.toml
├── app/                   # FastAPI 应用
│   ├── main.py            # 入口 + lifespan
│   ├── config.py          # 环境变量加载
│   ├── db.py              # SQLite WAL + 异步锁
│   ├── errors.py          # 全局 200 + degraded
│   ├── upstream.py        # openviking 封装
│   ├── mcp_proxy.py       # /mcp 拦截 + 透传
│   ├── hooks.py           # /hook/* 6 个端点
│   ├── ops.py             # /health /stats /flush /events /refined
│   └── refiner.py         # 异步批处理 + claude opus 调用
└── data/cache.db          # SQLite 持久卷（容器内 /data）
```

## 关联文件（不在本目录）

| 路径 | 内容 |
|---|---|
| `~/.claude.json` | mcpServers.openviking.url = `http://127.0.0.1:9180/mcp` |
| `~/.config/claude-code/cliproxy.env` | cli-proxy-api 凭证（凭证抄到本地 .env） |
| `<CC_CONNECT_WORKDIR>/.claude/settings.json` | 6 个 hook 注册 |
| `<CC_CONNECT_WORKDIR>/.claude/hooks/viking-hook.sh` | 统一 hook 调度脚本 |

## 运维

### 日常状态查看

```bash
# 三家健康
curl -s http://127.0.0.1:9180/health | python3 -m json.tool

# 缓存与提炼统计
curl -s http://127.0.0.1:9180/stats | python3 -m json.tool

# 最近事件（hook 落的原始素材 + mcp 拦截到的 store）
curl -s 'http://127.0.0.1:9180/events?limit=20' | python3 -m json.tool

# 已落盘的精选 memory 回执
curl -s http://127.0.0.1:9180/refined | python3 -m json.tool

# 容器日志
docker logs viking-mw --tail 50
docker logs viking-mw -f      # 实时
```

### 启停

```bash
cd <CC_CONNECT_WORKDIR>/viking-mw

docker compose up -d            # 启动
docker compose stop             # 停（保留数据）
docker compose down             # 停 + 删容器（保留 ./data 卷）
docker compose down -v          # 停 + 删容器 + 删数据卷
docker compose restart          # 重启
docker compose logs -f          # 看日志
```

### 修改代码后

```bash
docker compose build && docker compose up -d --force-recreate
```

### 手动触发提炼

```bash
# 把所有未处理 events 立即批处理（不等 5 分钟周期）
curl -X POST http://127.0.0.1:9180/flush
```

### 清理过期数据

`refiner.periodic_loop` 每跑一轮会自动删 `EVENT_RETENTION_DAYS=7` 天前已 refined 的 events。
手动整库清空：

```bash
docker compose down -v          # 把 SQLite 文件也删
```

## 配置

环境变量在 `.env`（已 `.gitignore`）。字段说明见 [`.env.example`](.env.example)。

| 变量 | 默认 | 关键场景 |
|---|---|---|
| `BATCH_INTERVAL_SEC` | 300 | 周期 refiner 触发间隔 |
| `BATCH_THRESHOLD` | 50 | 单 session 累积多少 events 时立即触发（暂未实时计数） |
| `BATCH_MAX_PER_RUN` | 200 | 一次提炼最多吃多少 events |
| `EVENT_RETENTION_DAYS` | 7 | 已 refined events 的保留期 |
| `REFINER_MODEL` | claude-opus-4-7 | 提炼用的模型 |

修改 .env 后需要 `docker compose up -d --force-recreate` 才生效。

## 故障排查

### Claude `mcp list` 显示 openviking ✗ Failed to connect

```bash
# 1. 容器在跑吗？
docker ps --filter name=viking-mw

# 2. 端口能访问吗？
curl -s http://127.0.0.1:9180/health | head -3

# 3. 容器在 openviking_net 网络里吗？
docker inspect viking-mw --format '{{range $k,$v := .NetworkSettings.Networks}}{{$k}}{{end}}'

# 4. 容器内能解析 openviking 吗？
docker exec viking-mw python3 -c "import socket; print(socket.gethostbyname('openviking'))"

# 5. 容器内能反向连 host 吗（cli-proxy-api 走 host.docker.internal）
docker exec viking-mw python3 -c "import socket; print(socket.gethostbyname('host.docker.internal'))"
```

### Hook 没触发（events 表里没新条目）

```bash
# 1. cc-connect 重启过了吗？hook 注册必须在 claude 进程启动时读取
ps -ef | grep cc-connect | grep -v grep

# 2. settings.json 路径对不对？
ls -la <CC_CONNECT_WORKDIR>/.claude/settings.json

# 3. hook 脚本可执行吗？
ls -la <CC_CONNECT_WORKDIR>/.claude/hooks/viking-hook.sh

# 4. 手工跑一次 hook 看 viking-mw 收不收
echo '{"session_id":"manual-test","prompt":"test"}' | \
  <CC_CONNECT_WORKDIR>/.claude/hooks/viking-hook.sh prompt-submit
curl -s 'http://127.0.0.1:9180/events?session=manual-test'
```

### Refiner 不提炼 / 提炼失败

```bash
# 1. cli-proxy-api 通吗？
docker exec viking-mw python3 -c "
import urllib.request
r = urllib.request.urlopen('http://host.docker.internal:8317/v1/messages', timeout=5)" 2>&1

# 2. 看 refiner 日志
docker logs viking-mw 2>&1 | grep -E "refiner|httpx" | tail -20

# 3. 手动触发一次
curl -X POST http://127.0.0.1:9180/flush

# 4. 看 events 是否被标记
curl -s 'http://127.0.0.1:9180/events?limit=5' | python3 -c "
import sys, json
for ev in json.load(sys.stdin)['events']:
    print(ev['id'], 'refined' if ev['refined_at'] else 'pending', ev.get('refined_status'))
"
```

### 飞书会话变慢 / Claude 响应卡顿

如果怀疑 viking-mw 拖慢响应：

```bash
# 故障演练：关掉中间件看是否恢复
docker stop viking-mw
# 飞书继续聊天，看是否变快
# 恢复
docker start viking-mw
```

按设计 hook 超时 1.5-3s 静默退出，不应阻塞。如果观察到长时间阻塞，看：

```bash
docker exec viking-mw netstat -tn 2>&1 | head    # 是否有大量 TIME_WAIT
docker stats viking-mw --no-stream                # CPU/内存
```

## 回滚

### 完全停用 viking-mw（回到 17:55 之前直连 openviking 的状态）

```bash
# 1. 改 ~/.claude.json 把 url 切回 1933
mv ~/.claude.json.bak-before-mcp-switch-20260525-231300 ~/.claude.json

# 2. 删项目级 settings.json
rm <CC_CONNECT_WORKDIR>/.claude/settings.json

# 3. 关闭并清理容器
cd <CC_CONNECT_WORKDIR>/viking-mw
docker compose down -v

# 4. 重启 cc-connect 让新配置生效
pkill cc-connect && nohup cc-connect </dev/null >>~/.cc-connect/logs/cc-connect.log 2>&1 &
```

### 仅停 viking-mw 中间件（保留 hook 配置和数据）

```bash
docker compose stop
# Claude 调 mcp 工具会失败，hook 脚本 1.5-3s 超时静默
# 不重启 cc-connect 也不影响日常聊天
```

恢复：`docker compose start`

## 注意事项

1. **凭证**：`.env` 里 `OPENVIKING_API_KEY` 是 openviking user `claude-code` 的 user_key，泄露后需通过 openviking admin API 重发。`REFINER_API_KEY` 是 cli-proxy-api 的占位 `123456`，cli-proxy 不真验证，泄露不要紧。
2. **共池**：openviking `default` account 下隔离开关都是 false，viking-mw 写的 memory 会被 Hermes 看到。要分开需开 `isolate_user_scope_by_agent` 但会影响 Hermes 现有访问。
3. **cc-connect resume**：cc-connect 默认带 `--resume <session>` 续会话。重启 cc-connect 后第一条消息**有可能不触发 SessionStart hook**（claude 视为续接），需观察。
4. **--bare 跳所有 hook 和 MCP**：用 `--bare` 模式调测 claude 时 viking-mw 不工作，这是 claude 自身设计。
5. **PostToolUse 的级联**：PostToolUse hook 本身不会触发新的 PostToolUse（不会无限循环），但 Claude 调 viking-mw MCP 工具时会同时被 hook 记一份 + 被 MCP 拦截记一份（payload 形态不同），这是正常的双轨数据。
