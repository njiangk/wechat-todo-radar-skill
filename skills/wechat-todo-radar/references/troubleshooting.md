# 微信待办雷达踩坑与优化实录

本文记录在 macOS 长期运行与迭代过程中实际遇到并已验证解决的 9 类典型问题。

---

## 1. macOS 完全磁盘访问权限与 `.app` 包装

- **现象**：直接用 LaunchAgent 跑 Python 脚本读取 `~/Library/Containers/com.tencent.xinWeChat/...` 报 `Operation not permitted`。
- **解法**：使用携带「完全磁盘访问权限（FDA）」的 `.app` 外壳（如 `~/Applications/微信通知雷达.app/Contents/MacOS/applet`）作为 LaunchAgent 入口，再由其拉起 `/opt/homebrew/bin/python3.14 watcher.py`。
- **注意**：审核页（`--review-only`）与微信网关不需要访问微信原库，独立 LaunchAgent 运行即可，互相解耦。

---

## 2. 数据库轮询开销与单群删表阻塞

- **问题 A（单群删表阻塞全量）**：微信客户端清理单个群聊或重建 `@weclaw` 控制会话时，旧分库表消失导致 `message_table_missing` 连续报错数万次。
  - **解法**：`dbsource.py` 对 `@weclaw` 控制会话在采集层统一过滤并清理旧游标；对普通表缺失控制在容忍阈值内（`<=5` 张且占比 `<20%`）自动记录到 `dropped_tables` 并剪除游标，大面积缺失仍 fail-closed 报错保护。
- **问题 B（每 2 秒全量解密 924 张表）**：即使微信无新消息，每 2 秒仍对 `contact.db`、`session.db` 与全部 `message_*.db` 做克隆、WAL 校验、SQLCipher 解密和 `MAX(local_id)` 全表扫描。
  - **解法**：新增 `_db_group_stamp()` 对比 `(db, -wal, -journal)` 三文件指纹与 `ingest.sqlite3` 游标签名；无变动且无背压/错误时跳过 `DB()` 打开与全表扫描（仍保留 16 字节 `database_salt` 换盐校验），降低 90%+ 无效 I/O 与 `database_snapshot_changed` 碰撞概率。

---

## 3. Hermes v0.23.6 移出内置 Weixin 适配器的三连坑

Hermes 从 `v0.23.6` 起将 `weixin` 适配器从 `hermes-agent/plugins/platforms/weixin/` 永久迁出至独立仓库 `NousResearch/hermes-official-plugins`（安装到 `$HERMES_HOME/plugins/weixin/`）。升级时依次踩中 3 个坑：

1. **坑 1：`ModuleNotFoundError: No module named 'plugins.platforms.weixin'`**
   - **解法**：`weixin_gateway.py` 与 `weixin_setup.py` 新增 `load_weixin_adapter(hermes_home)`，先尝试内置路径，回退到 `$HERMES_HOME/plugins/weixin/adapter.py`。
2. **坑 2：`hermes plugins install weixin --yes-deps --enable` 交互式卡死**
   - **现象**：在空 staging 目录安装时，`plugins_cmd_install.py` 检测到缺少 `WEIXIN_ACCOUNT_ID` 环境变量，进入 `input("WEIXIN_ACCOUNT_ID: ")` 导致后台升级进程挂死超时。
   - **解法**：`hermes_maintenance.py` 调用 `hermes plugins install` 时显式传 `stdin=subprocess.DEVNULL`，触发官方代码里的 `EOFError` 跳过分支，非交互完成安装。
3. **坑 3：`ValueError: 'weixin' is not a valid Platform`**
   - **现象**：外部插件不再硬编码在 `gateway.config.Platform` 枚举中，直接实例化 `WeixinAdapter` 抛出 `ValueError`。
   - **解法**：导入外部 `weixin.adapter` 后，读取 `mod.platform_kwargs()`，通过 `inspect.signature(PlatformEntry)` 过滤字段并调用 `platform_registry.register(PlatformEntry(...))`，使 `Platform("weixin")` 动态生效。

---

## 4. macOS 系统代理下 `gh` / `git` / `uv` 报 `EOF`

- **现象**：LaunchAgent / 非交互子进程不加载交互式 shell 代理环境变量，调用 `gh api`、`git clone`、`uv sync` 访问 GitHub 时报 `EOF`。
- **解法**：`hermes_maintenance.py` 新增 `_proxy_env()`，在未显式配置代理时通过 `urllib.request.getproxies()` 读取 macOS 系统代理（`scutil --proxy`），自动注入 `HTTP_PROXY`/`HTTPS_PROXY` 并保留 `NO_PROXY=127.0.0.1,localhost`。

---

## 5. 微信 iLink 会话失效积压与错误日志刷屏

- **现象**：长时间未与机器人对话后，微信侧返回 `ret=-2 errmsg=prepare failed`（会话未就绪），网关停止推送导致 `weixin_outbox.sqlite3` 积压并超过 3 天自动过期；同时电脑休眠/断网时 DNS 失败每几秒刷屏 `weixin-error.log` 至数千行。
- **解法**：
  1. `weixin_gateway.py` 改用 `RotatingFileHandler`（1 MB 轮转、带时间戳）+ `_DeduplicatingLogFilter`（60 秒内相同错误抑制并汇总计数）。
  2. 当 `notifications_enabled` 且 `not context_ready` 且 `outbox.pending > 0` 时，每 6 小时发一次 macOS 桌面通知提醒在微信给机器人发送「你好」激活会话。

---

## 6. AI 上游快速超时误丢上下文 & 每日汇总连续超时

- **问题 A（快速超时）**：上游网关在 10 秒左右即返回连接/网关超时，原有 `ai_analyze_safe()` 只要捕获 `TimeoutError` 就立刻剥离全部会话上下文和 Todoist 去重列表重试，导致误判指代和重复建单。
  - **解法**：记录调用耗时，若 `< AI_TIMEOUT * 0.45`（快速超时），先退避 2 秒保留完整上下文重试一次；仍失败再降级精简重试。
- **问题 B（每日汇总超时 & 跨天丢失）**：消息较多日 `ai_summary()` 仅按 400 条截断未限总字数，导致连续 11 次超时；且次日不补跑。
  - **解法**：增加 18,000 字符上限，超时后自动精简为 `strong`/`weak` 消息（150 条 / 8,000 字）重试；`Runner.tick()` 在次日 18:00 前发现昨日未汇总且存在日志时自动补跑。

---

## 7. Todoist 瞬时断链（`SSLEOFError`）滞留 `error`

- **现象**：偶发 `URLError(SSLEOFError)` 导致已批准事项直接落入 `status='error'` 不再发送。
- **解法**：在 `todoist_add()` 中仅对明确的瞬时断链（`SSLEOFError`、`ConnectionResetError`、`BrokenPipeError`）使用同一幂等 `X-Request-Id` 间隔 1.5 秒自动重试最多 2 次；`TimeoutError` 与 `HTTPError` 保持不自动重试，交由人工核对。

---

## 8. AI 主审模式（`auto_approve_high_confidence`）边界问题

1. **统计与学习污染**：AI 自动通过/忽略混入人工统计，导致采纳率失真、噪声群降级学习被稀释。→ 所有自动决策写入 `record.auto_reviewed = True`，`metrics()` 与 `preference_profiles()` 严格隔离。
2. **纯媒体消息自动通过**：`[语音]` / `[图片]` 无法读懂内容却被自动送进 Todoist。→ 新增 `_is_media_only()` 强制留给人工确认。
3. **激进清理**：`auto_audit.py` 曾把超过 1 天无截止日期的待办直接标为过期忽略。→ 移除该激进分支，仅自动清理已过期、已了结和超过 7 天的旧摘要。
4. **标题重复括号 & 关键词重复**：`_format_task_content()` 去重末尾重复来源括号；`load_keywords()` 自动把 `[在途项目]` 并入 `topic`。

---

## 9. 其他稳定性细节

- **审核页 `BrokenPipeError`**：浏览器刷新或取消请求导致 `wfile.write` 抛堆栈污染日志 → 在 `Handler.reply()` 捕获 `(BrokenPipeError, ConnectionResetError)`。
- **状态文件损坏保护**：`state.json` 解析失败或结构异常时直接报错停机并保留原文件，绝不静默重置清空待分析队列。
- **磁盘清理**：`Runner.__init__` 启动时调用 `prune_old_logs(days=90)` 与 `fileread.prune_cache(days=30)`，并降低无变化时 `state.json`（60s）与 `消息记录.html`（300s）重写频率。
