# macOS 微信本地数据库密钥获取与配置指南

> **安全红线**：本指南仅用于本人设备、本人账号的本地只读待办分析。**严禁关闭 SIP、严禁修改或重签名原版 `/Applications/WeChat.app`**，调试副本用完必须立即删除；`db_keys.json` 必须设为 `0600` 且绝不可上传或外泄。

---

## 1. 需要提取哪些库？

微信 4.x（`xwechat_files`）的本地数据库位于：

```text
~/Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files/<your_account_id>/db_storage/
├── contact/
│   └── contact.db          # 必需：联系人、备注名、群名
├── session/
│   └── session.db          # 可选：会话列表与无联系人备注的会话标题
└── message/
    ├── message_0.db        # 必需：消息分库 0
    ├── message_1.db        # 按消息量自动分片，全部 message_*.db 均需配置密钥
    └── ...
```

每个数据库均采用 **SQLCipher 4**（`PRAGMA cipher_compatibility=4`）加密，文件开头的 **前 16 字节** 为随机 `salt`（非明文 `SQLite format 3` 头）。可用以下命令查看任意库的 32 位十六进制 `salt`：

```bash
xxd -p -l 16 ~/Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files/<your_account_id>/db_storage/message/message_0.db
```

---

## 2. 不关闭 SIP 获取密钥的标准流程

由于原版微信带有 Hardened Runtime 签名，系统不允许调试器直接附加。通过**临时副本重签名**即可在不关闭 SIP、不破坏原版微信的前提下读取内存密钥：

1. **彻底退出原版微信**（`Cmd+Q`）。
2. **复制临时调试副本到 `/tmp`**（绝不触碰 `/Applications/WeChat.app`）：
   ```bash
   cp -R /Applications/WeChat.app /tmp/WeChat-debug.app
   ```
3. **准备仅用于临时调试的 entitlements**（开启 `get-task-allow`）：
   ```bash
   cat <<'EOF' > /tmp/wechat-debug.entitlements
   <?xml version="1.0" encoding="UTF-8"?>
   <!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
   <plist version="1.0">
   <dict>
     <key>com.apple.security.get-task-allow</key>
     <true/>
   </dict>
   </plist>
   EOF
   ```
4. **对临时副本执行 ad-hoc 重签名**：
   ```bash
   codesign --force --deep --sign - --entitlements /tmp/wechat-debug.entitlements /tmp/WeChat-debug.app
   ```
5. **启动临时副本并触发全部分库加载**：
   - 运行 `/tmp/WeChat-debug.app/Contents/MacOS/WeChat` 并扫码登录（或继承本地登录态）。
   - **关键操作**：在微信界面上下滚动浏览联系人列表及**较早的历史群聊/私聊**——微信对部分 `message_*.db` 采用懒加载，只有浏览到对应会话时，该分库的密钥才会被加载进内存。
6. **从进程内存中提取 Raw Key（64 位十六进制）**：
   - 原理：SQLCipher 4 打开每个库时，内存中会持有 32 字节原始密钥（即 `64` 位 hex）或 `x'<64-hex-key><32-hex-salt>'` 形式的 96 位 hex 字符串（后 32 位对应磁盘文件前 16 字节 `salt`）。
   - 使用社区开源的 macOS 微信 4.x 内存扫描工具或 `lldb` 附加临时进程 `WeChat-debug`，扫描各库对应的 `salt` 邻近内存或 SQLCipher key 结构，导出每个库对应的 **64 位小写十六进制密钥**。
7. **立即清理临时调试副本并切回原版微信**：
   ```bash
   rm -rf /tmp/WeChat-debug.app /tmp/wechat-debug.entitlements
   open -a WeChat
   ```

---

## 3. `db_keys.json` 格式规范

雷达通过 `dbcipher.py` 的 `KeyManifest` 读取 `~/.wechat-notify-radar/db_keys.json`。支持按**相对路径后缀**（推荐）、**绝对路径**或 **32 位小写 hex `salt`** 作为键；值支持 **64 位 hex 字符串**或 `{"enc_key": "..."}` / `{"key": "..."}`，也支持外层包一层 `{"keys": {...}}`：

```json
{
  "keys": {
    "contact/contact.db": {
      "enc_key": "<64-char-hex-key-for-contact>"
    },
    "session/session.db": {
      "enc_key": "<64-char-hex-key-for-session>"
    },
    "message/message_0.db": {
      "enc_key": "<64-char-hex-key-for-message-0>"
    },
    "message/message_1.db": {
      "enc_key": "<64-char-hex-key-for-message-1>"
    }
  }
}
```

**强制权限要求**：`KeyManifest` 会检查文件权限，若组/其他用户可读会直接拒绝加载并报错 `key_file_must_be_private`。写入后务必执行：

```bash
chmod 600 ~/.wechat-notify-radar/db_keys.json
```

---

## 4. 安全离线验证（只验证临时副本）

> 严禁直接对微信原目录中的 `.db` 运行 `sqlcipher` CLI，以免写入 `-shm` 或修改文件时间。

1. 复制单个待测分库到 `/tmp`：
   ```bash
   cp ~/Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files/<your_account_id>/db_storage/message/message_0.db /tmp/test_msg0.db
   ```
2. 使用 Homebrew 安装的 `sqlcipher` 验证密钥（`brew install sqlcipher`）：
   ```bash
   /opt/homebrew/bin/sqlcipher /tmp/test_msg0.db <<'SQL'
   PRAGMA key = "x'<64-char-hex-key>'";
   PRAGMA cipher_compatibility = 4;
   SELECT count(*) FROM sqlite_master;
   SQL
   ```
   若返回正整数（表数量）而非 `file is not a database`，说明密钥与 `cipher_compatibility=4` 完全正确。
3. 验证完毕立即删除副本：
   ```bash
   rm -f /tmp/test_msg0.db
   ```

---

## 5. 常见密钥报错排查

| 报错码 | 原因 | 处理方式 |
|---|---|---|
| `key_file_must_be_private` | `db_keys.json` 权限过宽 | 执行 `chmod 600 ~/.wechat-notify-radar/db_keys.json` |
| `database_key_missing_or_ambiguous` | 新增了分库 `message_N.db` 未配密钥，或同名匹配到多个不同密钥 | 按第 2 节为新分库补提密钥，或改用更精确的路径/32 位 `salt` 作键 |
| `sqlcipher_query_failed` | 密钥错误、位数不是 64 位 hex，或未正确加载全部关联库 | 用第 4 节对 `/tmp` 副本逐库验证 |
| `database_replaced` | 微信重建/轮换了某个分库的 `salt`（16 字节头变化） | 先备份当前 `ingest.sqlite3` 与原 DB/WAL，确认是否微信重新同步后按新库重新提取密钥 |
