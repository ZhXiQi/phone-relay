# Phone Relay (Raspberry Pi SIM7600 4G SMS & VoIP Gateway)

基于树莓派 + SIM7600 4G 模块 + Asterisk + Linphone 的短信与实时语音通话网关，支持 **Lark / 飞书** 与 **Telegram** 双渠道自由切换。
用于解决美版有锁IPhone，不改卡，无法写eSim卡的问题，只要有网就能以原SIM卡进行收发短信和接打电话

## 功能特性

- **实时语音接听与拨打（含 DTMF 按键）**：通过 Asterisk PJSIP + `chan_audiosocket` 通道驱动桥接 SIM7600 USB PCM（`/dev/ttyUSB4`）与手机/电脑端 Linphone，支持双向 8kHz PCM 实时通话及 `RFC 4733` -> `AT+VTS` 语音菜单按键透传；支持开机按 IMSI 自动匹配移动/联通/电信 VoLTE 配置文件。
- **iOS 原生 PushKit + CallKit 零漏接支持（可选公网 VPS 中转）**：
  - 保留原有局域网 / Tailscale 直连 Linphone（`local` 模式）零改动；
  - 新增公网 IPv4 VPS 中继支持（`vps` / `both` 模式）：树莓派通过现有 Tailscale / WireGuard 主动向 VPS Asterisk 注册（无需家宽公网 IP 或端口映射），iOS 端使用 **Groundwire / Acrobits Softphone / Bria** 连 VPS 即可锁屏原生全屏振铃，并支持一键热切换 `local` / `vps` / `both`（VPS 离线时 `both` 模式自动回退本地唤醒），详见 [vps/README.md](vps/README.md)。
- **iOS 后台唤醒重试 + 拒接识别**：
  - 来电时 `+CLIP` 到达即刻触发，通知与振铃并行下发；按可配置间隔（`0.5–10` 秒，默认 `1` 秒）检测重注册（含同端口刷新）与无 `180 Ringing` 死通道，打开 Linphone 后 1 秒内自动重响；
  - 在 Linphone 上主动拒接（`486`/`603`）时自动挂断 4G 通话并停止重试。
- **PDU 短信收发**：支持中英文长短信拼接、PDU 编解码与历史记录持久化。
- **来电号码显示与归属地**：支持透传真实来电号码与省市/运营商归属地到 Linphone 响铃界面及 Lark/Telegram 通知（本地号段缓存）。
- **骚扰电话拦截**：支持精确号码/号段前缀黑名单（如 `95`、`400`、`170`）、白名单优先放行及在线骚扰标记查询，命中后自动挂断并静默推送拦截记录。
- **Lark / 飞书 & Telegram 双渠道切换**：
  - 支持 `telegram`、`lark`、`both` 三种模式随时切换；
  - 支持 Lark 来电应用内加急提醒（`urgent_app` 可开关）。
- **内置 Web 管理面板**：默认监听 `8088` 端口，支持查看信号/运营商/SIP 状态、发短信、发起呼叫、挂断、切换通知渠道、配置加急/重试间隔/骚扰拦截与一键拉黑。

## 项目结构

```text
.
├── relay.py                 # 宿主机入口（兼容原 /opt/phone-relay/relay.py 启动方式）
├── phone_relay/             # 模块化核心包（纯 Python 标准库，零第三方依赖）
│   ├── config.py            # 配置/历史原子持久化、运行时端口、归属地与骚扰拦截
│   ├── pdu.py               # GSM-7 / UCS-2 编解码与 UDH 多段长短信拆包
│   ├── notify.py            # 纯 urllib.request Lark / Telegram 通知客户端（含 Token 自动刷新）
│   ├── modem.py             # SIM7600 AT 串口控制、热重连、HAT 飞行模式自愈与振铃路由
│   ├── audio_bridge.py      # AudioSocket <-> /dev/ttyUSB4 双向 PCM 桥接与防卡死看门狗
│   └── web.py               # 双栈 Web 管理面板与控制 API（支持可选鉴权与回环隔离）
├── config.example.json      # 配置文件模板（复制为 lark_config.json 使用）
├── lark-bridge/             # Lark/飞书长连接指令监听服务（Node.js WSClient）
│   ├── index.mjs
│   └── package.json
├── asterisk/                # Asterisk SIP 与拨号计划配置
│   ├── extensions.conf
│   └── pjsip.conf.example
├── deploy/                  # OpenWrt init.d 与 systemd 守护服务模板
│   ├── openwrt-phone-relay.init
│   └── lark-bridge.service
├── tests/                   # 单元测试（兼容标准 unittest 与精简 OpenWrt Python）
│   └── test_phone_relay.py
└── vps/                     # 可选：公网 IPv4 VPS 中转部署包（PushKit/CallKit）
    ├── README.md
    ├── setup-vps.sh
    └── asterisk/
        ├── pjsip.conf.example
        ├── extensions.conf
        └── rtp.conf
```

## 快速部署

1. 复制 `config.example.json` 为 `/opt/phone-relay/lark_config.json`（权限 `0600`），填入你的 Lark/Telegram 凭证：
   - **安全建议**：Web 服务内置了 `Host` 白名单（防 DNS 重绑定）与 JSON `Content-Type` / `Origin` 校验（防浏览器 CSRF）；若通过自定义域名访问面板，可将该域名加入 `web_allowed_hosts`，存在公网 IPv6 或不可信局域网时强烈建议配置 `web_auth_token` 开启面板与 API 鉴权。
   - **端口与干线联动提示**：若修改了 `audiosocket_port`（默认 `9092`）、`web_port`（默认 `8088`）或 `vps_trunk_name`（默认 `vps-trunk`），需同步修改 `/etc/asterisk/extensions.conf` 中对应的本地端口与干线名。
   - **HAT 飞行模式引脚**：树莓派 40 针直插 SIM7600 HAT 默认使用 `hat_flight_gpio: 4` 自动拉低解除飞行模式；若使用纯 USB 模块或 GPIO4 接了 1-Wire 传感器，将其设为 `null`（并在 init 脚本设 `HAT_FLIGHT_GPIO=""`）即可禁用。
2. 拷贝 `relay.py` 与整个 `phone_relay/` 目录至 `/opt/phone-relay/`；OpenWrt/树莓派可直接使用 [deploy/openwrt-phone-relay.init](deploy/openwrt-phone-relay.init) 作为开机自启服务。
3. 参考 `asterisk/` 配置 Asterisk（`/etc/asterisk/pjsip.conf` 与 `extensions.conf`）。
4. 启动主服务：`python3 -u /opt/phone-relay/relay.py`。
5. 启动 Lark 长连接桥接（可参考 [deploy/lark-bridge.service](deploy/lark-bridge.service)）：
   ```bash
   cd lark-bridge && npm install
   LARK_APP_ID=xxx LARK_APP_SECRET=xxx node index.mjs
   ```
6. 在 Lark 私聊机器人发送 `/status` 即可自动绑定管理员 `open_id`（`/api/lark_auth` 仅允许本机回环调用）。

> **关于 `both` 双路同振模式的已知说明**：当 VPS 中继在线时，`both` 模式会保持 60 秒连续呼叫以保护 iOS PushKit/CallKit 唤醒窗口不被中途打断——此时若本地直连的 `1001` 原本处于前台在线会同步响铃，但若来电后才从后台打开本地 Linphone，系统不会中途挂断重拨（以免把正在响铃的 iPhone CallKit 掐断）；当 VPS 中继离线时，`both` 模式会自动无缝回退到本地 1 秒重试唤醒循环。

## 使用说明

### 1. 聊天指令（Lark / Telegram 通用）

| 指令 | 说明 | 示例 |
| --- | --- | --- |
| `/help` 或 `/start` | 查看指令帮助与当前渠道 | `/help` |
| `/status` | 查看运营商、4G 信号、Linphone 在线状态及各项开关 | `/status` |
| `/sms <号码> <内容>` | 发送短信（支持中文长短信） | `/sms 10086 101` |
| `/call <号码>` | 发起通话（先振铃 Linphone，接起后拨出） | `/call 13800138000` |
| `/hangup` | 挂断 / 拒接当前通话 | `/hangup` |
| `/channel <模式>` | 切换通知与控制渠道（`telegram` / `lark` / `both`） | `/channel lark` |
| `/sipmode <模式>` | 切换接听路由（`local` 本地 Linphone / `vps` VPS PushKit / `both` 双路同振） | `/sipmode vps` |
| `/urgent <on\|off>` | 开启或关闭 Lark 来电应用内加急提醒 | `/urgent on` |
| `/retry <0.5-10>` | 设置来电重试振铃间隔（单位：秒，默认 `1` 秒，最长 `10` 秒） | `/retry 1` |
| `/spam <on\|off>` | 开启或关闭骚扰电话拦截 | `/spam on` |
| `/block <号码或前缀>` | 加入拦截黑名单（≥7 位精确匹配，<7 位前缀匹配） | `/block 95` |
| `/unblock <号码或前缀>` | 从拦截黑名单移除 | `/unblock 95` |
| `/blocklist` | 查看当前拦截黑名单列表 | `/blocklist` |

### 2. 接听与拨打电话（Linphone）

- **配置 SIP 账号**：在手机或电脑端 Linphone 添加 SIP 账号（用户名 `1001`、密码见 `pjsip.conf`、服务器填树莓派局域网或 Tailscale IP、传输协议推荐 **TCP**（兼容 **UDP**）、端口 **`5060`**）。
- **接听来电**：收到来电时，Lark 会立即发送来电提醒（含归属地，开启加急时会强提醒），同时 Asterisk 呼叫 Linphone；若 iOS 锁屏休眠，收到 Lark 提醒后打开 Linphone，会在设定的 `retry` 间隔内自动重新振铃。
- **拒接来电**：在 Linphone 上直接点挂断/拒接，系统会立即挂断 4G 通话并停止重试。
- **拨打电话**：可在 Linphone 拨号盘直接拨号，或通过 `/call <号码>` / Web 面板发起回拨。

### 3. Web 管理面板

浏览器访问 `http://<树莓派IP>:8088`：
- 顶部栏可一键切换通知渠道、开关「来电加急」与「骚扰拦截」、调整重试间隔、测试通知或挂断通话；
- 页面可直接发短信、发起呼叫、查看最近短信与通话记录，并对记录中的号码一键「填入」或「拉黑」。
