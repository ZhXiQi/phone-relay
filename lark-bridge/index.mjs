import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import * as Lark from '@larksuiteoapi/node-sdk';

const __dirname = path.dirname(fileURLToPath(import.meta.url));

function loadDotEnv(filePath) {
  try {
    if (!fs.existsSync(filePath)) return {};
    const out = {};
    for (const rawLine of fs.readFileSync(filePath, 'utf8').split(/\r?\n/)) {
      const line = rawLine.trim();
      if (!line || line.startsWith('#')) continue;
      const eq = line.indexOf('=');
      if (eq <= 0) continue;
      const key = line.slice(0, eq).trim();
      let val = line.slice(eq + 1).trim();
      if ((val.startsWith('"') && val.endsWith('"')) || (val.startsWith("'") && val.endsWith("'"))) {
        val = val.slice(1, -1);
      }
      out[key] = val;
    }
    return out;
  } catch {
    return {};
  }
}

function loadJsonConfig(filePath) {
  try {
    if (!fs.existsSync(filePath)) return {};
    const parsed = JSON.parse(fs.readFileSync(filePath, 'utf8'));
    return parsed && typeof parsed === 'object' ? parsed : {};
  } catch {
    return {};
  }
}

const localEnv = {
  ...loadDotEnv('/opt/phone-relay/.env'),
  ...loadDotEnv(path.join(__dirname, '.env')),
};
const cfgFile = process.env.PHONE_RELAY_CONFIG_FILE || localEnv.PHONE_RELAY_CONFIG_FILE || '/opt/phone-relay/lark_config.json';
const fileCfg = loadJsonConfig(cfgFile);

const APP_ID = process.env.LARK_APP_ID || localEnv.LARK_APP_ID || fileCfg.lark_app_id || '';
const APP_SECRET = process.env.LARK_APP_SECRET || localEnv.LARK_APP_SECRET || fileCfg.lark_app_secret || '';
const defaultPort = fileCfg.web_port || 8088;
const RELAY_BASE = process.env.RELAY_BASE || localEnv.RELAY_BASE || `http://127.0.0.1:${defaultPort}`;
const WEB_AUTH_TOKEN = process.env.WEB_AUTH_TOKEN || localEnv.WEB_AUTH_TOKEN || fileCfg.web_auth_token || '';

if (!APP_ID || !APP_SECRET) {
  console.error('Missing LARK_APP_ID or LARK_APP_SECRET (set env vars, .env, or /opt/phone-relay/lark_config.json).');
  process.exit(1);
}

const rawDomain = process.env.LARK_DOMAIN || localEnv.LARK_DOMAIN || fileCfg.lark_domain || 'lark';
const DOMAIN = /feishu/i.test(rawDomain) ? Lark.Domain.Feishu : Lark.Domain.Lark;

const client = new Lark.Client({
  appId: APP_ID,
  appSecret: APP_SECRET,
  domain: DOMAIN,
});

const seenMsgIds = new Set();

async function relayFetch(apiPath, options = {}) {
  const { timeoutMs, ...fetchOpts } = options;
  const headers = { 'Content-Type': 'application/json', ...(fetchOpts.headers || {}) };
  if (WEB_AUTH_TOKEN && !headers.Authorization) {
    headers.Authorization = `Bearer ${WEB_AUTH_TOKEN}`;
  }
  const res = await fetch(`${RELAY_BASE}${apiPath}`, {
    ...fetchOpts,
    headers,
    signal: AbortSignal.timeout(timeoutMs || 15000),
  });
  const text = await res.text();
  let data = {};
  try {
    data = text ? JSON.parse(text) : {};
  } catch {
    throw new Error(`Relay HTTP ${res.status}: ${text.slice(0, 120) || 'invalid JSON'}`);
  }
  if (!res.ok && data.ok === undefined && data.allowed === undefined) {
    throw new Error(data.error || `Relay HTTP ${res.status}`);
  }
  return data;
}

async function replyText(messageId, chatId, text) {
  try {
    if (messageId) {
      await client.im.message.reply({
        path: { message_id: messageId },
        data: { content: JSON.stringify({ text }), msg_type: 'text' },
      });
    } else if (chatId) {
      await client.im.message.create({
        params: { receive_id_type: 'chat_id' },
        data: { receive_id: chatId, content: JSON.stringify({ text }), msg_type: 'text' },
      });
    }
  } catch (err) {
    console.error('Lark reply error:', err?.message || err);
  }
}

const eventDispatcher = new Lark.EventDispatcher({}).register({
  'im.message.receive_v1': async (data) => {
    const msg = data?.message;
    const senderId = data?.sender?.sender_id?.open_id;
    if (!msg?.message_id || !senderId) return;
    if (seenMsgIds.has(msg.message_id)) return;
    seenMsgIds.add(msg.message_id);
    if (seenMsgIds.size > 1000) seenMsgIds.delete(seenMsgIds.values().next().value);

    if (msg.message_type !== 'text') return;
    let text = '';
    try {
      text = JSON.parse(msg.content || '{}').text || '';
    } catch {
      return;
    }
    text = text.replace(/@_user_\d+\s*/g, '').trim();
    if (!text) return;

    try {
      const auth = await relayFetch('/api/lark_auth', {
        method: 'POST',
        body: JSON.stringify({ open_id: senderId }),
      });
      if (!auth.allowed) {
        console.warn('Unauthorized Lark open_id:', senderId);
        return;
      }

      const chMatch = text.match(/^\/channel\s+(telegram|lark|both)$/i);
      if (chMatch) {
        const ch = chMatch[1].toLowerCase();
        const r = await relayFetch('/api/channel', {
          method: 'POST',
          body: JSON.stringify({ channel: ch }),
        });
        await replyText(msg.message_id, msg.chat_id, r.ok ? `✅ 通知渠道已切换为：${ch}` : `❌ 切换失败：${r.error}`);
        return;
      }

      const smMatch = text.match(/^\/sipmode\s+(local|vps|both)$/i);
      if (smMatch) {
        const sip_mode = smMatch[1].toLowerCase();
        const r = await relayFetch('/api/sip_mode', {
          method: 'POST',
          body: JSON.stringify({ sip_mode }),
        });
        const labels = { local: '本地直连 (Linphone)', vps: 'VPS PushKit (CallKit)', both: '双路同振 (本地+VPS)' };
        await replyText(msg.message_id, msg.chat_id, r.ok ? `✅ SIP 路由已切换为：${sip_mode}（${labels[sip_mode]}）` : `❌ 切换失败：${r.error}`);
        return;
      }

      const urgMatch = text.match(/^\/urgent\s+(on|off)$/i);
      if (urgMatch) {
        const urgent = urgMatch[1].toLowerCase() === 'on';
        const r = await relayFetch('/api/urgent', {
          method: 'POST',
          body: JSON.stringify({ urgent }),
        });
        await replyText(msg.message_id, msg.chat_id, r.ok ? `✅ Lark 来电加急已${urgent ? '开启' : '关闭'}` : `❌ 设置失败：${r.error}`);
        return;
      }

      const retMatch = text.match(/^\/retry\s+(\d+(?:\.\d+)?)$/i);
      if (retMatch) {
        const seconds = Math.max(0.5, Math.min(10, Number(retMatch[1])));
        const r = await relayFetch('/api/ring_retry', {
          method: 'POST',
          body: JSON.stringify({ seconds }),
        });
        await replyText(msg.message_id, msg.chat_id, r.ok ? `✅ 来电重试振铃间隔已设为：${r.ring_retry_sec} 秒` : `❌ 设置失败：${r.error}`);
        return;
      }

      const spamMatch = text.match(/^\/spam\s+(on|off)$/i);
      if (spamMatch) {
        const enabled = spamMatch[1].toLowerCase() === 'on';
        const r = await relayFetch('/api/spam', {
          method: 'POST',
          body: JSON.stringify({ enabled }),
        });
        await replyText(msg.message_id, msg.chat_id, r.ok ? `✅ 骚扰电话拦截已${enabled ? '开启' : '关闭'}` : `❌ 设置失败：${r.error}`);
        return;
      }

      const blkMatch = text.match(/^\/block\s+(\+?[\d*#(). -]{2,32})$/i);
      if (blkMatch) {
        const number = blkMatch[1].replace(/[ ().-]/g, '');
        const r = await relayFetch('/api/spam', {
          method: 'POST',
          body: JSON.stringify({ action: 'add', number }),
        });
        await replyText(msg.message_id, msg.chat_id, r.ok ? `🛡️ 已加入拦截黑名单：${number}` : `❌ 操作失败：${r.error}`);
        return;
      }

      const ublkMatch = text.match(/^\/unblock\s+(\+?[\d*#(). -]{2,32})$/i);
      if (ublkMatch) {
        const number = ublkMatch[1].replace(/[ ().-]/g, '');
        const r = await relayFetch('/api/spam', {
          method: 'POST',
          body: JSON.stringify({ action: 'remove', number }),
        });
        await replyText(msg.message_id, msg.chat_id, r.ok ? `✅ 已移出黑名单：${number}` : `❌ 操作失败：${r.error}`);
        return;
      }

      if (/^\/blocklist$/i.test(text)) {
        const d = await relayFetch('/api/status');
        const bl = d.blocked_numbers || [];
        await replyText(msg.message_id, msg.chat_id, '🛡️ 当前黑名单：\n' + (bl.length ? bl.join('\n') : '（空）'));
        return;
      }

      if (/^\/(start|help)$/i.test(text)) {
        await replyText(
          msg.message_id,
          msg.chat_id,
          [
            `📱 树莓派 4G 电话/短信助手（当前渠道: ${auth.channel || 'lark'}）：`,
            '/sms +号码 内容 — 发送短信',
            '/call +号码 — 呼叫（先振铃你的 SIP 客户端，接起后拨出）',
            '/hangup — 挂断/拒接当前通话',
            '/status — 查看信号、运营商与 SIP/VPS 状态',
            '/channel telegram|lark|both — 切换通知渠道',
            '/sipmode local|vps|both — 切换 SIP 路由（本地 Linphone / VPS PushKit / 双路同振）',
            '/urgent on|off — 开启或关闭来电加急',
            '/retry <0.5-10> — 设置来电重试振铃间隔（秒，默认 1s，最长 10s）',
            '/spam on|off — 开启或关闭骚扰电话拦截',
            '/block <号码或前缀> — 加入拦截黑名单',
            '/unblock <号码或前缀> — 移出黑名单',
            '/blocklist — 查看黑名单列表',
          ].join('\n')
        );
        return;
      }

      if (/^\/status$/i.test(text)) {
        const d = await relayFetch('/api/status');
        const map = { idle: '空闲', ringing: '振铃中...', active: '通话中' };
        const sipMode = d.sip_mode || 'local';
        const rttTxt = d.vps_trunk_rtt_ms != null ? ` · ${Math.round(d.vps_trunk_rtt_ms)}ms` : '';
        const vpsTxt = d.vps_trunk_online ? `在线 (PushKit${rttTxt})` : (d.vps_trunk_configured ? '离线' : '未配置');
        const sipTxt = d.sip_online ? '在线' : (sipMode === 'vps' ? '未启用 (仅走 VPS)' : (sipMode === 'both' && d.vps_trunk_online ? '未连接 (已走 VPS)' : '离线'));
        const pcmWarn = d.pcm_8k_ok === false ? ' ⚠️(PCM锁在16kHz)' : '';
        const modemTxt = d.pcm_resetting ? '正在刷新语音通道（约35秒自动恢复） 🔄' : (d.modem_online === false ? '离线 ⚠️' : ((d.operator || '未知') + pcmWarn));
        await replyText(
          msg.message_id,
          msg.chat_id,
          `📡 运营商：${modemTxt}\n📶 信号：${d.csq || '-'}\n📞 本地 SIP (1001)：${sipTxt}\n☁️ VPS 中继：${vpsTxt}\n🔀 SIP 路由：${sipMode}\n☎️ 通话状态：${map[d.call_state] || d.call_state}\n🔔 通知渠道：${d.notify_channel || 'lark'}\n⚡ 来电加急：${d.lark_urgent_call !== false ? '开启' : '关闭'}\n🔁 重试间隔：${d.ring_retry_sec ?? 1} 秒\n🛡️ 骚扰拦截：${d.spam_block_enabled !== false ? '开启' : '关闭'}（黑名单 ${(d.blocked_numbers || []).length} 条）`
        );
        return;
      }

      if (auth.channel === 'telegram') {
        await replyText(msg.message_id, msg.chat_id, 'ℹ️ 当前模式为 telegram（发送 /channel lark 或 /channel both 可启用 Lark 控制）');
        return;
      }

      const smsMatch = text.match(/^\/sms\s+(\+?[\d*#(). -]{3,})\s+([\s\S]+)$/i);
      if (smsMatch) {
        const num = smsMatch[1].replace(/[ ().-]/g, '');
        const content = smsMatch[2].trim();
        await replyText(msg.message_id, msg.chat_id, `⏳ 正在发送短信至 ${num}...`);
        const r = await relayFetch('/api/sms', {
          method: 'POST',
          body: JSON.stringify({ number: num, text: content }),
          timeoutMs: 60000,
        });
        await replyText(msg.message_id, msg.chat_id, r.ok ? `✅ 短信已发送至 ${num}` : `❌ 发送失败：${r.error || '未知错误'}`);
        return;
      }

      const callMatch = text.match(/^\/call\s+(\+?[\d*#(). -]{3,})$/i);
      if (callMatch) {
        const num = callMatch[1].replace(/[ ().-]/g, '');
        const r = await relayFetch('/api/call', {
          method: 'POST',
          body: JSON.stringify({ number: num }),
        });
        await replyText(msg.message_id, msg.chat_id, r.ok ? `📞 正在振铃你的 ${r.target || 'SIP 客户端'}，接起后将拨打 ${num}...` : `❌ 呼叫失败：${r.error || '未知错误'}`);
        return;
      }

      if (/^\/hangup$/i.test(text)) {
        const r = await relayFetch('/api/hangup', { method: 'POST', body: '{}' });
        await replyText(msg.message_id, msg.chat_id, r.ok ? '📵 已发送挂断指令' : `❌ 挂断失败：${r.error || '未知错误'}`);
        return;
      }
    } catch (err) {
      console.error('Command error:', err);
      await replyText(msg.message_id, msg.chat_id, `⚠️ 执行出错：${err?.message || err}`);
    }
  },
});

const wsClient = new Lark.WSClient({
  appId: APP_ID,
  appSecret: APP_SECRET,
  domain: DOMAIN,
  loggerLevel: Lark.LoggerLevel.info,
});

wsClient.start({ eventDispatcher });
console.log('Phone Relay Lark WSClient started.');
