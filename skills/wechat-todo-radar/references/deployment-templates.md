# 部署与配置文件脱敏模板

> 以下模板中的 `/Users/YOUR_USER`、`com.example`、项目 ID 均为占位符，部署时按本机实际情况替换。所有密钥与个人配置均不进入 Git。

## 1. 本地配置文件模板（位于 `~/.wechat-notify-radar/`）

### `source.json`
```json
{
  "db_root": "/Users/YOUR_USER/Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files/wxid_YOUR_ACCOUNT/db_storage",
  "key_file": "/Users/YOUR_USER/.wechat-notify-radar/db_keys.json",
  "bootstrap_since": 1760000000.0
}
```

### `review_settings.json`
```json
{
  "auto_ignore_duplicates": true,
  "auto_ignore_expired_days": 1,
  "auto_approve_high_confidence": false
}
```

### `weixin.json`（由 `weixin_setup.py` 扫码自动生成）
```json
{
  "enabled": true,
  "account_id": "YOUR_BOT_ID@im.bot",
  "owner_id": "YOUR_OWNER_ID@im.wechat",
  "hermes_home": "/Users/YOUR_USER/.local/share/wechat-hermes/weixin-home",
  "notifications_enabled": true
}
```

---

## 2. LaunchAgent 模板（位于 `~/Library/LaunchAgents/`）

### `com.example.wechat-notify-radar.plist`
```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.example.wechat-notify-radar</string>
  <key>ProgramArguments</key>
  <array>
    <string>/Users/YOUR_USER/Applications/微信通知雷达.app/Contents/MacOS/applet</string>
  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>ProcessType</key>
  <string>Background</string>
  <key>StandardOutPath</key>
  <string>/Users/YOUR_USER/.wechat-notify-radar/stdout.log</string>
  <key>StandardErrorPath</key>
  <string>/Users/YOUR_USER/.wechat-notify-radar/error.log</string>
</dict>
</plist>
```

### `com.example.wechat-review.plist`
```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.example.wechat-review</string>
  <key>ProgramArguments</key>
  <array>
    <string>/opt/homebrew/bin/python3.14</string>
    <string>-u</string>
    <string>/Users/YOUR_USER/.wechat-notify-radar/watcher.py</string>
    <string>--review-only</string>
  </array>
  <key>WorkingDirectory</key>
  <string>/Users/YOUR_USER/.wechat-notify-radar</string>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>ThrottleInterval</key>
  <integer>10</integer>
  <key>ProcessType</key>
  <string>Background</string>
  <key>StandardOutPath</key>
  <string>/Users/YOUR_USER/.wechat-notify-radar/review-server-stdout.log</string>
  <key>StandardErrorPath</key>
  <string>/Users/YOUR_USER/.wechat-notify-radar/review-server-error.log</string>
</dict>
</plist>
```

### `com.example.wechat-hermes-gateway.plist`
```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.example.wechat-hermes-gateway</string>
  <key>ProgramArguments</key>
  <array>
    <string>/Users/YOUR_USER/.local/share/wechat-hermes/venv/bin/python</string>
    <string>-I</string>
    <string>/Users/YOUR_USER/.wechat-notify-radar/weixin_gateway.py</string>
  </array>
  <key>WorkingDirectory</key>
  <string>/Users/YOUR_USER/.wechat-notify-radar</string>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>ThrottleInterval</key>
  <integer>10</integer>
  <key>ExitTimeOut</key>
  <integer>20</integer>
  <key>ProcessType</key>
  <string>Background</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>HERMES_HOME</key>
    <string>/Users/YOUR_USER/.local/share/wechat-hermes/weixin-home</string>
    <key>HERMES_SAFE_MODE</key>
    <string>1</string>
    <key>PYTHONNOUSERSITE</key>
    <string>1</string>
    <key>PATH</key>
    <string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
  </dict>
  <key>StandardOutPath</key>
  <string>/Users/YOUR_USER/.wechat-notify-radar/weixin-stdout.log</string>
  <key>StandardErrorPath</key>
  <string>/Users/YOUR_USER/.wechat-notify-radar/weixin-error.log</string>
</dict>
</plist>
```

### `com.example.wechat-hermes-updates.plist`
```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.example.wechat-hermes-updates</string>
  <key>ProgramArguments</key>
  <array>
    <string>/opt/homebrew/bin/python3.14</string>
    <string>/Users/YOUR_USER/.wechat-notify-radar/hermes_maintenance.py</string>
    <string>--check</string>
    <string>--notify</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>/Users/YOUR_USER/.local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
  </dict>
  <key>RunAtLoad</key>
  <true/>
  <key>StartCalendarInterval</key>
  <dict>
    <key>Hour</key>
    <integer>9</integer>
    <key>Minute</key>
    <integer>0</integer>
  </dict>
  <key>ProcessType</key>
  <string>Background</string>
  <key>StandardOutPath</key>
  <string>/Users/YOUR_USER/.wechat-notify-radar/hermes-maintenance-stdout.log</string>
  <key>StandardErrorPath</key>
  <string>/Users/YOUR_USER/.wechat-notify-radar/hermes-maintenance-error.log</string>
</dict>
</plist>
```

---

## 3. 常用运维命令速查

```bash
# 重启各独立服务
launchctl kickstart -k gui/$(id -u)/com.example.wechat-notify-radar
launchctl kickstart -k gui/$(id -u)/com.example.wechat-review
launchctl kickstart -k gui/$(id -u)/com.example.wechat-hermes-gateway

# 检查 Hermes 新版本 / 执行完整隔离验证升级
/opt/homebrew/bin/python3.14 ~/.wechat-notify-radar/hermes_maintenance.py --check
/opt/homebrew/bin/python3.14 ~/.wechat-notify-radar/hermes_maintenance.py --upgrade

# 微信重新扫码配对
~/.local/share/wechat-hermes/venv/bin/python ~/.wechat-notify-radar/weixin_setup.py

# 只读历史反馈评估（不调用模型）
/opt/homebrew/bin/python3.14 ~/.wechat-notify-radar/replay.py --feedback-report
```
