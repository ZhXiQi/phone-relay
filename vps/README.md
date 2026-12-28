# 公网 IPv4 VPS 中转部署指南（iOS 原生 PushKit + CallKit 零漏接方案）

本方案在**完全保留原有局域网 / Tailscale 直连 Linphone 能力**的基础上，增加一台低配公网 IPv4 VPS 作为 SIP 中继节点，用于对接 **Groundwire / Acrobits Softphone / Bria** 等自带云端 VoIP Push 网关（SIPIS）的 iOS 客户端，实现锁屏/杀后台状态下的 **iOS 原生 PushKit + CallKit 全屏来电**。

## 架构概览

```text
4G 呼入 / 呼出
   │
   ▼
[SIM7600G-H + 树莓派 relay.py + Asterisk]
   ├── 模式 local : 直接呼叫局域网 / Tailscale 内的 Linphone (PJSIP/1001)
   ├── 模式 vps   : 经 Tailscale / WireGuard 加密隧道 -> [公网 VPS Asterisk]
   │                                                       │ (TLS 5061 / TCP 5060)
   │                                                       ▼
   │                                          [Acrobits SIPIS 云端 Push 网关]
   │                                                       │ (Apple PushKit VoIP Push)
   │                                                       ▼
   │                                        [iPhone Groundwire / Acrobits (CallKit)]
   └── 模式 both  : 本地 1001 与 VPS PushKit 双路同振（先接起者通话，另一路自动取消）
```

> **核心优势**：树莓派通过现有 **Tailscale 或 WireGuard** 主动向 VPS 发起 `REGISTER` 注册（`vps-trunk` -> `pi-trunk`），**树莓派无需公网 IP、无需光猫/主路由端口映射**，移动 CGNAT 家宽也能 100% 稳定运行。

---

## 第一步：打通 VPS 与树莓派内网隧道

任选其一（推荐与你树莓派当前已运行的方案一致）：

- **方案 1（最省事）：Tailscale**
  - 在 VPS 上安装并登录同一个 Tailscale 账号：
    ```bash
    curl -fsSL https://tailscale.com/install.sh | sh
    tailscale up
    tailscale ip -4   # 记下 VPS 的 Tailscale IP（如 100.x.y.z）
    ```
- **方案 2：WireGuard**
  - 将 VPS 加入树莓派现有的 `wg0`（`10.10.10.0/24`）网段，记下 VPS 的 `wg0` IP（如 `10.10.10.2`）。

确保树莓派上可以 `ping <VPS_VPN_IP>` 通畅。

---

## 第二步：部署 VPS 侧 Asterisk

将本仓库的 `vps/` 目录拷贝到 Ubuntu / Debian VPS 上执行：

```bash
chmod +x vps/setup-vps.sh
sudo bash vps/setup-vps.sh
```

> 若你有域名指向该 VPS，建议先用 `certbot certonly --standalone -d sip.example.com` 签发 Let's Encrypt 证书，再执行 `sudo SIP_DOMAIN=sip.example.com bash vps/setup-vps.sh`。

然后编辑 VPS 上的 `/etc/asterisk/pjsip.conf`，替换占位符：
- `CHANGE_ME_VPS_PUBLIC_IP`：VPS 公网 IPv4
- `CHANGE_ME_CLIENT_STRONG_PASSWORD`：给主手机分机 `1001`（iOS Groundwire/Acrobits）使用的强密码
- `CHANGE_ME_CLIENT2_STRONG_PASSWORD`：给第二部手机分机 `1002`（如安卓 Linphone/Groundwire）使用的强密码（双机并发振铃、互不踢下线、先接起者通话）
- `CHANGE_ME_TRUNK_STRONG_PASSWORD`：给树莓派 `vps-trunk` 注册使用的强密码

启动并验证 VPS Asterisk：

```bash
sudo systemctl enable --now asterisk
sudo systemctl restart asterisk
sudo asterisk -rx "pjsip show transports"
sudo asterisk -rx "pjsip show endpoints"
```

---

## 第三步：启用树莓派侧 `vps-trunk`

1. 参考仓库中的 [asterisk/pjsip.conf.example](../asterisk/pjsip.conf.example)，取消末尾 **`[vps-trunk]`** 整段注释，并填入：
   - `CHANGE_ME_VPS_VPN_IP`：VPS 的 Tailscale IP 或 WireGuard IP（**走隧道内网 IP，不走公网**）
   - `CHANGE_ME_TRUNK_STRONG_PASSWORD`：与 VPS `pi-trunk-auth` 一致的密码
2. 同步仓库最新的 [asterisk/extensions.conf](../asterisk/extensions.conf)（新增了 `[from-vps]`、`[ring-vps]`、`[ring-both]` 上下文，原有 `[from-sip]`、`[ring-1001]` 完全不变）。
3. 重启树莓派 Asterisk 并检查注册状态：
   ```bash
   /etc/init.d/asterisk restart
   asterisk -rx "pjsip show registrations"   # 应看到 vps-trunk 状态为 Registered
   asterisk -rx "pjsip show contacts"        # 应看到 vps-trunk 状态为 Avail
   ```

---

## 第四步：配置 iOS 端 Groundwire / Acrobits Softphone

在 App Store 安装 **Groundwire**（推荐）或 **Acrobits Softphone**，添加 Generic SIP 账号：

| 配置项 | 推荐值 |
| --- | --- |
| **Username** | `1001` |
| **Password** | VPS `1001-auth` 的强密码 |
| **Domain** | VPS 公网 IPv4 或域名 |
| **Port / Transport** | **TLS `5061`**（使用 Let's Encrypt 域名证书时强烈推荐）或 **TCP `5060`** |
| **Incoming Calls** | 设为 **Push Notifications**（开启 PushKit + CallKit 原生来电） |
| **Expires** | `3600`（配合 VPS AOR 的 `default_expiration=3600`） |

登录成功后，在 VPS 上执行 `asterisk -rx "pjsip show contacts"` 应能看到来自 Acrobits SIPIS 网关的在线 Contact（即使把 iPhone 锁屏/上滑杀掉 App，该 Contact 依然保持 `Avail`）。

---

## 第五步：切换树莓派路由模式（无需改代码，热切换）

在 **Web 管理面板**（顶部「SIP 路由」下拉框），或在 **Lark / Telegram** 发送指令即可随时热切换：

- `/sipmode local` — 仅走原有本地/Tailscale 直连 Linphone（默认，与旧版本行为 100% 一致）
- `/sipmode vps` — 走公网 VPS PushKit + CallKit（iOS 锁屏原生秒响，Lark 仅做辅助通知/短信/记录）
- `/sipmode both` — 本地 Linphone + VPS PushKit 双路同振（适合电脑常驻开着 Linphone + 手机装 Groundwire 同时接听；注意当 VPS 在线时为保护 PushKit/CallKit 60 秒连续唤醒窗口，不会中途挂断重拨本地冻结客户端，而当 VPS 断线时会自动回退到本地 1 秒重试唤醒）

发送 `/status` 可实时查看 `Linphone` 与 `VPS 中继` 两条链路的在线状态。

---

## 安全加固建议（公网暴露必看）

1. **优先 TLS 5061，关闭公网 UDP 5060**：`setup-vps.sh` 默认已关闭公网 UDP 5060，仅开放 TLS 5061 + TCP 5060 + RTP `10000-10100/udp`。若使用 TLS 正常，可进一步 `ufw delete allow 5060/tcp`。
2. **可选：仅放行 Acrobits SIPIS IP 段**：如果你只通过 Groundwire/Acrobits Push 模式接听，可以在 UFW/云安全组上将 5061/5060 入站进一步限制为 Acrobits 官方 SIPIS 出口网段及你自己的常用 IP。
3. **保留 `fail2ban`**：`setup-vps.sh` 已启用 `/etc/fail2ban/jail.d/asterisk-phone-relay.conf`，5 次认证失败自动封禁 24 小时。
4. **强密码**：`1001-auth` 和 `pi-trunk-auth` 务必使用 20 位以上随机密码（如 `openssl rand -base64 24`）。
