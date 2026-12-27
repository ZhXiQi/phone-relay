#!/usr/bin/env bash
set -euo pipefail

# =============================================================================
# Phone Relay 公网 IPv4 VPS 一键初始化脚本（Ubuntu / Debian）
# 功能：安装 Asterisk + fail2ban + 生成 TLS 证书 + 配置最小化 UFW 防火墙
# =============================================================================

if [ "${EUID:-$(id -u)}" -ne 0 ]; then
  echo "请使用 root 权限运行: sudo bash $0"
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
SIP_DOMAIN="${SIP_DOMAIN:-}"
ALLOW_UDP_5060="${ALLOW_UDP_5060:-no}"
ALLOW_TCP_5060="${ALLOW_TCP_5060:-yes}"
ALLOW_TLS_5061="${ALLOW_TLS_5061:-yes}"

echo "[1/5] 安装 Asterisk、UFW、fail2ban 与 OpenSSL..."
apt-get update -y
DEBIAN_FRONTEND=noninteractive apt-get install -y asterisk ufw fail2ban openssl

echo "[2/5] 准备 SIP TLS 证书目录 (/etc/asterisk/keys)..."
mkdir -p /etc/asterisk/keys
if [ -n "$SIP_DOMAIN" ] && [ -f "/etc/letsencrypt/live/${SIP_DOMAIN}/fullchain.pem" ]; then
  ln -sf "/etc/letsencrypt/live/${SIP_DOMAIN}/fullchain.pem" /etc/asterisk/keys/fullchain.pem
  ln -sf "/etc/letsencrypt/live/${SIP_DOMAIN}/privkey.pem" /etc/asterisk/keys/privkey.pem
  echo "已关联 Let's Encrypt 证书: ${SIP_DOMAIN}"
elif [ ! -f /etc/asterisk/keys/fullchain.pem ] || [ ! -f /etc/asterisk/keys/privkey.pem ]; then
  CN="${SIP_DOMAIN:-$(curl -4 -fsS --max-time 4 https://api.ipify.org 2>/dev/null || hostname)}"
  openssl req -x509 -newkey rsa:2048 -nodes -days 3650 \
    -keyout /etc/asterisk/keys/privkey.pem \
    -out /etc/asterisk/keys/fullchain.pem \
    -subj "/CN=${CN}"
  echo "已生成自签名 TLS 证书 (CN=${CN})。如使用域名，强烈建议后续改为 Let's Encrypt 证书。"
fi
chown -R asterisk:asterisk /etc/asterisk/keys
chmod 600 /etc/asterisk/keys/privkey.pem

echo "[3/5] 备份并写入 Asterisk 配置模板..."
TS="$(date +%Y%m%d%H%M%S)"
for f in pjsip.conf extensions.conf rtp.conf; do
  if [ -f "/etc/asterisk/${f}" ] && [ ! -f "/etc/asterisk/${f}.orig" ]; then
    cp -a "/etc/asterisk/${f}" "/etc/asterisk/${f}.orig"
  fi
done

if [ ! -f /etc/asterisk/pjsip.conf ] || grep -q "CHANGE_ME_" /etc/asterisk/pjsip.conf 2>/dev/null; then
  cp "${SCRIPT_DIR}/asterisk/pjsip.conf.example" /etc/asterisk/pjsip.conf
  chown root:asterisk /etc/asterisk/pjsip.conf
  chmod 640 /etc/asterisk/pjsip.conf
  echo "已复制 /etc/asterisk/pjsip.conf（请务必替换其中的 CHANGE_ME_* 占位符后再启动）"
else
  cp "${SCRIPT_DIR}/asterisk/pjsip.conf.example" "/etc/asterisk/pjsip.conf.example.${TS}"
  echo "检测到已有 /etc/asterisk/pjsip.conf，未覆盖，已将新模板保存为 /etc/asterisk/pjsip.conf.example.${TS}"
fi

cp "${SCRIPT_DIR}/asterisk/extensions.conf" /etc/asterisk/extensions.conf
cp "${SCRIPT_DIR}/asterisk/rtp.conf" /etc/asterisk/rtp.conf
chown root:asterisk /etc/asterisk/extensions.conf /etc/asterisk/rtp.conf
chmod 644 /etc/asterisk/extensions.conf /etc/asterisk/rtp.conf

echo "[4/5] 配置 fail2ban 防 SIP 暴力扫描..."
cat > /etc/fail2ban/jail.d/asterisk-phone-relay.conf <<'EOF'
[asterisk]
enabled = true
filter = asterisk
port = 5060,5061
logpath = /var/log/asterisk/messages
maxretry = 5
findtime = 600
bantime = 86400
EOF
systemctl enable --now fail2ban || true
systemctl restart fail2ban || true

echo "[5/5] 配置 UFW 防火墙规则..."
ufw allow OpenSSH || ufw allow 22/tcp
# 允许 Tailscale / WireGuard 隧道内访问全部 SIP/RTP 端口（树莓派中继干线使用）
ufw allow in on tailscale0 to any port 5060 proto udp || true
ufw allow in on tailscale0 to any port 5060 proto tcp || true
ufw allow in on tailscale0 to any port 10000:10100 proto udp || true
ufw allow in on wg0 to any port 5060 proto udp || true
ufw allow in on wg0 to any port 5060 proto tcp || true
ufw allow in on wg0 to any port 10000:10100 proto udp || true

if [ "$ALLOW_TLS_5061" = "yes" ]; then
  ufw allow 5061/tcp
fi
if [ "$ALLOW_TCP_5060" = "yes" ]; then
  ufw allow 5060/tcp
fi
if [ "$ALLOW_UDP_5060" = "yes" ]; then
  ufw allow 5060/udp
fi
ufw allow 10000:10100/udp

echo ""
echo "================================================================="
echo "初始化完成！请继续执行以下步骤："
echo "1. 编辑 /etc/asterisk/pjsip.conf，替换以下占位符："
echo "   - CHANGE_ME_VPS_PUBLIC_IP"
echo "   - CHANGE_ME_CLIENT_STRONG_PASSWORD"
echo "   - CHANGE_ME_TRUNK_STRONG_PASSWORD"
echo "2. 如尚未启用 UFW，确认 SSH 端口无误后执行: ufw enable"
echo "3. 重启 Asterisk 并验证："
echo "   systemctl enable --now asterisk && systemctl restart asterisk"
echo "   asterisk -rx 'pjsip show transports'"
echo "   asterisk -rx 'pjsip show endpoints'"
echo "================================================================="
