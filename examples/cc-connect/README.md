# cc-connect 接入示例

把这个目录下的两个文件复制到你 cc-connect 项目的 work_dir 下,Claude Code 启动时自动加载 6 个 hook,事件流入 viking-mw。

## 是什么

| 文件 | 作用 |
|---|---|
| `settings.json` | Claude Code 项目级配置,注册 6 个生命周期 hook 指向同一调度脚本 |
| `hooks/viking-hook.sh` | 统一 hook 调度脚本,按事件名 POST 到 viking-mw,失败静默 exit 0 |

## 安装

假设你的 cc-connect work_dir 是 `/path/to/your-cc-workspace`(看 `~/.cc-connect/config.toml` 里 `[projects.agent.options].work_dir`):

```bash
TARGET=/path/to/your-cc-workspace
mkdir -p "$TARGET/.claude/hooks"
cp settings.json "$TARGET/.claude/settings.json"
cp hooks/viking-hook.sh "$TARGET/.claude/hooks/viking-hook.sh"
chmod +x "$TARGET/.claude/hooks/viking-hook.sh"
```

## 验证

重启 cc-connect(或新开一次会话)后,发一条飞书消息,然后:

```bash
curl -s 'http://127.0.0.1:9180/events?limit=5' | python3 -m json.tool
```

应该能看到 `kind=prompt`、`source=hook` 的最新事件。

## 故障演练

```bash
docker stop viking-mw            # 中间件死
# 飞书继续发消息,应该完全正常
docker start viking-mw           # 恢复
```

按设计 hook 脚本 1.5-3 秒内静默 exit 0,不阻塞 Claude。

## 移除

```bash
TARGET=/path/to/your-cc-workspace
rm -f "$TARGET/.claude/settings.json"
rm -rf "$TARGET/.claude/hooks/viking-hook.sh"
```

下次 cc-connect 重启后 hook 注销。
