# 架构与安全边界设计

## 1. 数据流总览

```text
微信本地加密库 (DB + WAL)
  │  [APFS clonefile 私有临时副本 + WAL 校验链 + 文件指纹缓存]
  ▼
dbsource.py ──(事务游标 + inbox)──▶ ingest.sqlite3
  │
  ▼
watcher.py (按会话静默合批 + 文件文字提取 fileread.py/pdftext)
  │  [stdin JSON, 零工具/禁 MCP/禁规则注入]
  ▼
hermes_backend.py ──▶ hermes_worker.py (独立 venv + HERMES_HOME)
  │
  ▼
review.sqlite3 ◀──▶ 本地审核页 (127.0.0.1:18765, Host + Origin + CSRF)
  │                     │
  │                     ├─(人工/AI主审确认, 幂等 X-Request-Id)──▶ Todoist API
  │                     └─(只读游标, 最多 5 条合并)
  ▼
weixin_outbox.sqlite3 ──▶ weixin_gateway.py (仅限扫码本人 iLink 私聊)
```

## 2. 核心安全与隔离边界

1. **绝不直接打开微信原库**：
   - 每次读取先在 `0700` 临时目录用 macOS `clonefile`（APFS CoW）复制 DB 与 `-wal`（权限 `0600`），**绝不读取或创建原库的 `-shm`**。
   - 拷贝前后对比 `(st_dev, st_ino, st_size, st_mtime_ns, st_ctime_ns)`，任何变动即放弃本轮（`database_snapshot_changed`），下轮重试。
   - 若存在非零 `-journal` 活动回滚日志，直接暂停本轮（`database_rollback_journal_present`）。
   - 自实现 SQLite WAL 校验链（`_committed_wal_size`），截断未提交尾部与旧盐残留后再交由 SQLCipher 打开。
2. **零工具 AI 分析沙箱**：
   - `hermes_worker.py` 继承 `AIAgent` 覆写 `_execute_tool_calls` 强制抛出 `ToolsDisabled`，同时设置 `enabled_toolsets=[]`、`tool_choice="none"`、`skip_context_files=True`、`skip_memory=True`、`HERMES_SAFE_MODE="1"`。
   - Prompt 与 API Key 通过私密 `stdin` 传递，不走命令行参数。
3. **Todoist 幂等与人工兜底**：
   - 每条任务基于 `task_key` 通过 `uuid.uuid5` 生成稳定 `X-Request-Id`。
   - 仅对可明确重试的断链错误（`SSLEOFError`、`ConnectionResetError`、`BrokenPipeError`）做同 ID 重试；对结果不确定的 `TimeoutError` 不自动重发，留待人工确认。
4. **AI 主审与人工反馈严格隔离**：
   - 自动去重、自动过期清理、AI 主审自动通过/忽略的记录均标记 `record.auto_reviewed = True`。
   - `review.py` 的 `metrics()` 将其拆为 `auto_accepted` / `auto_ignored`，不混入人工 `adoption_rate`；`review_policy.py` 的 `preference_profiles()` 同样跳过 `auto_reviewed` 样本，避免模型自我强化稀释人工噪声降级学习。
