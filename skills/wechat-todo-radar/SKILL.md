---
name: wechat-todo-radar
description: >-
  Runbook, architecture guide, and troubleshooting reference for maintaining,
  auditing, optimizing, and upgrading the macOS WeChat Todo Radar system
  (read-only SQLCipher intake + isolated Hermes Agent + local review UI +
  Todoist + Weixin gateway), including macOS WeChat SQLCipher key extraction.
  Use when the user asks to inspect, debug, optimize, deploy, extract WeChat
  DB keys, or upgrade the WeChat todo radar or its Hermes runtime.
---

# WeChat Todo Radar (微信待办雷达)

macOS 本地只读微信待办雷达的运维、排障、性能优化与 Hermes 升级手册。核心原则：**只读隔离、零工具分析、人工把关、幂等可恢复**。

## 核心组件速查

| 组件 | 默认路径 / 端口 | 职责 |
|---|---|---|
| 采集与分析 | `~/.wechat-notify-radar/watcher.py` | 每 2s 只读轮询加密库，按会话静默合批交由 Hermes 分析 |
| 隔离数据源 | `dbsource.py` / `dbcipher.py` / `dbsnapshot.py` | APFS CoW 快照 + WAL 校验链 + 文件指纹缓存 + `ingest.sqlite3` 事务游标 |
| AI 运行时 | `hermes_backend.py` / `hermes_worker.py` | 独立 venv + 独立 `HERMES_HOME`，禁用所有工具与路径外泄 |
| 本地审核页 | `watcher.py --review-only`（`127.0.0.1:18765`） | `review.sqlite3` 审核、人工/AI 分流、幂等 `X-Request-Id` 发 Todoist |
| 微信交互网关 | `weixin_gateway.py` / `weixin_commands.py` / `weixin_outbox.py` | 仅限本人 iLink 私聊查询与候选汇报，支持内置与外部 `weixin` 插件 |
| 维护与升级 | `hermes_maintenance.py` | 检查/staging 验证/备份/升级 Hermes 稳定版及外部 `weixin` 插件 |

## 标准健康巡检流程

1. **检查常驻 LaunchAgent**（`com.example.wechat-notify-radar`、`com.example.wechat-review`、`com.example.wechat-hermes-gateway`）：
   ```bash
   launchctl list | grep -E "wechat"
   ```
2. **检查本地审核页健康接口与反馈指标**（绕过系统代理直连本机）：
   ```bash
   curl --noproxy '*' -s http://127.0.0.1:18765/api/health
   curl --noproxy '*' -s http://127.0.0.1:18765/api/metrics
   ```
   重点核对：`collector.source_error == null`、`collector.ai_fail_since == null`、`weixin.waiting_for_first_message == false`、`weixin.outbox_uncertain == 0`。
3. **检查近期日志**：
   - `error.log`：关注 `AI 分析失败`、`每日汇总失败`、`todoist`、`database_snapshot_changed`。
   - `weixin-error.log`：关注 `iLink sendmessage session not ready`（需在微信给机器人发 `你好` 激活）与连续网络错误。
4. **运行全量离线回归（8 组测试，不触碰真实微信/Todoist）**：
   ```bash
   cd ~/.wechat-notify-radar && ~/.local/share/wechat-hermes/venv/bin/python -m unittest -v \
     test_dbsnapshot test_dbsource test_watcher test_review test_feedback test_weixin test_hermes_worker test_hermes_maintenance
   ```

## Hermes 稳定版与外部插件升级

- Hermes `>= v0.23.6` 已将 `weixin` 适配器迁出核心仓库至 `NousResearch/hermes-official-plugins`。
- 升级务必走统一入口（自动桥接 macOS 系统代理、安装外部插件、跑 staging 86 项测试 + 真实模型 smoke test、备份并重启全部服务）：
  ```bash
  /opt/homebrew/bin/python3.14 ~/.wechat-notify-radar/hermes_maintenance.py --upgrade
  ```
- 严禁在核心已移除 `plugins.platforms.weixin` 后直接运行官方 `hermes update` 而不走 `hermes_maintenance.py`，否则微信网关会启动失败。

## 深入参考文档

- 系统架构与安全边界：[references/architecture.md](./references/architecture.md)
- macOS 微信本地数据库密钥获取与验证：[references/wechat-key-extraction.md](./references/wechat-key-extraction.md)
- 完整踩坑与优化实录（9 大典型问题与解法）：[references/troubleshooting.md](./references/troubleshooting.md)
- LaunchAgent 与配置文件脱敏模板：[references/deployment-templates.md](./references/deployment-templates.md)
