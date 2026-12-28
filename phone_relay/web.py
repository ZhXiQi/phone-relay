import base64
import hmac
import json
import math
import re
import socket
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .config import (
    get_runtime_settings,
    get_sip_mode,
    get_web_allowed_hosts,
    get_web_auth_token,
    load_history,
    load_lark_config,
    safe_ring_retry_sec,
    update_lark_config,
)
from .modem import ModemController
from .notify import tg_send

MAX_POST_BODY_BYTES = 65536
LOOPBACK_ADDRS = {"127.0.0.1", "::1", "::ffff:127.0.0.1"}

WEB_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>树莓派 4G 电话/短信网关</title>
<style>
  :root { --bg:#0f172a; --card:#1e293b; --border:#334155; --text:#f1f5f9; --muted:#94a3b8; --accent:#38bdf8; --ok:#22c55e; --warn:#f59e0b; --err:#ef4444; }
  * { box-sizing:border-box; }
  body { margin:0; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif; background:var(--bg); color:var(--text); padding:16px; }
  .wrap { max-width:920px; margin:0 auto; }
  h1 { font-size:20px; margin:0 0 14px; display:flex; justify-content:space-between; align-items:center; gap:8px; flex-wrap:wrap; }
  .grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(155px,1fr)); gap:12px; margin-bottom:16px; }
  .card { background:var(--card); border:1px solid var(--border); border-radius:12px; padding:14px; }
  .label { font-size:12px; color:var(--muted); margin-bottom:6px; }
  .val { font-size:16px; font-weight:600; word-break:break-all; }
  .ok { color:var(--ok); } .warn { color:var(--warn); } .err { color:var(--err); } .muted { color:var(--muted); }
  .panels { display:grid; grid-template-columns:repeat(auto-fit,minmax(280px,1fr)); gap:12px; margin-bottom:16px; }
  input,textarea,button { width:100%; border-radius:8px; border:1px solid var(--border); background:#0f172a; color:var(--text); padding:10px; font-size:14px; margin-top:8px; }
  textarea { min-height:74px; resize:vertical; }
  button { background:var(--accent); color:#0f172a; font-weight:600; border:none; cursor:pointer; }
  button:disabled { opacity:0.55; cursor:not-allowed; }
  button.sec { background:#334155; color:var(--text); width:auto; padding:6px 12px; margin:0; font-size:13px; }
  .chips { display:flex; flex-wrap:wrap; gap:6px; margin-top:8px; }
  .chip { display:inline-flex; align-items:center; gap:6px; background:#0f172a; border:1px solid var(--border); border-radius:999px; padding:3px 10px; font-size:12px; }
  .chip button { width:auto; margin:0; padding:0 4px; background:transparent; color:var(--err); font-size:13px; }
  .item { padding:10px 0; border-bottom:1px solid var(--border); display:flex; justify-content:space-between; gap:10px; align-items:flex-start; }
  .item:last-child { border-bottom:none; }
  .badge { font-size:11px; padding:2px 7px; border-radius:999px; background:#334155; margin-right:6px; }
  .b-in { background:#0369a1; } .b-out { background:#15803d; } .b-miss { background:#b91c1c; }
  .msg { margin-top:4px; font-size:14px; white-space:pre-wrap; }
  .toast { position:fixed; bottom:18px; right:18px; background:#0284c7; color:#fff; padding:10px 14px; border-radius:8px; display:none; font-size:14px; z-index:50; }
</style>
</head>
<body>
<div class="wrap">
  <h1>
    <span>📱 树莓派 4G 电话/短信网关</span>
    <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;">
      <select id="channelSel" onchange="setChannel()" style="width:auto;margin:0;padding:6px 10px;background:#334155;color:#f1f5f9;border:1px solid #475569;border-radius:8px;font-size:13px;">
        <option value="both">渠道: 双通 (Lark+TG)</option>
        <option value="lark">渠道: 仅 Lark</option>
        <option value="telegram">渠道: 仅 Telegram</option>
      </select>
      <select id="sipModeSel" onchange="setSipMode()" style="width:auto;margin:0;padding:6px 10px;background:#334155;color:#f1f5f9;border:1px solid #475569;border-radius:8px;font-size:13px;">
        <option value="local">SIP: 本地直连 (Linphone)</option>
        <option value="vps">SIP: VPS PushKit (CallKit)</option>
        <option value="both">SIP: 双路同振 (本地+VPS)</option>
      </select>
      <label style="display:flex;align-items:center;gap:4px;font-size:13px;color:var(--muted);cursor:pointer;">
        <input type="checkbox" id="urgentChk" onchange="setUrgent()" style="width:auto;margin:0;"> 来电加急
      </label>
      <label style="display:flex;align-items:center;gap:4px;font-size:13px;color:var(--muted);cursor:pointer;">
        <input type="checkbox" id="spamChk" onchange="setSpam()" style="width:auto;margin:0;"> 骚扰拦截
      </label>
      <label style="display:flex;align-items:center;gap:4px;font-size:13px;color:var(--muted);">
        重试(s)
        <input type="number" id="retrySec" min="0.5" max="10" step="0.5" onchange="setRetry()" style="width:56px;margin:0;padding:4px 6px;background:#334155;color:#f1f5f9;border:1px solid #475569;border-radius:8px;font-size:13px;">
      </label>
      <button class="sec" onclick="testTg()">测试通知</button>
      <button class="sec" onclick="hangupCall()">挂断</button>
      <button class="sec" onclick="loadStatus()">刷新</button>
    </div>
  </h1>
  <div class="grid">
    <div class="card"><div class="label">运营商 / 网络</div><div class="val" id="cops">-</div></div>
    <div class="card"><div class="label">4G 信号 (CSQ)</div><div class="val" id="csq">-</div></div>
    <div class="card"><div class="label">本地直连 (SIP 1001)</div><div class="val" id="sip">-</div></div>
    <div class="card"><div class="label">VPS 中继 (PushKit)</div><div class="val" id="vps">-</div></div>
    <div class="card"><div class="label">当前通话状态</div><div class="val" id="call">-</div></div>
  </div>
  <div class="panels">
    <div class="card">
      <div class="label">发送短信</div>
      <input id="smsNum" placeholder="手机号，例如 13800138000">
      <textarea id="smsText" placeholder="短信内容（支持中文长短信）"></textarea>
      <button id="smsBtn" onclick="sendSms()">发送短信</button>
    </div>
    <div class="card">
      <div class="label">发起通话（先振铃 SIP 客户端）</div>
      <input id="callNum" placeholder="要拨打的号码">
      <button id="callBtn" onclick="makeCall()">呼叫对方</button>
      <p style="font-size:12px;color:var(--muted);margin:10px 0 0;">点击后会按当前 SIP 路由（Linphone 或 VPS PushKit/Groundwire）先响铃，接起后自动通过 4G 卡拨出；也可直接在 SIP 客户端拨号盘拨号。</p>
    </div>
  </div>
  <div class="card" style="margin-bottom:16px;">
    <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
      <div class="label" style="margin:0;">拦截黑名单（≥7位精确匹配，&lt;7位前缀匹配）</div>
      <div style="display:flex;gap:6px;align-items:center;">
        <input id="blkInput" placeholder="输入号码或号段前缀 (如 95)" style="width:190px;margin:0;padding:5px 8px;font-size:13px;">
        <button class="sec" onclick="addBlockManual()">添加</button>
      </div>
    </div>
    <div class="chips" id="blkList"><span style="color:var(--muted);font-size:12px;">（空）</span></div>
  </div>
  <div class="card">
    <div class="label" style="margin-bottom:8px;">最近短信与通话记录</div>
    <div id="hist">加载中...</div>
  </div>
</div>
<div class="toast" id="toast"></div>
<script>
function escHtml(s){ return String(s||'').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;').replace(/'/g,'&#39;'); }
function fillNum(n){ document.getElementById('smsNum').value=n; document.getElementById('callNum').value=n; }
function toast(t){ const el=document.getElementById('toast'); el.textContent=t; el.style.display='block'; clearTimeout(window._toastT); window._toastT=setTimeout(()=>el.style.display='none',2800); }
async function apiJson(url, opts){
  try {
    const r = await fetch(url, opts);
    const d = await r.json().catch(()=>({ok:false, error:'HTTP '+r.status}));
    if(!r.ok && d.ok === undefined) d.ok = false;
    return d;
  } catch (e) {
    toast('网络请求失败: ' + (e.message || e));
    return null;
  }
}
async function loadStatus(){
  const d = await apiJson('/api/status'); if(!d || d.error) return;
  const copsEl = document.getElementById('cops');
  const pcmWarn = d.pcm_resetting ? (d.modem_online ? ' (语音通道刷新中...)' : '') : (d.pcm_8k_ok === false ? ' ⚠️(PCM16k需复位)' : '');
  copsEl.textContent = (d.operator || '未知') + pcmWarn;
  copsEl.className = 'val ' + (d.pcm_resetting ? 'warn' : ((d.modem_online === false || d.pcm_8k_ok === false) ? 'err' : ''));
  document.getElementById('csq').textContent = d.csq || '-';
  const sipEl = document.getElementById('sip');
  if(d.sip_online){ sipEl.textContent = '在线 (可用)'; sipEl.className = 'val ok'; }
  else if(d.sip_mode === 'vps'){ sipEl.textContent = '未启用 (仅走 VPS)'; sipEl.className = 'val muted'; }
  else if(d.sip_mode === 'both' && d.vps_trunk_online){ sipEl.textContent = '未连接 (已走 VPS)'; sipEl.className = 'val muted'; }
  else { sipEl.textContent = '离线 (未注册)'; sipEl.className = 'val warn'; }
  const vpsEl = document.getElementById('vps');
  if(d.vps_trunk_online){
    const rtt = d.vps_trunk_rtt_ms != null ? (' · ' + Math.round(d.vps_trunk_rtt_ms) + 'ms') : '';
    vpsEl.textContent = '在线 (PushKit' + rtt + ')';
    vpsEl.className = 'val ok';
  }
  else if(d.vps_trunk_configured){ vpsEl.textContent = '离线 (未注册)'; vpsEl.className = 'val ' + (d.sip_mode === 'local' ? 'muted' : 'err'); }
  else { vpsEl.textContent = '未配置'; vpsEl.className = 'val muted'; }
  const map = {idle:'空闲', ringing:'振铃中...', active:'通话中'};
  document.getElementById('call').textContent = map[d.call_state] || d.call_state;
  if(d.notify_channel) document.getElementById('channelSel').value = d.notify_channel;
  if(d.sip_mode) document.getElementById('sipModeSel').value = d.sip_mode;
  document.getElementById('urgentChk').checked = d.lark_urgent_call !== false;
  document.getElementById('spamChk').checked = d.spam_block_enabled !== false;
  if(d.ring_retry_sec != null) document.getElementById('retrySec').value = d.ring_retry_sec;
  const blkEl = document.getElementById('blkList');
  const bl = d.blocked_numbers || [];
  if(!bl.length){ blkEl.innerHTML='<span style="color:var(--muted);font-size:12px;">（空）</span>'; }
  else {
    blkEl.innerHTML = bl.map(n=>{
      const ne = escHtml(n);
      return `<span class="chip">${ne}<button title="移出黑名单" data-num="${ne}" onclick="unblockNum(this.dataset.num)">×</button></span>`;
    }).join('');
  }
  const h = document.getElementById('hist');
  if(!d.history || !d.history.length){ h.innerHTML='<div style="color:var(--muted);font-size:13px;">暂无记录</div>'; return; }
  const labels = {sms_in:['收到短信','b-in'], sms_out:['发出短信','b-out'], call_missed:['未接来电','b-miss'], call_done:['通话结束','b-out'], call_blocked:['已拦截','b-miss']};
  h.innerHTML = d.history.map(x=>{
    const [lb,cls] = labels[x.kind] || [x.kind,''];
    const dur = x.duration!=null ? ` (${x.duration}秒)` : '';
    const numEsc = escHtml(x.number);
    return `<div class="item"><div><span class="badge ${cls}">${lb}</span><b>${numEsc}</b> <span style="color:var(--muted);font-size:12px;">${escHtml(x.ts)}${dur}</span><div class="msg">${escHtml(x.text||'')}</div></div><div style="display:flex;gap:6px;"><button class="sec" data-num="${numEsc}" onclick="fillNum(this.dataset.num)">填入</button><button class="sec" data-num="${numEsc}" onclick="blockNum(this.dataset.num)">拉黑</button></div></div>`;
  }).join('');
}
async function sendSms(){
  const number = document.getElementById('smsNum').value.trim();
  const text = document.getElementById('smsText').value.trim();
  if(!number||!text) return toast('请填写号码和内容');
  const btn = document.getElementById('smsBtn'); btn.disabled = true;
  try {
    const d = await apiJson('/api/sms',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({number,text})});
    if(!d) return;
    toast(d.ok ? '短信已发送' : ('发送失败: '+d.error));
    if(d.ok){ document.getElementById('smsText').value=''; loadStatus(); }
  } finally { btn.disabled = false; }
}
async function makeCall(){
  const number = document.getElementById('callNum').value.trim();
  if(!number) return toast('请填写号码');
  const btn = document.getElementById('callBtn'); btn.disabled = true;
  try {
    const d = await apiJson('/api/call',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({number})});
    if(!d) return;
    toast(d.ok ? ('正在振铃你的 ' + (d.target || 'SIP 客户端') + '...') : d.error);
  } finally { btn.disabled = false; }
}
async function testTg(){
  const d = await apiJson('/api/test_tg',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});
  if(d) toast(d.ok ? '已发送测试消息到当前通知渠道' : '发送失败');
}
async function setChannel(){
  const channel = document.getElementById('channelSel').value;
  const d = await apiJson('/api/channel',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({channel})});
  if(d) toast(d.ok ? ('渠道已切换为: ' + channel) : ('切换失败: ' + d.error));
}
async function setSipMode(){
  const sip_mode = document.getElementById('sipModeSel').value;
  const d = await apiJson('/api/sip_mode',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({sip_mode})});
  if(d) toast(d.ok ? ('SIP 路由已切换为: ' + sip_mode) : ('切换失败: ' + d.error));
}
async function setUrgent(){
  const urgent = document.getElementById('urgentChk').checked;
  const d = await apiJson('/api/urgent',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({urgent})});
  if(d) toast(d.ok ? ('来电加急已' + (urgent ? '开启' : '关闭')) : ('设置失败: ' + d.error));
}
async function setRetry(){
  let seconds = Number(document.getElementById('retrySec').value || 1);
  if(!Number.isFinite(seconds)) seconds = 1;
  seconds = Math.max(0.5, Math.min(10, seconds));
  document.getElementById('retrySec').value = seconds;
  const d = await apiJson('/api/ring_retry',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({seconds})});
  if(d) toast(d.ok ? ('重试间隔已设为 ' + d.ring_retry_sec + ' 秒') : ('设置失败: ' + d.error));
}
async function setSpam(){
  const enabled = document.getElementById('spamChk').checked;
  const d = await apiJson('/api/spam',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({enabled})});
  if(d) toast(d.ok ? ('骚扰拦截已' + (enabled ? '开启' : '关闭')) : ('设置失败: ' + d.error));
}
async function addBlockManual(){
  const inp = document.getElementById('blkInput');
  const num = inp.value.trim();
  if(!num) return toast('请输入号码或前缀');
  await blockNum(num);
  inp.value = '';
}
async function blockNum(number){
  if(!number || number==='未知号码') return toast('无效号码');
  const d = await apiJson('/api/spam',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({action:'add',number})});
  if(d){ toast(d.ok ? ('已拉黑 ' + number) : ('操作失败: ' + d.error)); loadStatus(); }
}
async function unblockNum(number){
  if(!number) return;
  const d = await apiJson('/api/spam',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({action:'remove',number})});
  if(d){ toast(d.ok ? ('已移出黑名单: ' + number) : ('操作失败: ' + d.error)); loadStatus(); }
}
async function hangupCall(){
  const d = await apiJson('/api/hangup',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});
  if(d){ toast(d.ok ? '已发送挂断指令' : '挂断失败'); loadStatus(); }
}
loadStatus(); setInterval(loadStatus, 8000);
</script>
</body>
</html>"""


def is_loopback_ip(ip):
    return str(ip or "").strip() in LOOPBACK_ADDRS


def check_auth_header(auth_header, expected_token):
    if not expected_token:
        return True
    try:
        exp_bytes = str(expected_token).encode("utf-8")
        hdr = str(auth_header or "").strip()
        if hdr.lower().startswith("bearer "):
            cand_bytes = hdr[7:].strip().encode("utf-8")
            return hmac.compare_digest(cand_bytes, exp_bytes)
        if hdr.lower().startswith("basic "):
            decoded = base64.b64decode(hdr[6:].strip()).decode("utf-8", errors="replace")
            _, sep, pwd = decoded.partition(":")
            if not sep:
                return False
            return hmac.compare_digest(pwd.encode("utf-8"), exp_bytes)
    except Exception:
        return False
    return False


def is_allowed_host(host_header, extra_allowed=()):
    """Validate Host header to prevent DNS rebinding attacks when web_auth_token is unset."""
    raw = str(host_header or "").strip()
    if not raw:
        return False
    if raw.startswith("["):
        end = raw.find("]")
        if end <= 1:
            return False
        rest = raw[end + 1:]
        if rest and not re.match(r"^:\d+$", rest):
            return False
        ip6 = raw[1:end]
        ip6_clean = ip6.split("%", 1)[0]
        try:
            socket.inet_pton(socket.AF_INET6, ip6_clean)
            return True
        except OSError:
            return False

    host, sep, port = raw.rpartition(":")
    if sep:
        if not port.isdigit():
            return False
        target = host
    else:
        target = raw
    target = target.strip().lower().rstrip(".")
    if not target:
        return False

    try:
        socket.inet_pton(socket.AF_INET, target)
        return True
    except OSError:
        pass

    if target == "localhost" or target.endswith((".local", ".lan", ".home.arpa", ".internal", ".ts.net")):
        return True
    if extra_allowed and target in extra_allowed:
        return True
    return False


def is_json_content_type(content_type):
    media = str(content_type or "").split(";", 1)[0].strip().lower()
    return media == "application/json" or media.endswith("+json")


def is_same_origin(origin_header, host_header):
    """If browser sends Origin header, require its host:port to match Host header."""
    orig = str(origin_header or "").strip()
    if not orig:
        return True
    if orig.lower() == "null":
        return False
    try:
        parsed = urllib.parse.urlparse(orig)
        orig_netloc = (parsed.netloc or "").strip().lower().rstrip(".")
        req_host = str(host_header or "").strip().lower().rstrip(".")
        return bool(orig_netloc) and orig_netloc == req_host
    except Exception:
        return False


def get_status_snapshot(modem: ModemController):
    csq_str, op_str = modem.get_modem_status_cached()
    sip_online = bool(modem._get_sip_contact_state().get("available"))
    vps_st = modem._get_vps_trunk_state()
    cfg = load_lark_config()
    return {
        "modem_online": bool(modem.modem_online),
        "pcm_8k_ok": bool(getattr(modem, "pcm_8k_ok", True)),
        "pcm_resetting": bool(getattr(modem, "pcm_resetting", False)),
        "csq": csq_str,
        "operator": op_str,
        "sip_online": sip_online,
        "sip_mode": get_sip_mode(cfg),
        "vps_trunk_name": vps_st["trunk"],
        "vps_trunk_configured": vps_st["configured"],
        "vps_trunk_online": vps_st["available"],
        "vps_trunk_rtt_ms": vps_st.get("rtt_ms"),
        "call_state": modem.call_state,
        "notify_channel": (cfg.get("notify_channel") or "both").lower(),
        "lark_urgent_call": bool(cfg.get("lark_urgent_call", True)),
        "ring_retry_sec": safe_ring_retry_sec(cfg.get("ring_retry_sec", 1)),
        "spam_block_enabled": bool(cfg.get("spam_block_enabled", True)),
        "blocked_numbers": list(cfg.get("blocked_numbers") or []),
        "history": load_history(),
    }


def make_handler(modem: ModemController):
    class Handler(BaseHTTPRequestHandler):
        timeout = 15

        def log_message(self, fmt, *args):
            pass

        def _json(self, code, obj, extra_headers=None):
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            try:
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                for k, v in (extra_headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def _client_ip(self):
            return self.client_address[0] if self.client_address else ""

        def _check_host(self):
            if is_allowed_host(self.headers.get("Host"), get_web_allowed_hosts()):
                return True
            self._json(403, {"ok": False, "error": "forbidden Host header"})
            return False

        def _require_auth(self):
            token = get_web_auth_token()
            if not token:
                return True
            if check_auth_header(self.headers.get("Authorization"), token):
                return True
            self._json(
                401,
                {"ok": False, "error": "unauthorized"},
                extra_headers={"WWW-Authenticate": 'Basic realm="Phone Relay"'},
            )
            return False

        def do_GET(self):
            if not self._check_host():
                return
            if not self._require_auth():
                return
            if self.path == "/" or self.path.startswith("/?"):
                body = WEB_HTML.encode("utf-8")
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass
            elif self.path == "/api/status":
                self._json(200, get_status_snapshot(modem))
            else:
                self._json(404, {"error": "not found"})

        def do_POST(self):
            if not self._check_host():
                return
            if not is_same_origin(self.headers.get("Origin"), self.headers.get("Host")):
                return self._json(403, {"ok": False, "error": "cross-origin POST forbidden"})

            is_local_cli_hangup = (
                self.path == "/api/hangup"
                and is_loopback_ip(self._client_ip())
                and not self.headers.get("Origin")
                and not self.headers.get("Sec-Fetch-Site")
            )
            if not is_local_cli_hangup and not is_json_content_type(self.headers.get("Content-Type")):
                return self._json(415, {"ok": False, "error": "Content-Type must be application/json"})

            # /api/lark_auth is strictly loopback-only (prevents remote open_id hijacking).
            # /api/hangup also trusts loopback so local Asterisk dialplan decline hooks work
            # even when web_auth_token is enabled; remote callers still require auth.
            if self.path == "/api/lark_auth":
                if not is_loopback_ip(self._client_ip()):
                    return self._json(403, {"allowed": False, "error": "loopback only"})
            elif self.path == "/api/hangup" and is_loopback_ip(self._client_ip()):
                pass
            elif not self._require_auth():
                return

            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                return self._json(400, {"ok": False, "error": "invalid Content-Length"})
            if length < 0:
                return self._json(400, {"ok": False, "error": "invalid Content-Length"})
            if length > MAX_POST_BODY_BYTES:
                return self._json(413, {"ok": False, "error": "payload too large"})

            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                data = json.loads(raw.decode("utf-8"))
                if not isinstance(data, dict):
                    data = {}
            except Exception:
                data = {}

            try:
                if self.path == "/api/sms":
                    num = re.sub(r"[ ().-]", "", str(data.get("number", "")))
                    txt = str(data.get("text", "")).strip()
                    if not num or not txt:
                        return self._json(400, {"ok": False, "error": "号码或内容为空"})
                    ok, info = modem.send_sms(num, txt)
                    self._json(200 if ok else 500, {"ok": ok, "error": info})
                elif self.path == "/api/call":
                    num = re.sub(r"[ ().-]", "", str(data.get("number", "")))
                    if not num:
                        return self._json(400, {"ok": False, "error": "号码为空"})
                    ok, err, target_label = modem.originate_callback(num)
                    self._json(200 if ok else 400, {"ok": ok, "error": err, "target": target_label})
                elif self.path == "/api/sip_mode":
                    sm = str(data.get("sip_mode", "")).strip().lower()
                    if sm not in ("local", "vps", "both"):
                        return self._json(400, {"ok": False, "error": "invalid sip_mode (use local, vps, or both)"})
                    update_lark_config(lambda c: c.__setitem__("sip_mode", sm))
                    self._json(200, {"ok": True, "sip_mode": sm})
                elif self.path == "/api/test_tg":
                    tg_send("🔔 来自 Web 管理面板的测试消息")
                    self._json(200, {"ok": True})
                elif self.path == "/api/hangup":
                    modem.hangup_active_call()
                    self._json(200, {"ok": True})
                elif self.path == "/api/channel":
                    ch = str(data.get("channel", "")).lower()
                    if ch not in ("telegram", "lark", "both"):
                        return self._json(400, {"ok": False, "error": "invalid channel"})
                    update_lark_config(lambda c: c.__setitem__("notify_channel", ch))
                    self._json(200, {"ok": True, "channel": ch})
                elif self.path == "/api/urgent":
                    val = bool(data.get("urgent", True))
                    update_lark_config(lambda c: c.__setitem__("lark_urgent_call", val))
                    self._json(200, {"ok": True, "lark_urgent_call": val})
                elif self.path == "/api/ring_retry":
                    try:
                        sec = float(data.get("seconds", 1))
                    except (TypeError, ValueError):
                        return self._json(400, {"ok": False, "error": "invalid seconds"})
                    if not math.isfinite(sec):
                        return self._json(400, {"ok": False, "error": "invalid seconds"})
                    sec = max(0.5, min(10.0, sec))
                    update_lark_config(lambda c: c.__setitem__("ring_retry_sec", sec))
                    self._json(200, {"ok": True, "ring_retry_sec": sec})
                elif self.path == "/api/spam":
                    action = str(data.get("action", "")).lower()
                    num = re.sub(r"[ ().-]", "", str(data.get("number", "")).strip())

                    def _mut_spam(cfg):
                        if "enabled" in data:
                            cfg["spam_block_enabled"] = bool(data["enabled"])
                        bl = list(cfg.get("blocked_numbers") or [])
                        if action == "add" and num:
                            if num not in bl:
                                bl.append(num)
                            cfg["blocked_numbers"] = bl
                        elif action == "remove" and num:
                            cfg["blocked_numbers"] = [x for x in bl if x != num]

                    cfg = update_lark_config(_mut_spam)
                    self._json(
                        200,
                        {
                            "ok": True,
                            "spam_block_enabled": bool(cfg.get("spam_block_enabled", True)),
                            "blocked_numbers": cfg.get("blocked_numbers") or [],
                        },
                    )
                elif self.path == "/api/lark_auth":
                    oid = str(data.get("open_id", "")).strip()
                    if not oid:
                        return self._json(400, {"allowed": False})
                    holder = {}

                    def _mut_auth(cfg):
                        bound = cfg.get("lark_open_id") or ""
                        if not bound:
                            cfg["lark_open_id"] = oid
                            bound = oid
                        holder["allowed"] = oid == bound
                        holder["channel"] = (cfg.get("notify_channel") or "both").lower()

                    cfg = load_lark_config()
                    if not (cfg.get("lark_open_id") or ""):
                        update_lark_config(_mut_auth)
                    else:
                        holder["allowed"] = oid == cfg.get("lark_open_id")
                        holder["channel"] = (cfg.get("notify_channel") or "both").lower()
                    self._json(200, holder)
                else:
                    self._json(404, {"error": "not found"})
            except RuntimeError as e:
                self._json(500, {"ok": False, "error": str(e)})

    return Handler


def start_web_server(modem: ModemController):
    settings = get_runtime_settings()
    handler = make_handler(modem)

    class DualStackHTTPServer(ThreadingHTTPServer):
        address_family = socket.AF_INET6

        def server_bind(self):
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
            super().server_bind()

    try:
        srv = DualStackHTTPServer(("::", settings["web_port"]), handler)
    except OSError:
        srv = ThreadingHTTPServer(("0.0.0.0", settings["web_port"]), handler)
    srv.serve_forever()
