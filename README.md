# Phone Relay (Raspberry Pi SIM7600 4G SMS & VoIP Gateway)

基于树莓派 + SIM7600 4G 模块 + Asterisk + Linphone 的短信与实时语音通话网关，支持 **Lark / 飞书** 与 **Telegram** 双渠道自由切换。
用于解决美版有锁IPhone，不改卡，无法写eSim卡的问题，只要有网就能以原SIM卡进行收发短信和接打电话

## 功能特性

- **实时语音接听与拨打**：通过 Asterisk PJSIP + AudioSocket 桥接 SIM7600 USB PCM（`/dev/ttyUSB4`）与手机/电脑端 Linphone，支持双向 8kHz PCM 实时通话。
- **iOS 后台唤醒重试 + 拒接识别**：
  - 来电时按可配置间隔（`1–10` 秒，默认 `2` 秒）检测并自动重试振铃，解决 iOS 后台冻结后打开 Linphone 即可立刻接通；
  - 在 Linphone 上主动拒接（`486`/`603`）时自动挂断 4G 通话并停止重试。
- **PDU 短信收发**：支持中英文长短信拼接、PDU 编解码与历史记录持久化。
- **Lark / 飞书 & Telegram 双渠道切换**：
  - 支持 `telegram`、`lark`、`both` 三种模式随时切换；
  - 支持 Lark 来电应用内加急提醒（`urgent_app` 可开关）；
  - 支持聊天指令：`/sms`、`/call`、`/hangup`、`/status`、`/channel`、`/urgent`、`/retry`。
- **内置 Web 管理面板**：默认监听 `8088` 端口，支持查看信号/运营商/SIP 状态、发短信、发起呼叫、挂断、切换通知渠道与参数。

## 项目结构

```text
.
├── relay.py                 # 宿主机核心：SIM7600 AT/PDU 控制、AudioSocket 语音桥接、Web 面板与通知
├── config.example.json      # 配置文件模板（复制为 lark_config.json / config.json 使用）
├── lark-bridge/             # Lark/飞书长连接指令监听服务（Node.js WSClient）
│   ├── index.mjs
│   └── package.json
└── asterisk/                # Asterisk SIP 与拨号计划配置
    ├── extensions.conf
    └── pjsip.conf.example
```

## 快速部署

1. 复制 `config.example.json` 为 `/opt/phone-relay/lark_config.json`（权限 `0600`），填入你的 Lark/Telegram 凭证。
2. 参考 `asterisk/` 配置 Asterisk（`/etc/asterisk/pjsip.conf` 与 `extensions.conf`）。
3. 启动主服务：`python3 -u /opt/phone-relay/relay.py`。
4. 启动 Lark 长连接桥接：
   ```bash
   cd lark-bridge && npm install
   LARK_APP_ID=xxx LARK_APP_SECRET=xxx node index.mjs
   ```
5. 在 Lark 私聊机器人发送 `/status` 即可自动绑定管理员 `open_id`。
