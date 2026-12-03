# 微信待办雷达（个人私有项目）

在 macOS 上只读抓取微信本地加密数据库及已提交的 WAL，每 2 秒采集私聊和群聊新增记录。SQLCipher 只打开私有临时副本，恢复日志和创建共享索引均不接触微信原库。按会话组批后交给 NousResearch Hermes Agent 分析，候选待办经人工审核后加入 Todoist。原版微信和 SIP 保持不变。

## 组成

| 文件 | 作用 |
|---|---|
| `watcher.py` | 后台采集入口：持久化接收消息、按会话组批、调用 Hermes、生成消息记录页与每日汇总；`--review-only` 独立运行审核页和经人工确认的 Todoist 发送 |
| `dbsource.py` / `dbcipher.py` / `dbsnapshot.py` | 隔离 SQLCipher 采集、加密 DB/WAL 快照、发现新增分库/会话、持久化游标与收件队列、稳定消息 ID 去重 |
| `hermes_backend.py` / `hermes_worker.py` | 调用隔离安装的真实 Hermes；只做分析，不向模型开放命令、浏览器、消息发送等工具 |
| `weixin_setup.py` / `weixin_gateway.py` | 使用 Hermes 原生 Weixin 适配器扫码配对；独立私聊入口，只允许扫码本人，禁用群聊与自动附件发送 |
| `weixin_commands.py` / `weixin_outbox.py` | 只读待办查询和 Hermes 对话；新候选汇报队列、发送确认、重启去重与不确定发送保护 |
| `review.py` / `review.html` | 独立本地审核页（`http://127.0.0.1:18765/`），暂停采集仍可审核已有事项；确认后才发送到 Todoist，沿用现有审核库 |
| `fileread.py` | 根据「[文件] 文件名」找到微信本地文件（`msg/file/`），提取文字节选 |
| `pdftext.swift` | PDF 文字提取；扫描件用 Vision OCR。编译命令：`swiftc -O pdftext.swift -o bin/pdftext` |
| `replay.py` | 用历史日志隔离回放（不发 Todoist、不弹窗），用来比较改动前后的效果 |
| `keywords.example.txt` | 关键词表示例，复制成 `keywords.txt` 后按自己的情况修改 |
| `test_dbsource.py` | 人工加密数据库回归：重启重放、去重、停机补读、新分库、替换/回退、机器人控制会话重建/删除后的迁移、压缩消息与文件元数据 |
| `test_dbsnapshot.py` | 人工加密 WAL 回归：已提交/未提交记录、原始 DB/WAL/SHM 不变、快照隔离、校验错误、采集期间变动及临时文件清理 |
| `test_weixin.py` | 人工审核库回归：本人访问限制、附件外传防护、查询不修改审批状态、通知去重与发送中断恢复 |
| `hermes_maintenance.py` | 检查官方稳定版、隔离验证、备份升级及协调后台服务恢复 |
| `test_hermes_maintenance.py` / `test_hermes_worker.py` | 稳定版筛选、升级回退、Hermes 切换 Python 后请求与响应通道保留 |
| `test_watcher.py` | 状态文件损坏保护、Todoist 超时后重新确认的请求去重、AI 跨会话并入保护及 Hermes 超时/坏 JSON 重试 |
| `review_policy.py` / `feedback_replay.py` | 明确人工反馈驱动的保守降噪、可逆积压收拢、只读历史路由评估 |
| `test_review.py` / `test_feedback.py` | 反馈迁移、原因校验、撤销、摘要恢复、统计口径、偏好保护及无未来信息泄漏回放 |

## 本机才有的文件（已被 .gitignore 白名单挡住，不会进 git）

`ai_key`、`todoist_token`、`db_keys.json`（密钥），`source.json`（本机路径和初始采集起点），`ingest.sqlite3`、`ingest.lock`、`runner.lock`、`keywords.txt`（姓名、客户、项目），`logs/`、`review.sqlite3`、`filecache/`、`*.html` 输出、`summary.md`、`state.json`、`error.log`、`backup-*/`、`bin/`。微信连接另有 `weixin.json`（账号与本人绑定）、`weixin_status.json`、`weixin_outbox.sqlite3`、`weixin-gateway.lock`、`weixin-*.log` 和临时登录二维码，均由默认忽略规则保护。iLink token 与会话上下文保存在独立的 `~/.local/share/wechat-hermes/weixin-home/weixin/accounts/`，不要提交或公开。

## 运行

消息采集仍由 `~/Applications/微信通知雷达.app`（持有「完全磁盘访问权限」）通过 LaunchAgent `com.example.wechat-notify-radar` 启动，入口自动使用 `/opt/homebrew/bin/python3.14`。不再运行通知中心采集器。改采集代码后用 `launchctl kickstart -k gui/$(id -u)/com.example.wechat-notify-radar` 重启，确认采集进程恢复。

审核页由独立 LaunchAgent `com.example.wechat-review` 启动，配置在 `~/Library/LaunchAgents/com.example.wechat-review.plist`，实际命令为 `/opt/homebrew/bin/python3.14 ~/.wechat-notify-radar/watcher.py --review-only`。该模式不创建微信数据库采集器、不调用 AI，也不启动微信机器人；暂停采集和机器人网关不影响查看或审核已有事项。独立重启审核页：`launchctl kickstart -k gui/$(id -u)/com.example.wechat-review`。若尚未安装 LaunchAgent，可用上述命令在前台运行审核服务。

审核服务独占 `review-server.lock`，日志为 `review-server-stdout.log` / `review-server-error.log`。已发送记录 `todoist_sent.jsonl` 只由审核服务追加；采集进程只读加载，避免两个进程覆盖发送记录。

Todoist 创建请求带按候选事项稳定生成的 `X-Request-Id`；响应超时后重新确认或重启，不生成新的请求身份。发送结果无法确认时仍保留错误供人工核对，不自动把未知结果标记为成功。

`source.json` 指定 `db_root`、`key_file` 和一次性的 `bootstrap_since`（Unix 时间）。起点和账号一经采集即固定，不能直接改配置来重置进度。`ingest.sqlite3` 中游标与收件记录同事务保存；消费端先保存 `state.json` 的待分析队列，再确认收件记录。重启会重放未确认消息，已确认 ID 不再重复。已有会话在首次建立基线后收到的延迟消息不受原消息时间戳限制。

每次打开数据库先在权限为 `0700` 的临时目录克隆加密 DB/WAL，文件权限为 `0600`；APFS 使用写时复制，不支持克隆的文件系统才复制字节。只在副本中重建 SHM，不读取或打开微信原始 SHM。抓取前后检查原始 DB/WAL 的文件身份、大小和修改时间；变动报 `database_snapshot_changed`，下一轮重新抓取。按标准 SQLite 校验链验证 WAL，排除未提交尾部和旧盐残留；异常报 `database_wal_invalid`，不改写校验值、不把旧主库结果当作成功。关闭连接及构造失败均清理副本。

WAL 回滚后留下的同盐未提交溢出帧只在后续没有当前代提交标记时排除，避免把正常回滚误判成坏库。发现活动回滚日志时以 `database_rollback_journal_present` 暂停该轮采集，防止把已溢出到主文件的未提交内容当作消息；已清零的 PERSIST 日志可正常读取。会话身份先汇总全部分库的 `Name2Id` 再解析，避免只在另一个分库登记的会话被误判为未知身份；身份确实无法确认的消息仍只保留本地记录。

空闲轮询仍逐个会话检查最大消息编号，保留分库/会话缺失、换盐和游标回退保护；已追平的会话省略找新消息查询。每个分库批量读取已有游标，全账号共用本轮会话映射，仅写入变化的游标。每轮成功时间和错误状态仍照常记录，新增、延迟和停机补读消息沿用同一事务语义。

读取失败从第一次起写入 `state.json` 的 `source_status`，保留上次成功时间和既有待处理消息；微信「状态」命令可看到读取错误。持续失败的桌面通知仍沿用原有阈值。

已有 `state.json` 无法解析或队列结构异常时停止启动并保留原文件，避免将已接收、尚未分析的消息静默重置为空队列。只有文件不存在时才初始化新状态。

Hermes 按官方稳定版维护，安装在 `~/.local/share/wechat-hermes/`；用 `hermes_maintenance.py --check` 查看当前与最新版本。分析进程使用独立 profile 和现有 `ai_key`、模型服务。分析时禁用所有工具、技能注入、MCP、命令与模型自主消息发送能力，聊天内容只作为待分析资料。自己发送的消息带明确身份标记，用于识别承诺、回复和完成情况。微信网关使用另一个独立 profile，由受限程序向扫码本人发送纯文本，不向模型开放消息发送工具。

Hermes 超时保留 `TimeoutError` 类型，触发一次精简上下文重试；模型返回无效 JSON 保留 `ValueError` 类型，触发一次原上下文重试。AI 把消息并入已有事项时只接受同一会话的消息，其他会话的消息仍参与后续判断。

验证命令：`/opt/homebrew/bin/python3.14 -m unittest -v test_dbsnapshot test_dbsource`。回放使用 `python3.14 replay.py ...`，隔离运行、不发送 Todoist。

审核页现在提供最近七个本地日的反馈统计：人工采纳、原因明确的忽略、采纳率、提升/恢复线索、当前活动待审核与摘要、保留日志中的 AI 失败事件。采纳率是人工反馈比例，不是模型准确率；只计原始 `AI 分析失败` 事件，不计连续失败汇总，也不当作请求失败率。历史审核没有可靠决定时间和原因，单列为旧记录，不追补标签或计入新反馈分母。

忽略必须选择：不是我的事、已经处理、重复事项、信息不清楚、其他。撤销忽略会清除该事项的当前反馈；同一事项重试确认不重复增加样本。从“可能相关”提升为候选或恢复被学习降级的事项只记一次漏报线索，不代表已确认模型漏报。审批仍只在本机页面进行。

同一会话或会话内同一发送人最近 30 天的最后 10 条有效反馈中，至少 9 条明确为“不是我的事/信息不清楚”才降级后续普通候选；已处理、重复、其他和历史无原因忽略不作负样本，样本不足不降级。发送人按 `sender_id` 且限定会话匹配，不按显示名混用。近期人工提升/恢复会阻止该来源继续降级。明确 @本人、重点会话、紧急、有截止日期和本人承诺均保留保护，不因此减少 AI 调用或丢弃消息。

摘要是候选的可逆视图：普通 pending 事项超过三天未处理、AI 提示“已了结”超过两天未处理，或被明确偏好降级时，收拢到按会话折叠的“摘要”标签。发送失败、已批准和受保护事项保留原入口；所有记录和状态完整保留，可恢复到待审核或直接人工确认。审核页同时提供 `/api/health` 运行状态横幅与批量清理“已了结/已过期”入口。摘要不逐条微信汇报；手动恢复不会重发已跳过的旧汇报。弱消息原本只在本地显示，继续保持，不增加每日推送。

已收拢的待审核事项收到明确 @本人、紧急、带日期或本人承诺等受保护的后续消息并被并入时，会重新显示为活动事项；这不是人工恢复，不计采纳或漏报线索，也不自动批准。

AI 新任务同时要求明确由本人负责和具体动作，输出 `assignee` 与 `action`；归属他人/不明、动作不明或指代未解的任务只留为“可能相关”。没有增加第二轮模型判断。原有明确 @本人但缺正文的核实提醒保留。

只读历史评估：`python3.14 replay.py --feedback-report`，不调用模型、不写生产库。按候选出现时已经可知的反馈重放降级策略，排除本条自己的决定和未来反馈；旧候选缺少保护标记时不模拟降级。没有新反馈时会显示尚不可评估，不能据此宣称准确率提高。原日期回放模式仍会调用模型。

## 微信私聊与新待办汇报

已配对的机器人私聊支持：`待办`／`待审核`、`今天待办`／`今日待办`、`状态`、`帮助`。也可以加 `/hermes` 前缀或自然语言提问，交给真实 Hermes 分析。自然语言回答参考最多 24 条尚未发送事项的元数据及最近三轮对话；不自动检索完整微信聊天历史，不确认或修改 Todoist 任务。

发送 `暂停汇报`／`恢复汇报` 只切换微信主动通知，原雷达采集、分析与审核继续运行。暂停时保留汇报队列，恢复后继续发送。普通群聊一律不接入，其他人的私聊不触发回复。模型返回的 `MEDIA:`、本机路径或图片链接仅作为文字，不会自动上传文件。

用户名以 `@weclaw` 结尾的 ClawBot 控制会话在采集层统一排除，不作为普通私聊/群聊入队或交给待办分析。其本地镜像可能被微信重建、回退消息编号；启动时自动移除旧版本为这些控制会话保存的游标，保留普通聊天游标和所有未确认收件记录，避免控制会话阻塞其他聊天的补读。普通聊天仍执行分库缺失、替换和消息编号回退保护。

网关由独立 LaunchAgent `com.example.wechat-hermes-gateway` 在用户登录后自动启动，与 `com.example.wechat-notify-radar` 采集进程各司其职，不重复监听本地数据库。重启命令：`launchctl kickstart -k gui/$(id -u)/com.example.wechat-hermes-gateway`。运行状态保存在 `weixin_status.json`，日志为 `weixin-stdout.log`／`weixin-error.log`。

汇报队列首次建立时跳过已有候选；此后每 2 秒发现新待审核事项，最多 5 项合成一条汇报。每次发送前持久化为 `sending`，收到成功回执后记为 `sent`。明确未发送的会话未就绪等错误会延后重试；超时、断线或发送中进程退出的记录转为 `uncertain`，不会盲目自动重发。发送 `状态` 可查看不确定数量，发送 `待办` 可查真实审核清单。微信回执不代表手机弹出了通知或用户已读。

原生微信适配器的内部发送重试已关闭，由持久汇报队列处理明确失败与结果不确定两种情况。只有明确的本地预检/原生服务拒绝才允许自动重试；HTTP 超时正文里出现“限流”等字样不能证明未发送。相同文字、不同原生消息 ID 的本人指令均正常处理，重复消息 ID 仍去重。

iLink 需要有效的对话上下文；首次连接后请先给机器人发 `你好`。上下文和登录信息会私密持久化，重启后恢复。若微信侧返回会话未就绪或登录过期，先给机器人发送消息，必要时重新配对。重新配对运行 `~/.local/share/wechat-hermes/venv/bin/python ~/.wechat-notify-radar/weixin_setup.py`，打开新生成的 `weixin-login.png` 用本人微信扫码；配对后重启网关。不要把 token 或二维码发给其他人。

微信端不会直接审批 Todoist。提醒中的审核操作仍在电脑本地 `http://127.0.0.1:18765/` 完成；该地址只在本机可用，不作为手机可点击入口。

微信模块测试：`~/.local/share/wechat-hermes/venv/bin/python -m unittest -v test_weixin`。这些测试只使用人工数据并截获网络发送，不向真实微信发消息。

整体验证：`~/.local/share/wechat-hermes/venv/bin/python -m unittest -v test_dbsnapshot test_dbsource test_watcher test_review test_feedback test_weixin test_hermes_worker test_hermes_maintenance`。外部发送均使用人工数据和本地截获验证；真实验收可只读打开审核页并用不含聊天内容的输入检查 Hermes。

统一升级入口的隔离验证和正式环境验证均执行上述全部八组回归，包含反馈、摘要与分析边界测试；真实模型检查仍使用人工输入。


## 注意

- 监控范围是本机已同步的微信记录；不是手机全历史或所有消息必达的保证。图片、语音、视频等先保留明确的类型占位，不宣称已理解媒体内容；已下载文件继续由现有文件提取器提供节选。
- 聊天文本和可读取的文件节选会发给已配置的 AI 服务；原始数据库与密钥不上传。忽略会话、公众号、文件传输助手等分析规则沿用 `keywords.txt` 与既有过滤逻辑；除 ClawBot 控制会话外，采集本身保留记录。
- 普通聊天数据库换盐、分库缺失、游标回退、WAL 校验失败或密钥不可用时停止推进对应采集事务并显示读取错误；先保留原始 DB/WAL/SHM 备份，再通过微信客户端核对同步与历史记录，不删除队列或原始日志强行重置。重启客户端不保证恢复已缺失的历史。日常监听不需要调试副本或重签名，也不要关闭 SIP。
- 新增代码文件时，要在 `.gitignore` 里加一行 `!文件名`，否则不会被提交。

## Hermes 稳定版维护

只跟随官方 `stable` 通道的正式 `vX.Y.Z` 发布，不跟随 `main`、草稿或预发布版本。`hermes_maintenance.py` 统一维护这套隔离安装，避免误更新另一套 Hermes。依赖本机现有的 `git`、`uv` 和已登录的 GitHub CLI `gh`。

检查最新稳定版：

```bash
/opt/homebrew/bin/python3.14 ~/.wechat-notify-radar/hermes_maintenance.py --check
```

验证并升级到最新稳定版：

```bash
/opt/homebrew/bin/python3.14 ~/.wechat-notify-radar/hermes_maintenance.py --upgrade
```

升级先在 `~/.local/share/wechat-hermes/staging/<版本>/` 准备锁定依赖的独立环境，运行采集、微信和维护回归及真实只读模型调用；通过后暂停原先已加载的采集与微信网关，备份源码、Python 环境、分析配置及微信配对状态，再调用官方 `hermes update --backup --yes --no-gateway-restart`。嵌入式 SDK 使用的 venv 同步到该版本的 `uv.lock` 和 `messaging` extra。切换后的同一组验证通过才恢复服务；恢复前失败则还原备份。若还原失败，服务保持暂停并报错，避免运行混合环境。已经恢复运行并写入新状态后，不通过单独回退源码降级。

备份保存在 `~/.local/share/wechat-hermes/upgrade-backups/<时间>/`，含私密登录信息，不要上传。`WECHAT_HERMES_RUNTIME` 仅用于选择隔离验证环境；正常后台服务不设置它，继续使用正式安装目录。

一次性分析进程在读取请求、接收 API Key 和重定向输出之前，先运行 Hermes 官方 bootstrap 完成受管 Python 的选择。这样首次升级后的进程重新执行不会丢失待分析请求或 JSON 响应通道；对应回归会实际执行一次进程重新执行，而不只检查版本号。

LaunchAgent `com.example.wechat-hermes-updates` 在用户登录后及每日 09:00 执行 `--check --notify`，每个新稳定版只提示一次，不自动安装或重启服务。检查结果在 `hermes-update-status.json`，日志为 `hermes-maintenance-stdout.log` / `hermes-maintenance-error.log`；升级与检查共享维护锁，避免并发修改。微信网关属于雷达自建服务，不能依赖官方升级器自动识别和重启它，升级应使用上面的统一入口。

