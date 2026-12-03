# WeChat Todo Radar — Agent Skill & Reference Implementation

> macOS 本地微信待办雷达的完整方案沉淀：包含 **Agent Skill**、**架构与安全边界**、**9 大实战踩坑与优化实录**，以及**全套脱敏代码模板与 86 项单元测试**。

## 核心架构

```mermaid
flowchart LR
  WX["微信本地加密库 (DB + WAL)"] -->|"APFS clonefile + WAL 校验 + 指纹缓存"| DB["dbsource.py / ingest.sqlite3"]
  DB -->|"按会话静默合批 + 文件提取"| W["watcher.py"]
  W -->|"stdin JSON (零工具隔离)"| H["Hermes Agent (v0.23.6+)"]
  H --> R["review.sqlite3 & 本地审核页 (127.0.0.1:18765)"]
  R -->|"人工 / AI 主审确认 (幂等 X-Request-Id)"| TD["Todoist API"]
  R -->|"只读 Outbox (最多 5 条合并)"| WG["weixin_gateway.py (iLink 本人私聊)"]
```

## 仓库结构

```text
.
├── skills/wechat-todo-radar/          # 可直接安装的 Agent Skill
│   ├── SKILL.md                       # Skill 主入口（巡检 / 排障 / 升级流程）
│   └── references/
│       ├── architecture.md            # 数据流与隔离安全边界
│       ├── wechat-key-extraction.md   # macOS 微信 SQLCipher 密钥获取与验证
│       ├── troubleshooting.md         # 9 大实战踩坑与优化实录
│       └── deployment-templates.md    # LaunchAgent 与配置脱敏模板
└── template/                          # 脱敏后的完整可运行参考代码与 86 项测试
    ├── watcher.py / dbsource.py / dbcipher.py / dbsnapshot.py
    ├── hermes_backend.py / hermes_worker.py / hermes_maintenance.py
    ├── weixin_gateway.py / weixin_setup.py / weixin_commands.py / weixin_outbox.py
    ├── review.py / review.html / review_policy.py / auto_audit.py
    ├── fileread.py / pdftext.swift / replay.py / feedback_replay.py
    └── test_*.py                      # 8 组共 86 项离线回归测试
```

## 安装 Agent Skill

将 `skills/wechat-todo-radar/` 复制到你的 Agent 工具全局技能目录即可：

```bash
# Antigravity CLI / Gemini
cp -r skills/wechat-todo-radar ~/.gemini/antigravity-cli/skills/

# 通用 .agents 技能目录
cp -r skills/wechat-todo-radar ~/.agents/skills/
```

## 关键特性与已沉淀优化

1. **安全只读采集**：绝不打开微信原库与 `-shm`，使用 `clonefile` 私有临时副本 + SQLite WAL 校验链 + 文件指纹缓存（跳过未变动分库，大幅降低 CPU/I/O）。
2. **零工具 AI 分析沙箱**：`hermes_worker.py` 覆写 `_execute_tool_calls` 并禁用所有工具、记忆与外部规则注入，API Key 通过 `stdin` 传递。
3. **Hermes v0.23.6+ 外部插件兼容**：适配 `NousResearch/hermes-official-plugins#weixin` 外部插件加载、非交互式安装（`stdin=DEVNULL`）与 `PlatformEntry` 动态注册，支持一键隔离预检升级。
4. **AI 主审与统计隔离**：`auto_reviewed` 标记隔离人工采纳率与噪声降级学习；阻止纯媒体占位符自动入库；Todoist 瞬时断链（`SSLEOFError`）同 `X-Request-Id` 自动重试。
5. **微信机器人高可用**：`NotificationOutbox` 防重放与不确定送达保护、`RotatingFileHandler` + 60s 错误去重、iLink 会话失效桌面提醒。

## 免责与隐私说明

- 本仓库所有代码与模板均已脱敏，不含任何真实微信号、数据库密钥、API Key、个人姓名、公司信息或 Todoist 项目 ID。
- 请勿在未做个人配置隔离的前提下直接将本机 `~/.wechat-notify-radar/` 运行时目录推送至公开仓库。
- 基于 MIT License 开源。
