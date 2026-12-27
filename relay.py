#!/usr/bin/env python3
import json
import os
import re
import select
import socket
import struct
import subprocess
import termios
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
ALLOWED_CHAT_ID = int(os.environ.get("TELEGRAM_ALLOWED_CHAT_ID", "0") or "0")
AT_PORT = "/dev/ttyUSB2"
PCM_PORT = "/dev/ttyUSB4"
AUDIOSOCKET_HOST = "127.0.0.1"
AUDIOSOCKET_PORT = 9092
WEB_PORT = 8088
HISTORY_FILE = "/opt/phone-relay/history.json"
HISTORY_LOCK = threading.Lock()
LOC_CACHE_FILE = "/opt/phone-relay/phone_loc_cache.json"
LOC_CACHE_LOCK = threading.Lock()
SPAM_CACHE_FILE = "/opt/phone-relay/spam_cache.json"
SPAM_CACHE_LOCK = threading.Lock()
LARK_CONFIG_FILE = "/opt/phone-relay/lark_config.json"
LARK_CONFIG_LOCK = threading.Lock()
_LARK_TOKEN_CACHE = {"token": "", "exp": 0.0}
_LARK_TOKEN_LOCK = threading.Lock()

GSM7_BASIC = (
    "@£$¥èéùìòÇ\nØø\rÅåΔ_ΦΓΛΩΠΨΣΘΞ\x1bÆæßÉ !\"#¤%&'()*+,-./0123456789:;<=>?"
    "¡ABCDEFGHIJKLMNOPQRSTUVWXYZÄÖÑÜ§¿abcdefghijklmnopqrstuvwxyzäöñüà"
)

def open_serial_raw(path):
    fd = os.open(path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    attrs = termios.tcgetattr(fd)
    attrs[0] = 0
    attrs[1] = 0
    attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
    attrs[3] = 0
    termios.tcsetattr(fd, termios.TCSANOW, attrs)
    return fd

def write_all(fd, data):
    view = memoryview(data)
    written = 0
    deadline = time.time() + 2.0
    while written < len(data):
        try:
            n = os.write(fd, view[written:])
            written += n
        except BlockingIOError:
            if time.time() > deadline:
                raise
            time.sleep(0.01)

def tg_api(method, payload=None, timeout=35):
    cfg = load_lark_config()
    tok = cfg.get("telegram_bot_token") or BOT_TOKEN
    if not tok:
        raise RuntimeError("telegram_bot_token not configured")
    url = f"https://api.telegram.org/bot{tok}/{method}"
    cmd = ["curl", "-sS", "--max-time", str(timeout), url]
    if payload is not None:
        cmd.extend(["-H", "Content-Type: application/json", "-d", json.dumps(payload)])
    try:
        out = subprocess.check_output(cmd, timeout=timeout + 2, stderr=subprocess.PIPE)
    except subprocess.CalledProcessError as e:
        err_msg = (e.stderr or b"").decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"tg_api({method}) failed (rc={e.returncode}): {err_msg}") from None
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"tg_api({method}) timed out after {timeout}s") from None
    return json.loads(out.decode("utf-8"))

def load_lark_config():
    with LARK_CONFIG_LOCK:
        try:
            with open(LARK_CONFIG_FILE, "r", encoding="utf-8") as f:
                cfg = json.load(f)
                if isinstance(cfg, dict):
                    return cfg
        except Exception:
            pass
        return {
            "notify_channel": "both",
            "sip_mode": "local",
            "vps_trunk_name": "vps-trunk",
            "lark_domain": "https://open.larksuite.com",
            "lark_app_id": "",
            "lark_app_secret": "",
            "lark_open_id": "",
            "lark_urgent_call": True,
            "ring_retry_sec": 1,
            "spam_block_enabled": True,
            "block_unknown": False,
            "spam_online_check": True,
            "blocked_numbers": [],
            "whitelist_numbers": [],
            "spam_keywords": ["骚扰", "诈骗", "广告", "推销", "中介", "催收", "贷款", "响一声"],
        }

def get_sip_mode(cfg=None):
    if cfg is None:
        cfg = load_lark_config()
    mode = str(cfg.get("sip_mode") or "local").strip().lower()
    return mode if mode in ("local", "vps", "both") else "local"

def get_vps_trunk_name(cfg=None):
    if cfg is None:
        cfg = load_lark_config()
    name = re.sub(r"[^a-zA-Z0-9_-]", "", str(cfg.get("vps_trunk_name") or "vps-trunk"))
    return name or "vps-trunk"

def save_lark_config(cfg):
    with LARK_CONFIG_LOCK:
        tmp = LARK_CONFIG_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        os.chmod(tmp, 0o600)
        os.replace(tmp, LARK_CONFIG_FILE)

def lark_get_token(cfg, force_refresh=False):
    with _LARK_TOKEN_LOCK:
        now = time.time()
        if not force_refresh and _LARK_TOKEN_CACHE["token"] and now < _LARK_TOKEN_CACHE["exp"] - 300:
            return _LARK_TOKEN_CACHE["token"]
        domain = (cfg.get("lark_domain") or "https://open.larksuite.com").rstrip("/")
        app_id = cfg.get("lark_app_id") or ""
        app_secret = cfg.get("lark_app_secret") or ""
        if not app_id or not app_secret:
            return ""
        cmd = [
            "curl", "-sS", "--max-time", "8",
            f"{domain}/open-apis/auth/v3/tenant_access_token/internal",
            "-H", "Content-Type: application/json",
            "-d", json.dumps({"app_id": app_id, "app_secret": app_secret}),
        ]
        out = subprocess.check_output(cmd, timeout=10)
        res = json.loads(out.decode("utf-8"))
        tok = res.get("tenant_access_token") or ""
        if tok:
            _LARK_TOKEN_CACHE["token"] = tok
            _LARK_TOKEN_CACHE["exp"] = now + int(res.get("expire", 7200))
        return tok

def run_lark_token_refresher():
    while True:
        try:
            cfg = load_lark_config()
            if cfg.get("lark_app_id") and cfg.get("lark_app_secret"):
                lark_get_token(cfg)
        except Exception as e:
            print("Lark token refresh warn:", e, flush=True)
        time.sleep(1800)

def lark_send(text, urgent=False):
    cfg = load_lark_config()
    open_id = cfg.get("lark_open_id") or ""
    if not open_id:
        print("Lark send skipped: lark_open_id not bound yet (send a DM to bot first).", flush=True)
        return
    try:
        tok = lark_get_token(cfg)
        if not tok:
            print("Lark send error: failed to get tenant_access_token", flush=True)
            return
        domain = (cfg.get("lark_domain") or "https://open.larksuite.com").rstrip("/")
        payload = {
            "receive_id": open_id,
            "msg_type": "text",
            "content": json.dumps({"text": text}, ensure_ascii=False),
        }
        cmd = [
            "curl", "-sS", "--max-time", "10",
            f"{domain}/open-apis/im/v1/messages?receive_id_type=open_id",
            "-H", f"Authorization: Bearer {tok}",
            "-H", "Content-Type: application/json",
            "-d", json.dumps(payload, ensure_ascii=False),
        ]
        out = subprocess.check_output(cmd, timeout=12)
        res = json.loads(out.decode("utf-8"))
        if res.get("code", 0) != 0:
            print("Lark send error:", res, flush=True)
            return
        msg_id = (res.get("data") or {}).get("message_id")
        if urgent and msg_id:
            ucmd = [
                "curl", "-sS", "--max-time", "10", "-X", "PATCH",
                f"{domain}/open-apis/im/v1/messages/{msg_id}/urgent_app?user_id_type=open_id",
                "-H", f"Authorization: Bearer {tok}",
                "-H", "Content-Type: application/json",
                "-d", json.dumps({"user_id_list": [open_id]}),
            ]
            uout = subprocess.check_output(ucmd, timeout=12)
            ures = json.loads(uout.decode("utf-8"))
            if ures.get("code", 0) != 0:
                print("Lark urgent warn:", ures, flush=True)
    except Exception as e:
        print("Lark send error:", e, flush=True)

def tg_send_raw(text):
    cfg = load_lark_config()
    tok = cfg.get("telegram_bot_token") or BOT_TOKEN
    chat_id = int(cfg.get("telegram_allowed_chat_id") or ALLOWED_CHAT_ID or 0)
    if not tok or not chat_id:
        return
    try:
        tg_api("sendMessage", {"chat_id": chat_id, "text": text}, timeout=10)
    except Exception as e:
        print("TG send error:", e, flush=True)

def lookup_phone_location(number, max_time=1.0, cache_only=False):
    digits = re.sub(r"\D", "", str(number or ""))
    if digits.startswith("86") and len(digits) == 13:
        digits = digits[2:]
    if not re.match(r"^1[3-9]\d{9}$", digits):
        return ""
    prefix = digits[:7]
    with LOC_CACHE_LOCK:
        cache = {}
        try:
            with open(LOC_CACHE_FILE, "r", encoding="utf-8") as f:
                cache = json.load(f)
        except Exception:
            cache = {}
        if prefix in cache:
            return cache[prefix]
    if cache_only:
        return ""
    loc = ""
    try:
        out = subprocess.check_output(
            ["curl", "-sS", "--max-time", str(max_time), f"https://cx.shouji.360.cn/phonearea.php?number={digits}"],
            timeout=max_time + 0.8,
        )
        res = json.loads(out.decode("utf-8"))
        if res.get("code") == 0 and isinstance(res.get("data"), dict):
            d = res["data"]
            prov = (d.get("province") or "").strip()
            city = (d.get("city") or "").strip()
            sp = (d.get("sp") or "").strip()
            parts = []
            if prov:
                parts.append(prov)
            if city and city != prov:
                parts.append(city)
            if sp:
                parts.append(sp)
            loc = " ".join(parts)
    except Exception:
        pass
    if loc:
        with LOC_CACHE_LOCK:
            try:
                with open(LOC_CACHE_FILE, "r", encoding="utf-8") as f:
                    cache = json.load(f)
            except Exception:
                cache = {}
            cache[prefix] = loc
            if len(cache) > 5000:
                cache.pop(next(iter(cache)))
            tmp = LOC_CACHE_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(cache, f, ensure_ascii=False)
            os.replace(tmp, LOC_CACHE_FILE)
    return loc

def format_num_with_loc(number, loc=None):
    num = number or "未知号码"
    if loc is None:
        loc = lookup_phone_location(num)
    return f"{num}（{loc}）" if loc else num

def _norm_num(number):
    raw = re.sub(r"[ ().-]", "", str(number or "").strip())
    digits = re.sub(r"\D", "", raw)
    if digits.startswith("86") and len(digits) == 13:
        digits = digits[2:]
    return raw, digits

def lookup_online_spam(digits, keywords, max_time=1.0, cache_only=False):
    if not digits or len(digits) < 7:
        return "", True
    now = time.time()
    with SPAM_CACHE_LOCK:
        cache = {}
        try:
            with open(SPAM_CACHE_FILE, "r", encoding="utf-8") as f:
                cache = json.load(f)
        except Exception:
            cache = {}
        ent = cache.get(digits)
        if isinstance(ent, dict) and now - ent.get("ts", 0) < 86400 * 7:
            return ent.get("tag", ""), True
    if cache_only:
        return "", False
    tag = ""
    try:
        out = subprocess.check_output(
            ["curl", "-sS", "-L", "--max-time", str(max_time), "-A", "Mozilla/5.0", f"https://www.so.com/s?q={digits}"],
            timeout=max_time + 0.8,
        )
        html = out.decode("utf-8", errors="ignore")
        m = re.search(r"被\s*\d+\s*位[^<]{0,20}标记为\s*([^\s<\"'，。；]+)", html)
        if not m:
            m = re.search(r"疑似\s*(骚扰电话|诈骗电话|广告推销|房产中介|催收电话|贷款推销|响一声)", html)
        if m:
            cand = m.group(1).strip()
            for kw in keywords:
                if kw and kw in cand:
                    tag = cand
                    break
    except Exception:
        pass
    with SPAM_CACHE_LOCK:
        try:
            with open(SPAM_CACHE_FILE, "r", encoding="utf-8") as f:
                cache = json.load(f)
        except Exception:
            cache = {}
        cache[digits] = {"tag": tag, "ts": now}
        if len(cache) > 5000:
            cache.pop(next(iter(cache)))
        tmp = SPAM_CACHE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False)
        os.replace(tmp, SPAM_CACHE_FILE)
    return tag, True

def check_spam_block(number, allow_online=True, max_time=1.0):
    cfg = load_lark_config()
    if not cfg.get("spam_block_enabled", True):
        return False, ""
    raw, digits = _norm_num(number)
    if not digits:
        if cfg.get("block_unknown", False):
            return True, "未知/隐藏号码"
        return False, ""
    for w in cfg.get("whitelist_numbers") or []:
        wr, wd = _norm_num(w)
        if wd and (digits == wd or raw == wr):
            return False, ""
    for b in cfg.get("blocked_numbers") or []:
        br, bd = _norm_num(b)
        if not br:
            continue
        if len(bd) >= 7:
            if digits == bd or raw == br:
                return True, f"黑名单({b})"
        else:
            if (bd and digits.startswith(bd)) or raw.startswith(br):
                return True, f"黑名单前缀({b})"
    if cfg.get("spam_online_check", True):
        kws = cfg.get("spam_keywords") or ["骚扰", "诈骗", "广告", "推销", "中介", "催收", "贷款", "响一声"]
        tag, _ = lookup_online_spam(digits, kws, max_time=max_time, cache_only=not allow_online)
        if tag:
            return True, f"在线标记({tag})"
    return False, ""

def tg_send(text, urgent=False):
    ch = (load_lark_config().get("notify_channel") or "both").lower()
    if ch in ("telegram", "both"):
        tg_send_raw(text)
    if ch in ("lark", "both"):
        lark_send(text, urgent=urgent)

def load_history():
    with HISTORY_LOCK:
        try:
            with open(HISTORY_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return []

def add_history(kind, number, text="", duration=None):
    entry = {
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "kind": kind,
        "number": number,
        "text": text,
        "duration": duration,
    }
    with HISTORY_LOCK:
        try:
            with open(HISTORY_FILE, "r", encoding="utf-8") as f:
                items = json.load(f)
        except Exception:
            items = []
        items.insert(0, entry)
        items = items[:200]
        try:
            with open(HISTORY_FILE, "w", encoding="utf-8") as f:
                json.dump(items, f, ensure_ascii=False)
        except Exception as e:
            print("History save err:", e, flush=True)

def decode_semi_octets(hex_str):
    out = []
    for i in range(0, len(hex_str), 2):
        pair = hex_str[i:i+2]
        if len(pair) < 2:
            break
        lo, hi = pair[1], pair[0]
        if hi not in ("F", "f"):
            out.append(lo + hi)
        else:
            out.append(lo)
    return "".join(out)

def encode_semi_octets(digits):
    if len(digits) % 2 == 1:
        digits += "F"
    out = []
    for i in range(0, len(digits), 2):
        out.append(digits[i+1] + digits[i])
    return "".join(out)

def decode_gsm7(data_bytes, num_septets, skip_bits=0):
    chars = []
    ext = False
    ext_map = {0x0A: "\f", 0x14: "^", 0x28: "{", 0x29: "}", 0x2F: "\\", 0x3C: "[", 0x3D: "~", 0x3E: "]", 0x40: "|", 0x65: "€"}
    total_bits = len(data_bytes) * 8
    pos = skip_bits
    while len(chars) < num_septets and pos + 7 <= total_bits:
        val = 0
        for b in range(7):
            byte_i = (pos + b) // 8
            bit_i = (pos + b) % 8
            if data_bytes[byte_i] & (1 << bit_i):
                val |= (1 << b)
        pos += 7
        if ext:
            chars.append(ext_map.get(val, " "))
            ext = False
        elif val == 0x1B:
            ext = True
        else:
            chars.append(GSM7_BASIC[val] if val < len(GSM7_BASIC) else " ")
    return "".join(chars)

def decode_pdu(pdu_hex):
    pdu_hex = pdu_hex.strip()
    pos = 0
    smsc_len = int(pdu_hex[pos:pos+2], 16)
    pos += 2 + smsc_len * 2
    pdu_type = int(pdu_hex[pos:pos+2], 16)
    pos += 2
    udhi = (pdu_type & 0x40) != 0
    oa_len = int(pdu_hex[pos:pos+2], 16)
    pos += 2
    oa_type = int(pdu_hex[pos:pos+2], 16)
    pos += 2
    oa_hex_len = oa_len + (oa_len % 2)
    oa_raw = pdu_hex[pos:pos+oa_hex_len]
    pos += oa_hex_len
    if (oa_type & 0x70) == 0x50:
        sender = decode_gsm7(bytes.fromhex(oa_raw), (oa_len * 4) // 7)
    else:
        sender = decode_semi_octets(oa_raw)
        if (oa_type & 0x70) == 0x10 and not sender.startswith("+"):
            sender = "+" + sender
    pos += 2  # PID
    dcs = int(pdu_hex[pos:pos+2], 16)
    pos += 2
    scts_raw = pdu_hex[pos:pos+14]
    pos += 14
    scts = decode_semi_octets(scts_raw)
    ts = f"20{scts[0:2]}-{scts[2:4]}-{scts[4:6]} {scts[6:8]}:{scts[8:10]}:{scts[10:12]}" if len(scts) >= 12 else ""
    udl = int(pdu_hex[pos:pos+2], 16)
    pos += 2
    ud_bytes = bytes.fromhex(pdu_hex[pos:])
    udh_info = None
    ud_offset = 0
    if udhi and len(ud_bytes) > 0:
        udh_len = ud_bytes[0]
        udh = ud_bytes[1:1+udh_len]
        ud_offset = 1 + udh_len
        i = 0
        while i + 1 < len(udh):
            iei, ielen = udh[i], udh[i+1]
            if iei == 0x00 and ielen == 3 and i + 4 < len(udh):
                udh_info = (udh[i+2], udh[i+3], udh[i+4])
            elif iei == 0x08 and ielen == 4 and i + 5 < len(udh):
                udh_info = ((udh[i+2] << 8) | udh[i+3], udh[i+4], udh[i+5])
            i += 2 + ielen
    coding = (dcs >> 2) & 0x03
    if coding == 2:
        text = ud_bytes[ud_offset:].decode("utf-16-be", errors="replace")
    elif coding == 0:
        skip_bits = (ud_offset * 8 + 6) // 7 * 7 if udhi else 0
        septets_in_udh = skip_bits // 7
        text = decode_gsm7(ud_bytes, max(0, udl - septets_in_udh), skip_bits)
    else:
        text = ud_bytes[ud_offset:].decode("latin1", errors="replace")
    return sender, ts, text, udh_info

def encode_pdu(number, text):
    num = number.strip()
    if num.startswith("+"):
        toa = "91"
        digits = re.sub(r"\D", "", num[1:])
    else:
        toa = "81"
        digits = re.sub(r"\D", "", num)
    da_len = f"{len(digits):02X}"
    da_enc = encode_semi_octets(digits)
    ud = text.encode("utf-16-be")
    if len(ud) > 140:
        ud = ud[:140]
    udl = f"{len(ud):02X}"
    pdu = f"001100{da_len}{toa}{da_enc}0008AA{udl}{ud.hex().upper()}"
    tpdu_len = (len(pdu) // 2) - 1
    return tpdu_len, pdu

class ModemController:
    def __init__(self):
        self.lock = threading.Lock()
        self._ring_lock = threading.Lock()
        self._ring_timer = None
        self.fd = open_serial_raw(AT_PORT)
        self.buf = b""
        self.waiters = []
        self.call_state = "idle"
        self.caller_num = ""
        self.call_start_ts = 0.0
        self.call_notified = False
        self.sms_parts = {}
        self.pcm_stop_event = threading.Event()
        self.reader_thread = threading.Thread(target=self._read_loop, daemon=True)
        self.reader_thread.start()
        self.init_modem()

    def init_modem(self):
        for cmd in ["ATE0", "AT+CLIP=1", "AT+CMGF=0", "AT+CNMI=2,1,0,0,0", "AT+CPCMFRM=0"]:
            res = self.send_at(cmd)
            print(f"init {cmd}: {res.get('status')}", flush=True)
        threading.Thread(target=self.flush_stored_sms, daemon=True).start()

    def send_at(self, cmd, timeout=3.0):
        with self.lock:
            ev = threading.Event()
            res = {"lines": [], "status": None, "prompt": False}
            self.waiters.append((ev, res, False))
            write_all(self.fd, (cmd + "\r\n").encode("ascii"))
            ev.wait(timeout)
            if (ev, res, False) in self.waiters:
                self.waiters.remove((ev, res, False))
            return res

    def send_sms(self, number, text):
        tpdu_len, pdu = encode_pdu(number, text)
        with self.lock:
            ev = threading.Event()
            res = {"lines": [], "status": None, "prompt": False}
            self.waiters.append((ev, res, True))
            write_all(self.fd, f"AT+CMGS={tpdu_len}\r\n".encode("ascii"))
            ev.wait(5.0)
            if (ev, res, True) in self.waiters:
                self.waiters.remove((ev, res, True))
            if not res["prompt"]:
                return False, "No > prompt"
            ev2 = threading.Event()
            res2 = {"lines": [], "status": None, "prompt": False}
            self.waiters.append((ev2, res2, False))
            write_all(self.fd, pdu.encode("ascii") + b"\x1a")
            ev2.wait(15.0)
            if (ev2, res2, False) in self.waiters:
                self.waiters.remove((ev2, res2, False))
            ok = res2["status"] == "OK"
            if ok:
                add_history("sms_out", number, text)
            return ok, "\n".join(res2["lines"])

    def _read_loop(self):
        while True:
            try:
                r, _, _ = select.select([self.fd], [], [], 0.5)
                if not r:
                    continue
                chunk = os.read(self.fd, 4096)
                if not chunk:
                    continue
                self.buf += chunk
                if b"> " in self.buf:
                    for ev, res, wp in list(self.waiters):
                        if wp and not res["prompt"]:
                            res["prompt"] = True
                            ev.set()
                    self.buf = self.buf.replace(b"> ", b"")
                while b"\n" in self.buf:
                    line_b, self.buf = self.buf.split(b"\n", 1)
                    line = line_b.decode("utf-8", errors="replace").strip()
                    if line:
                        self._handle_line(line)
            except Exception as e:
                print("Serial read error:", e, flush=True)
                time.sleep(1)

    def _handle_line(self, line):
        if line in ("OK", "ERROR") or line.startswith("+CME ERROR:") or line.startswith("+CMS ERROR:"):
            if self.waiters:
                ev, res, wp = self.waiters[0]
                res["status"] = line
                ev.set()
                return
        elif self.waiters and not line.startswith(("RING", "+CLIP:", "+CMTI:", "NO CARRIER", "VOICE CALL:", "MISSED_CALL:")):
            _, res, _ = self.waiters[0]
            res["lines"].append(line)

        if line == "RING":
            if self.call_state == "idle":
                with self._ring_lock:
                    self.call_state = "ringing"
                    self.caller_num = ""
                    self.call_notified = False
                    if self._ring_timer:
                        self._ring_timer.cancel()
                    self._ring_timer = threading.Timer(1.2, self._trigger_incoming_ring)
                    self._ring_timer.daemon = True
                    self._ring_timer.start()
        elif line.startswith("+CLIP:"):
            m = re.search(r'\+CLIP:\s*"([^"]*)"', line)
            if m:
                self.caller_num = m.group(1)
            if self.call_state == "ringing" and not self.call_notified:
                threading.Thread(target=self._trigger_incoming_ring, daemon=True).start()
        elif line.startswith("+CMTI:"):
            m = re.search(r'\+CMTI:\s*"[^"]*",(\d+)', line)
            if m:
                idx = int(m.group(1))
                threading.Thread(target=self.read_and_forward_sms, args=(idx,), daemon=True).start()
        elif line.startswith("VOICE CALL: BEGIN"):
            print("VOICE CALL: BEGIN -> enabling CPCMREG=1", flush=True)
            threading.Thread(target=lambda: print("CPCMREG on BEGIN:", self.send_at("AT+CPCMREG=1"), flush=True), daemon=True).start()
        elif line == "NO CARRIER" or line.startswith("VOICE CALL: END") or line.startswith("MISSED_CALL:"):
            self._handle_call_end()

    def _get_sip_contact_state(self):
        state = {"uri": "", "hash": "", "status": "", "exp": 0, "available": False}
        try:
            out = subprocess.check_output(["asterisk", "-rx", "pjsip show contacts"], text=True, stderr=subprocess.STDOUT, timeout=2.5)
            for line in out.splitlines():
                if "1001/sip:" in line:
                    parts = line.split()
                    if len(parts) >= 4:
                        state["uri"] = parts[1]
                        state["hash"] = parts[2]
                        state["status"] = parts[3]
                    elif len(parts) >= 2:
                        state["uri"] = parts[1]
                    break
        except Exception:
            pass
        if state["uri"]:
            try:
                db_out = subprocess.check_output(["asterisk", "-rx", "database show registrar/contact"], text=True, stderr=subprocess.STDOUT, timeout=2.0)
                for line in db_out.splitlines():
                    if "/registrar/contact/1001" in line:
                        m_exp = re.search(r'"expiration_time"\s*:\s*"?(\d+)"?', line)
                        if m_exp:
                            state["exp"] = int(m_exp.group(1))
                        m_uri = re.search(r'"uri"\s*:\s*"([^"]+)"', line)
                        if m_uri:
                            state["uri"] = m_uri.group(1)
                        break
            except Exception:
                pass
            state["available"] = state["status"].lower() != "unavail"
        return state

    def _get_vps_trunk_state(self):
        trunk = get_vps_trunk_name()
        state = {"trunk": trunk, "configured": False, "registered": False, "available": False, "status": "unconfigured"}
        try:
            ep_out = subprocess.check_output(
                ["asterisk", "-rx", f"pjsip show endpoint {trunk}"],
                text=True, stderr=subprocess.STDOUT, timeout=2.5,
            )
            if "Unable to find object" in ep_out or not ep_out.strip():
                return state
            state["configured"] = True
            contact_avail = ("Avail" in ep_out) or ("Not in use" in ep_out)
            if "Unavail" in ep_out and "Avail" not in ep_out.replace("Unavail", ""):
                contact_avail = False
        except Exception:
            return state
        try:
            reg_out = subprocess.check_output(
                ["asterisk", "-rx", "pjsip show registrations"],
                text=True, stderr=subprocess.STDOUT, timeout=2.5,
            )
            for line in reg_out.splitlines():
                if trunk in line and "Registered" in line:
                    state["registered"] = True
                    break
        except Exception:
            pass
        state["available"] = state["configured"] and (state["registered"] or contact_avail)
        if state["available"]:
            state["status"] = "online"
        elif state["configured"]:
            state["status"] = "offline"
        return state

    def _get_ring_channels(self):
        chans = []
        is_ringing_or_up = False
        trunk = get_vps_trunk_name()
        try:
            out = subprocess.check_output(["asterisk", "-rx", "core show channels concise"], text=True, stderr=subprocess.STDOUT, timeout=2.5)
            for line in out.splitlines():
                if not line.strip():
                    continue
                fields = line.split("!")
                ch = fields[0]
                is_target = (
                    "PJSIP/1001" in ch
                    or f"PJSIP/{trunk}" in ch
                    or "@ring-1001" in ch
                    or "@ring-vps" in ch
                    or "@ring-both" in ch
                )
                if is_target:
                    chans.append(ch)
                    if ("PJSIP/1001" in ch or f"PJSIP/{trunk}" in ch) and len(fields) > 4 and fields[4] in ("Ringing", "Up"):
                        is_ringing_or_up = True
        except Exception:
            pass
        return chans, is_ringing_or_up

    def _hangup_ring_channels(self, chans=None):
        if chans is None:
            chans, _ = self._get_ring_channels()
        for ch in chans:
            try:
                subprocess.run(["asterisk", "-rx", f"channel request hangup {ch}"], timeout=2, check=False)
            except Exception:
                pass
        deadline = time.time() + 0.6
        while time.time() < deadline:
            rem, _ = self._get_ring_channels()
            if not rem:
                break
            time.sleep(0.1)

    def _originate_ring(self, loc="", context="ring-1001"):
        cid = re.sub(r"[^+0-9*#]", "", self.caller_num or "")
        ext = cid if cid else "s"
        loc_compact = (loc or "").replace(" ", "")
        cname = f"{cid}-{loc_compact}" if (cid and loc_compact) else (cid or "Unknown")
        subprocess.run(["asterisk", "-rx", f"dialplan set global CALLER_NAME {cname}"], timeout=2, check=False)
        subprocess.Popen(["asterisk", "-rx", f"channel originate Local/{ext}@{context} extension answer_sim@sim7600-in"])

    def originate_callback(self, number):
        num = re.sub(r"[^*#0-9+]", "", str(number or ""))
        if not num:
            return False, "号码为空", ""
        mode = get_sip_mode()
        if mode == "vps":
            subprocess.Popen(["asterisk", "-rx", f"channel originate Local/{num}@callback-vps extension {num}@from-sip"])
            return True, "", "VPS PushKit（iOS 原生来电）"
        if mode == "both":
            vps_st = self._get_vps_trunk_state()
            if vps_st["available"]:
                subprocess.Popen(["asterisk", "-rx", f"channel originate Local/{num}@callback-both extension {num}@from-sip"])
                return True, "", "本地 Linphone + VPS PushKit"
        subprocess.Popen(["asterisk", "-rx", f"channel originate PJSIP/1001 extension {num}@from-sip"])
        return True, "", "Linphone"

    def _ring_vps_loop(self, cached_loc="", mode="vps"):
        context = "ring-both" if mode == "both" else "ring-vps"
        originated_once = False
        while self.call_state == "ringing":
            chans, _ = self._get_ring_channels()
            if chans:
                # Do NOT prematurely interrupt PushKit wakeup / CallKit ringing window
                time.sleep(1.0)
                continue
            vps_st = self._get_vps_trunk_state()
            if vps_st["available"] or mode == "both":
                if originated_once:
                    # Wait calmly before any fallback re-originate to avoid duplicate PushKit alerts
                    for _ in range(6):
                        if self.call_state != "ringing":
                            return
                        time.sleep(0.5)
                if self.call_state != "ringing":
                    return
                originated_once = True
                try:
                    self._originate_ring(cached_loc, context=context)
                except Exception as e:
                    print(f"VPS ring originate err ({context}):", e, flush=True)
                time.sleep(1.5)
            else:
                time.sleep(2.0)

    def _ring_retry_loop(self, cached_loc=""):
        last_sig = None
        last_originate_ts = 0.0
        dead_retry_after = 4.5
        while self.call_state == "ringing":
            st = self._get_sip_contact_state()
            chans, is_ringing_or_up = self._get_ring_channels()
            has_chan = bool(chans)
            cur_sig = (st["uri"], st["hash"], st["exp"]) if st["available"] else None
            now = time.time()

            if st["available"]:
                need_originate = False
                if not has_chan:
                    need_originate = True
                elif not is_ringing_or_up and last_sig is not None and cur_sig != last_sig:
                    print(f"Linphone re-registered ({st['uri']}, exp={st['exp']}), re-originating ring...", flush=True)
                    self._hangup_ring_channels(chans)
                    need_originate = True
                elif not is_ringing_or_up and last_originate_ts > 0 and (now - last_originate_ts) >= dead_retry_after:
                    print(f"No 180 Ringing after {now - last_originate_ts:.1f}s ({st['uri']}), retrying ring...", flush=True)
                    self._hangup_ring_channels(chans)
                    need_originate = True

                if need_originate and self.call_state == "ringing":
                    last_sig = cur_sig
                    last_originate_ts = time.time()
                    try:
                        self._originate_ring(cached_loc)
                    except Exception as e:
                        print("Ring originate err:", e, flush=True)
            else:
                if has_chan and not is_ringing_or_up and last_originate_ts > 0 and (now - last_originate_ts) >= 2.0:
                    self._hangup_ring_channels(chans)
                last_sig = None

            try:
                interval = float(load_lark_config().get("ring_retry_sec", 1))
            except Exception:
                interval = 1.0
            interval = max(0.5, min(10.0, interval))
            time.sleep(interval)

    def _trigger_incoming_ring(self):
        with self._ring_lock:
            if self.call_state != "ringing" or self.call_notified:
                return
            self.call_notified = True
            if self._ring_timer:
                self._ring_timer.cancel()
                self._ring_timer = None
            caller_num = self.caller_num

        num = caller_num or "未知号码"
        # 1. Instant local whitelist/blacklist/cached-spam check (<1ms)
        blocked, reason = check_spam_block(caller_num, allow_online=False)
        if blocked:
            self.call_state = "idle"
            self.send_at("AT+CHUP")
            add_history("call_blocked", num, f"已拦截: {reason}")
            threading.Thread(
                target=tg_send,
                args=(f"🛡️ 已拦截骚扰来电：{format_num_with_loc(num)}\n原因：{reason}", False),
                daemon=True,
            ).start()
            self.caller_num = ""
            return

        # 2. Fast parallel online lookup (capped <=1.0s) only if needed
        loc_holder = [lookup_phone_location(num, cache_only=True)]
        spam_holder = [(False, "")]
        cfg = load_lark_config()
        need_online_spam = bool(cfg.get("spam_block_enabled", True) and cfg.get("spam_online_check", True) and caller_num)
        raw_n, digits_n = _norm_num(caller_num)
        if need_online_spam:
            # Skip online lookup if already whitelisted or cached
            for w in cfg.get("whitelist_numbers") or []:
                wr, wd = _norm_num(w)
                if wd and (digits_n == wd or raw_n == wr):
                    need_online_spam = False
                    break
            if need_online_spam:
                _, cached = lookup_online_spam(digits_n, [], cache_only=True)
                if cached:
                    need_online_spam = False

        workers = []
        if need_online_spam:
            def _do_spam():
                spam_holder[0] = check_spam_block(caller_num, allow_online=True, max_time=0.9)
            t = threading.Thread(target=_do_spam, daemon=True)
            t.start()
            workers.append(t)
        if not loc_holder[0] and caller_num:
            def _do_loc():
                loc_holder[0] = lookup_phone_location(num, max_time=0.9)
            t = threading.Thread(target=_do_loc, daemon=True)
            t.start()
            workers.append(t)
        for t in workers:
            t.join(timeout=1.0)

        if self.call_state != "ringing":
            return

        blocked, reason = spam_holder[0]
        if blocked:
            self.call_state = "idle"
            self.send_at("AT+CHUP")
            add_history("call_blocked", num, f"已拦截: {reason}")
            threading.Thread(
                target=tg_send,
                args=(f"🛡️ 已拦截骚扰来电：{format_num_with_loc(num, loc=loc_holder[0])}\n原因：{reason}", False),
                daemon=True,
            ).start()
            self.caller_num = ""
            return

        # 3. Start SIP ringing AND send IM urgent notification in parallel!
        loc = loc_holder[0]
        sip_mode = get_sip_mode(cfg)
        if sip_mode == "vps":
            vps_st = self._get_vps_trunk_state()
            threading.Thread(target=self._ring_vps_loop, args=(loc, "vps"), daemon=True).start()
            if vps_st["available"]:
                hint = "已通过 VPS PushKit 推送至 iOS 原生来电（CallKit），请接听。"
            else:
                hint = "⚠️ VPS 中继当前离线，无法触发 PushKit 推送，请检查 VPS 隧道或发送 /sipmode local 切回本地 Linphone。"
        elif sip_mode == "both":
            vps_st = self._get_vps_trunk_state()
            if vps_st["available"]:
                threading.Thread(target=self._ring_vps_loop, args=(loc, "both"), daemon=True).start()
                hint = "已同时触发 VPS PushKit（iOS 原生来电）与本地 Linphone 振铃，请接听。"
            else:
                threading.Thread(target=self._ring_retry_loop, args=(loc,), daemon=True).start()
                sip_st = self._get_sip_contact_state()
                if sip_st["available"]:
                    hint = "⚠️ VPS 中继离线，已自动回退至本地 Linphone 响铃，请接听。"
                else:
                    hint = "⚠️ VPS 中继离线且本地 Linphone 冻结，请立即打开 Linphone 接听（打开后 1 秒内自动响铃）。"
        else:
            threading.Thread(target=self._ring_retry_loop, args=(loc,), daemon=True).start()
            sip_st = self._get_sip_contact_state()
            if sip_st["available"]:
                hint = "正在你的 SIP 客户端（Linphone）响铃，请接听。"
            else:
                hint = "⚠️ Linphone 当前离线/后台冻结，请立即打开 Linphone 接听（打开后 1 秒内自动响铃）。"

        urgent = bool(cfg.get("lark_urgent_call", True))
        threading.Thread(
            target=tg_send,
            args=(f"📞 来电：{format_num_with_loc(num, loc=loc)}\n{hint}", urgent),
            daemon=True,
        ).start()

    def _handle_call_end(self):
        with self._ring_lock:
            if self._ring_timer:
                self._ring_timer.cancel()
                self._ring_timer = None
            prev = self.call_state
            num = self.caller_num or "未知号码"
            self.call_state = "idle"
        self.pcm_stop_event.set()
        if prev == "ringing":
            add_history("call_missed", num, "未接来电")
            threading.Thread(target=tg_send, args=(f"📵 未接来电：{format_num_with_loc(num)}",), daemon=True).start()
            threading.Thread(target=self._hangup_ring_channels, daemon=True).start()
        elif prev == "active":
            dur = int(time.time() - self.call_start_ts) if self.call_start_ts else 0
            add_history("call_done", num, "通话结束", duration=dur)
            threading.Thread(target=tg_send, args=(f"📞 通话结束：{format_num_with_loc(num)}（时长 {dur} 秒）",), daemon=True).start()
        self.caller_num = ""
        self.call_start_ts = 0.0

    def read_and_forward_sms(self, idx):
        time.sleep(0.2)
        res = self.send_at(f"AT+CMGR={idx}", timeout=4.0)
        pdu = None
        for i, l in enumerate(res["lines"]):
            if l.startswith("+CMGR:") and i + 1 < len(res["lines"]):
                pdu = res["lines"][i + 1]
                break
        if pdu:
            try:
                sender, ts, text, udh = decode_pdu(pdu)
                self._emit_sms(sender, ts, text, udh)
            except Exception as e:
                tg_send(f"📩 收到短信（PDU解码失败: {e}）\n{pdu}")
        self.send_at(f"AT+CMGD={idx}")

    def flush_stored_sms(self):
        time.sleep(1.5)
        res = self.send_at("AT+CMGL=4", timeout=5.0)
        indices = []
        i = 0
        lines = res["lines"]
        while i < len(lines):
            m = re.match(r'\+CMGL:\s*(\d+),', lines[i])
            if m and i + 1 < len(lines):
                idx = int(m.group(1))
                pdu = lines[i + 1]
                indices.append(idx)
                try:
                    sender, ts, text, udh = decode_pdu(pdu)
                    self._emit_sms(sender, ts, text, udh)
                except Exception as e:
                    print("PDU err:", e, flush=True)
                i += 2
            else:
                i += 1
        for idx in indices:
            self.send_at(f"AT+CMGD={idx}")

    def _emit_sms(self, sender, ts, text, udh):
        if udh:
            ref, total, seq = udh
            key = (sender, ref, total)
            self.sms_parts.setdefault(key, {})[seq] = text
            if len(self.sms_parts[key]) >= total:
                full_text = "".join(self.sms_parts[key].get(k, "") for k in range(1, total + 1))
                del self.sms_parts[key]
                add_history("sms_in", sender, full_text)
                tg_send(f"📩 短信 {format_num_with_loc(sender)}\n{full_text}\n{ts}\n\n回复：/sms {sender} 内容")
            else:
                def flush_partial(k=key, s=sender, t=ts):
                    if k in self.sms_parts:
                        part_text = "".join(self.sms_parts[k].get(x, "") for x in sorted(self.sms_parts[k]))
                        del self.sms_parts[k]
                        add_history("sms_in", s, part_text)
                        tg_send(f"📩 短信 {format_num_with_loc(s)}\n{part_text}\n{t}\n\n回复：/sms {s} 内容")
                threading.Timer(6.0, flush_partial).start()
        else:
            add_history("sms_in", sender, text)
            tg_send(f"📩 短信 {format_num_with_loc(sender)}\n{text}\n{ts}\n\n回复：/sms {sender} 内容")

def audiosocket_bridge(conn, modem: ModemController):
    try:
        hdr = conn.recv(3)
        if len(hdr) < 3:
            return
        ftype, flen = struct.unpack("!BH", hdr)
        payload = b""
        while len(payload) < flen:
            chunk = conn.recv(flen - len(payload))
            if not chunk:
                return
            payload += chunk
        uuid_hex = payload.hex() if ftype == 0x01 else ""
        if uuid_hex.endswith("0001"):
            modem.call_state = "active"
            modem.call_start_ts = time.time()
            print("ATA:", modem.send_at("ATA"), flush=True)
            time.sleep(0.2)
            print("CPCMREG on ATA:", modem.send_at("AT+CPCMREG=1"), flush=True)
        elif uuid_hex.endswith("0002"):
            target = ""
            try:
                with open("/tmp/sim7600_dial_target") as f:
                    target = f.read().strip()
            except Exception:
                pass
            if not target:
                return
            modem.caller_num = target
            modem.call_state = "active"
            modem.call_start_ts = time.time()
            print("ATD:", modem.send_at(f"ATD{target};"), flush=True)
            time.sleep(0.3)
            print("CPCMREG on ATD:", modem.send_at("AT+CPCMREG=1"), flush=True)
        else:
            return

        pcm_fd = open_serial_raw(PCM_PORT)
        conn.setblocking(False)
        modem.pcm_stop_event.clear()
        pcm_buf = b""
        rx_bytes = 0
        tx_bytes = 0
        try:
            while not modem.pcm_stop_event.is_set():
                rlist, _, _ = select.select([conn, pcm_fd], [], [], 0.1)
                if conn in rlist:
                    try:
                        data = conn.recv(4096)
                    except BlockingIOError:
                        data = b""
                    if not data:
                        break
                    pcm_buf += data
                    while len(pcm_buf) >= 3:
                        t, l = struct.unpack("!BH", pcm_buf[:3])
                        if len(pcm_buf) < 3 + l:
                            break
                        frame = pcm_buf[3:3+l]
                        pcm_buf = pcm_buf[3+l:]
                        if t == 0x00:
                            return
                        elif t == 0x10 and frame:
                            try:
                                os.write(pcm_fd, frame)
                                if rx_bytes == 0:
                                    print("AudioSocket first rx frame:", len(frame), flush=True)
                                rx_bytes += len(frame)
                            except BlockingIOError:
                                pass
                if pcm_fd in rlist:
                    try:
                        audio = os.read(pcm_fd, 640)
                    except BlockingIOError:
                        audio = b""
                    if audio:
                        hdr_out = struct.pack("!BH", 0x10, len(audio))
                        conn.sendall(hdr_out + audio)
                        if tx_bytes == 0:
                            print("AudioSocket first tx pcm:", len(audio), flush=True)
                        tx_bytes += len(audio)
        finally:
            print(f"AudioSocket bridge closed: rx_bytes={rx_bytes}, tx_bytes={tx_bytes}", flush=True)
            os.close(pcm_fd)
    except Exception as e:
        print("AudioSocket bridge err:", e, flush=True)
    finally:
        try:
            conn.close()
        except Exception:
            pass
        modem.send_at("AT+CPCMREG=0")
        if modem.call_state != "idle":
            modem.send_at("AT+CHUP")
            modem._handle_call_end()

def run_audiosocket_server(modem: ModemController):
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((AUDIOSOCKET_HOST, AUDIOSOCKET_PORT))
    srv.listen(4)
    while True:
        conn, _ = srv.accept()
        threading.Thread(target=audiosocket_bridge, args=(conn, modem), daemon=True).start()

def run_telegram_loop(modem: ModemController):
    offset = 0
    while True:
        try:
            cfg = load_lark_config()
            tok = cfg.get("telegram_bot_token") or BOT_TOKEN
            allowed_id = int(cfg.get("telegram_allowed_chat_id") or ALLOWED_CHAT_ID or 0)
            if not tok or not allowed_id:
                time.sleep(10)
                continue
            res = tg_api("getUpdates", {"timeout": 25, "offset": offset}, timeout=35)
            for upd in res.get("result", []):
                offset = upd["update_id"] + 1
                msg = upd.get("message") or {}
                chat_id = (msg.get("chat") or {}).get("id")
                text = (msg.get("text") or "").strip()
                if chat_id != allowed_id or not text:
                    continue
                urg_m = re.match(r"^/urgent\s+(on|off)$", text, re.I)
                if urg_m:
                    val = urg_m.group(1).lower() == "on"
                    cfg = load_lark_config()
                    cfg["lark_urgent_call"] = val
                    save_lark_config(cfg)
                    tg_send_raw(f"✅ Lark 来电加急已{'开启' if val else '关闭'}")
                    continue
                ret_m = re.match(r"^/retry\s+(\d+(?:\.\d+)?)$", text, re.I)
                if ret_m:
                    sec = max(0.5, min(10.0, float(ret_m.group(1))))
                    cfg = load_lark_config()
                    cfg["ring_retry_sec"] = sec
                    save_lark_config(cfg)
                    tg_send_raw(f"✅ 来电重试振铃间隔已设为：{sec:g} 秒")
                    continue
                spam_m = re.match(r"^/spam\s+(on|off)$", text, re.I)
                if spam_m:
                    val = spam_m.group(1).lower() == "on"
                    cfg = load_lark_config()
                    cfg["spam_block_enabled"] = val
                    save_lark_config(cfg)
                    tg_send_raw(f"✅ 骚扰电话拦截已{'开启' if val else '关闭'}")
                    continue
                blk_m = re.match(r"^/block\s+(\+?[\d*#(). -]{2,32})$", text, re.I)
                if blk_m:
                    item = re.sub(r"[ ().-]", "", blk_m.group(1))
                    cfg = load_lark_config()
                    bl = list(cfg.get("blocked_numbers") or [])
                    if item not in bl:
                        bl.append(item)
                        cfg["blocked_numbers"] = bl
                        save_lark_config(cfg)
                    tg_send_raw(f"🛡️ 已加入拦截黑名单：{item}")
                    continue
                ublk_m = re.match(r"^/unblock\s+(\+?[\d*#(). -]{2,32})$", text, re.I)
                if ublk_m:
                    item = re.sub(r"[ ().-]", "", ublk_m.group(1))
                    cfg = load_lark_config()
                    bl = [x for x in (cfg.get("blocked_numbers") or []) if x != item]
                    cfg["blocked_numbers"] = bl
                    save_lark_config(cfg)
                    tg_send_raw(f"✅ 已移出黑名单：{item}")
                    continue
                if re.match(r"^/blocklist$", text, re.I):
                    cfg = load_lark_config()
                    bl = cfg.get("blocked_numbers") or []
                    tg_send_raw("🛡️ 当前黑名单：\n" + ("\n".join(bl) if bl else "（空）"))
                    continue
                ch_m = re.match(r"^/channel\s+(telegram|lark|both)$", text, re.I)
                if ch_m:
                    new_ch = ch_m.group(1).lower()
                    cfg = load_lark_config()
                    cfg["notify_channel"] = new_ch
                    save_lark_config(cfg)
                    tg_send_raw(f"✅ 通知渠道已切换为：{new_ch}")
                    continue
                sm_m = re.match(r"^/sipmode\s+(local|vps|both)$", text, re.I)
                if sm_m:
                    new_sm = sm_m.group(1).lower()
                    cfg = load_lark_config()
                    cfg["sip_mode"] = new_sm
                    save_lark_config(cfg)
                    sm_label = {"local": "本地直连 (Linphone)", "vps": "VPS PushKit (CallKit)", "both": "双路同振 (本地+VPS)"}[new_sm]
                    tg_send_raw(f"✅ SIP 接听模式已切换为：{new_sm}（{sm_label}）")
                    continue
                ch_now = (load_lark_config().get("notify_channel") or "both").lower()
                sm_now = get_sip_mode()
                if re.match(r"^/(start|help)", text, re.I):
                    tg_send_raw(
                        f"📱 树莓派 4G 电话/短信助手已就绪（渠道: {ch_now} | SIP 模式: {sm_now}）：\n"
                        "/sms +号码 内容 — 发送短信\n"
                        "/call +号码 — 呼叫（先振铃你的 SIP 客户端，接起后拨出）\n"
                        "/hangup — 挂断/拒接当前通话\n"
                        "/status — 查看信号、运营商与 SIP/VPS 状态\n"
                        "/channel telegram|lark|both — 切换通知渠道\n"
                        "/sipmode local|vps|both — 切换接听路由（本地 Linphone / VPS PushKit / 双路同振）"
                    )
                elif text.lower().startswith("/status"):
                    csq = "\n".join(modem.send_at("AT+CSQ")["lines"])
                    cops = "\n".join(modem.send_at("AT+COPS?")["lines"])
                    sip = subprocess.check_output(["asterisk", "-rx", "pjsip show endpoint 1001"], text=True, stderr=subprocess.STDOUT)
                    sip_line = [l for l in sip.splitlines() if "1001" in l][:2]
                    vps_st = modem._get_vps_trunk_state()
                    vps_txt = "在线 (PushKit)" if vps_st["available"] else ("离线" if vps_st["configured"] else "未配置")
                    tg_send_raw(
                        f"📡 信号与网络：\n{csq}\n{cops}\n\n"
                        f"☎️ SIP 状态（模式: {sm_now}）：\n" + "\n".join(sip_line) +
                        f"\n☁️ VPS 中继：{vps_txt}\n🔔 通知渠道：{ch_now}"
                    )
                elif ch_now == "lark":
                    tg_send_raw("ℹ️ 当前模式为 lark（发送 /channel telegram 或 /channel both 可切回 Telegram）")
                elif text.lower().startswith("/sms"):
                    m = re.match(r"^/sms(?:@\w+)?\s+(\+?[\d*#(). -]{3,})\s+([\s\S]+)$", text, re.I)
                    if not m:
                        tg_send_raw("格式：/sms 号码 短信内容")
                        continue
                    num = re.sub(r"[ ().-]", "", m.group(1))
                    body = m.group(2)
                    ok, info = modem.send_sms(num, body)
                    tg_send_raw(f"✅ 短信已发送至 {num}" if ok else f"❌ 发送失败: {info}")
                elif text.lower().startswith("/call"):
                    m = re.match(r"^/call(?:@\w+)?\s+(\+?[\d*#(). -]{3,})$", text, re.I)
                    if not m:
                        tg_send_raw("格式：/call 号码")
                        continue
                    num = re.sub(r"[ ().-]", "", m.group(1))
                    ok, err, target_label = modem.originate_callback(num)
                    tg_send_raw(f"📞 正在振铃你的 {target_label}，接起后将拨打 {num}..." if ok else f"❌ 呼叫失败: {err}")
                elif text.lower().startswith("/hangup"):
                    modem.send_at("AT+CHUP")
                    try:
                        subprocess.Popen(["asterisk", "-rx", "channel request hangup all"])
                    except Exception:
                        pass
                    if modem.call_state != "idle":
                        modem._handle_call_end()
                    tg_send_raw("📵 已发送挂断指令")
        except Exception as e:
            print("TG poll error:", e, flush=True)
            ch_now = (load_lark_config().get("notify_channel") or "both").lower()
            time.sleep(30 if ch_now == "lark" else 5)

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
  h1 { font-size:20px; margin:0 0 14px; display:flex; justify-content:space-between; align-items:center; }
  .grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(190px,1fr)); gap:12px; margin-bottom:16px; }
  .card { background:var(--card); border:1px solid var(--border); border-radius:12px; padding:14px; }
  .label { font-size:12px; color:var(--muted); margin-bottom:6px; }
  .val { font-size:16px; font-weight:600; word-break:break-all; }
  .ok { color:var(--ok); } .warn { color:var(--warn); } .err { color:var(--err); }
  .panels { display:grid; grid-template-columns:repeat(auto-fit,minmax(280px,1fr)); gap:12px; margin-bottom:16px; }
  input,textarea,button { width:100%; border-radius:8px; border:1px solid var(--border); background:#0f172a; color:var(--text); padding:10px; font-size:14px; margin-top:8px; }
  textarea { min-height:74px; resize:vertical; }
  button { background:var(--accent); color:#0f172a; font-weight:600; border:none; cursor:pointer; }
  button.sec { background:#334155; color:var(--text); width:auto; padding:6px 12px; margin:0; font-size:13px; }
  .item { padding:10px 0; border-bottom:1px solid var(--border); display:flex; justify-content:space-between; gap:10px; align-items:flex-start; }
  .item:last-child { border-bottom:none; }
  .badge { font-size:11px; padding:2px 7px; border-radius:999px; background:#334155; margin-right:6px; }
  .b-in { background:#0369a1; } .b-out { background:#15803d; } .b-miss { background:#b91c1c; }
  .msg { margin-top:4px; font-size:14px; white-space:pre-wrap; }
  .toast { position:fixed; bottom:18px; right:18px; background:#0284c7; color:#fff; padding:10px 14px; border-radius:8px; display:none; font-size:14px; }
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
    <div class="card"><div class="label">Linphone (SIP 1001)</div><div class="val" id="sip">-</div></div>
    <div class="card"><div class="label">VPS 中继 (PushKit)</div><div class="val" id="vps">-</div></div>
    <div class="card"><div class="label">当前通话状态</div><div class="val" id="call">-</div></div>
  </div>
  <div class="panels">
    <div class="card">
      <div class="label">发送短信</div>
      <input id="smsNum" placeholder="手机号，例如 13800138000">
      <textarea id="smsText" placeholder="短信内容（支持中文）"></textarea>
      <button onclick="sendSms()">发送短信</button>
    </div>
    <div class="card">
      <div class="label">发起通话（先振铃 SIP 客户端）</div>
      <input id="callNum" placeholder="要拨打的号码">
      <button onclick="makeCall()">呼叫对方</button>
      <p style="font-size:12px;color:var(--muted);margin:10px 0 0;">点击后会按当前 SIP 路由（Linphone 或 VPS PushKit/Groundwire）先响铃，接起后自动通过 4G 卡拨出；也可直接在 SIP 客户端拨号盘拨号。</p>
    </div>
  </div>
  <div class="card">
    <div class="label" style="margin-bottom:8px;">最近短信与通话记录</div>
    <div id="hist">加载中...</div>
  </div>
</div>
<div class="toast" id="toast"></div>
<script>
function toast(t){ const el=document.getElementById('toast'); el.textContent=t; el.style.display='block'; setTimeout(()=>el.style.display='none',2600); }
async function loadStatus(){
  const r = await fetch('/api/status'); const d = await r.json();
  document.getElementById('cops').textContent = d.operator || '未知';
  document.getElementById('csq').textContent = d.csq || '-';
  const sipEl = document.getElementById('sip');
  sipEl.textContent = d.sip_online ? '在线 (可用)' : '离线 (未注册)';
  sipEl.className = 'val ' + (d.sip_online ? 'ok' : 'warn');
  const vpsEl = document.getElementById('vps');
  if(d.vps_trunk_online){ vpsEl.textContent = '在线 (PushKit)'; vpsEl.className = 'val ok'; }
  else if(d.vps_trunk_configured){ vpsEl.textContent = '离线 (未注册)'; vpsEl.className = 'val err'; }
  else { vpsEl.textContent = '未配置'; vpsEl.className = 'val'; }
  const map = {idle:'空闲', ringing:'振铃中...', active:'通话中'};
  document.getElementById('call').textContent = map[d.call_state] || d.call_state;
  if(d.notify_channel) document.getElementById('channelSel').value = d.notify_channel;
  if(d.sip_mode) document.getElementById('sipModeSel').value = d.sip_mode;
  document.getElementById('urgentChk').checked = d.lark_urgent_call !== false;
  document.getElementById('spamChk').checked = d.spam_block_enabled !== false;
  if(d.ring_retry_sec != null) document.getElementById('retrySec').value = d.ring_retry_sec;
  const h = document.getElementById('hist');
  if(!d.history || !d.history.length){ h.innerHTML='<div style="color:var(--muted);font-size:13px;">暂无记录</div>'; return; }
  const labels = {sms_in:['收到短信','b-in'], sms_out:['发出短信','b-out'], call_missed:['未接来电','b-miss'], call_done:['通话结束','b-out'], call_blocked:['已拦截','b-miss']};
  h.innerHTML = d.history.map(x=>{
    const [lb,cls] = labels[x.kind] || [x.kind,''];
    const dur = x.duration!=null ? ` (${x.duration}秒)` : '';
    return `<div class="item"><div><span class="badge ${cls}">${lb}</span><b>${x.number}</b> <span style="color:var(--muted);font-size:12px;">${x.ts}${dur}</span><div class="msg">${(x.text||'').replace(/</g,'&lt;')}</div></div><div style="display:flex;gap:6px;"><button class="sec" onclick="document.getElementById('smsNum').value='${x.number}';document.getElementById('callNum').value='${x.number}';">填入</button><button class="sec" onclick="blockNum('${x.number}')">拉黑</button></div></div>`;
  }).join('');
}
async function sendSms(){
  const number = document.getElementById('smsNum').value.trim();
  const text = document.getElementById('smsText').value.trim();
  if(!number||!text) return toast('请填写号码和内容');
  const r = await fetch('/api/sms',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({number,text})});
  const d = await r.json(); toast(d.ok ? '短信已发送' : ('发送失败: '+d.error));
  if(d.ok){ document.getElementById('smsText').value=''; loadStatus(); }
}
async function makeCall(){
  const number = document.getElementById('callNum').value.trim();
  if(!number) return toast('请填写号码');
  const r = await fetch('/api/call',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({number})});
  const d = await r.json(); toast(d.ok ? ('正在振铃你的 ' + (d.target || 'SIP 客户端') + '...') : d.error);
}
async function testTg(){
  const r = await fetch('/api/test_tg',{method:'POST'}); const d = await r.json();
  toast(d.ok ? '已发送测试消息到当前通知渠道' : '发送失败');
}
async function setChannel(){
  const channel = document.getElementById('channelSel').value;
  const r = await fetch('/api/channel',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({channel})});
  const d = await r.json();
  toast(d.ok ? ('渠道已切换为: ' + channel) : ('切换失败: ' + d.error));
}
async function setSipMode(){
  const sip_mode = document.getElementById('sipModeSel').value;
  const r = await fetch('/api/sip_mode',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({sip_mode})});
  const d = await r.json();
  toast(d.ok ? ('SIP 路由已切换为: ' + sip_mode) : ('切换失败: ' + d.error));
}
async function setUrgent(){
  const urgent = document.getElementById('urgentChk').checked;
  const r = await fetch('/api/urgent',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({urgent})});
  const d = await r.json();
  toast(d.ok ? ('来电加急已' + (urgent ? '开启' : '关闭')) : ('设置失败: ' + d.error));
}
async function setRetry(){
  let seconds = Number(document.getElementById('retrySec').value || 1);
  seconds = Math.max(0.5, Math.min(10, seconds));
  document.getElementById('retrySec').value = seconds;
  const r = await fetch('/api/ring_retry',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({seconds})});
  const d = await r.json();
  toast(d.ok ? ('重试间隔已设为 ' + d.ring_retry_sec + ' 秒') : ('设置失败: ' + d.error));
}
async function setSpam(){
  const enabled = document.getElementById('spamChk').checked;
  const r = await fetch('/api/spam',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({enabled})});
  const d = await r.json();
  toast(d.ok ? ('骚扰拦截已' + (enabled ? '开启' : '关闭')) : ('设置失败: ' + d.error));
}
async function blockNum(number){
  if(!number || number==='未知号码') return toast('无效号码');
  const r = await fetch('/api/spam',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({action:'add',number})});
  const d = await r.json();
  toast(d.ok ? ('已拉黑 ' + number) : ('操作失败: ' + d.error));
}
async function hangupCall(){
  const r = await fetch('/api/hangup',{method:'POST'}); const d = await r.json();
  toast(d.ok ? '已发送挂断指令' : '挂断失败');
  loadStatus();
}
loadStatus(); setInterval(loadStatus, 8000);
</script>
</body>
</html>"""

def get_status_snapshot(modem: ModemController):
    csq_lines = "\n".join(modem.send_at("AT+CSQ")["lines"])
    cops_lines = "\n".join(modem.send_at("AT+COPS?")["lines"])
    csq_m = re.search(r"\+CSQ:\s*(\d+)", csq_lines)
    csq_str = csq_lines
    if csq_m:
        v = int(csq_m.group(1))
        dbm = -113 + 2 * v if v < 32 else None
        csq_str = f"{v}/31 ({dbm} dBm)" if dbm is not None else csq_lines
    cops_m = re.search(r'"([^"]+)"', cops_lines)
    op_str = cops_m.group(1) if cops_m else cops_lines
    sip_online = False
    try:
        sip = subprocess.check_output(["asterisk", "-rx", "pjsip show endpoint 1001"], text=True, stderr=subprocess.STDOUT)
        sip_online = "Avail" in sip or "Not in use" in sip
    except Exception:
        pass
    vps_st = modem._get_vps_trunk_state()
    cfg = load_lark_config()
    return {
        "csq": csq_str,
        "operator": op_str,
        "sip_online": sip_online,
        "sip_mode": get_sip_mode(cfg),
        "vps_trunk_name": vps_st["trunk"],
        "vps_trunk_configured": vps_st["configured"],
        "vps_trunk_online": vps_st["available"],
        "call_state": modem.call_state,
        "notify_channel": (cfg.get("notify_channel") or "both").lower(),
        "lark_urgent_call": bool(cfg.get("lark_urgent_call", True)),
        "ring_retry_sec": max(0.5, min(10.0, float(cfg.get("ring_retry_sec", 1)))),
        "spam_block_enabled": bool(cfg.get("spam_block_enabled", True)),
        "blocked_numbers": list(cfg.get("blocked_numbers") or []),
        "history": load_history(),
    }

def start_web_server(modem: ModemController):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass
        def _json(self, code, obj):
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        def do_GET(self):
            if self.path == "/" or self.path.startswith("/?"):
                body = WEB_HTML.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/api/status":
                self._json(200, get_status_snapshot(modem))
            else:
                self._json(404, {"error": "not found"})
        def do_POST(self):
            length = int(self.headers.get("Content-Length", 0))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                data = json.loads(raw.decode("utf-8"))
            except Exception:
                data = {}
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
                cfg = load_lark_config()
                cfg["sip_mode"] = sm
                save_lark_config(cfg)
                self._json(200, {"ok": True, "sip_mode": sm})
            elif self.path == "/api/test_tg":
                tg_send("🔔 来自 Web 管理面板的测试消息")
                self._json(200, {"ok": True})
            elif self.path == "/api/hangup":
                modem.send_at("AT+CHUP")
                try:
                    subprocess.Popen(["asterisk", "-rx", "channel request hangup all"])
                except Exception:
                    pass
                if modem.call_state != "idle":
                    modem._handle_call_end()
                self._json(200, {"ok": True})
            elif self.path == "/api/channel":
                ch = str(data.get("channel", "")).lower()
                if ch not in ("telegram", "lark", "both"):
                    return self._json(400, {"ok": False, "error": "invalid channel"})
                cfg = load_lark_config()
                cfg["notify_channel"] = ch
                save_lark_config(cfg)
                self._json(200, {"ok": True, "channel": ch})
            elif self.path == "/api/urgent":
                val = bool(data.get("urgent", True))
                cfg = load_lark_config()
                cfg["lark_urgent_call"] = val
                save_lark_config(cfg)
                self._json(200, {"ok": True, "lark_urgent_call": val})
            elif self.path == "/api/ring_retry":
                try:
                    sec = float(data.get("seconds", 1))
                except Exception:
                    return self._json(400, {"ok": False, "error": "invalid seconds"})
                sec = max(0.5, min(10.0, sec))
                cfg = load_lark_config()
                cfg["ring_retry_sec"] = sec
                save_lark_config(cfg)
                self._json(200, {"ok": True, "ring_retry_sec": sec})
            elif self.path == "/api/spam":
                cfg = load_lark_config()
                if "enabled" in data:
                    cfg["spam_block_enabled"] = bool(data["enabled"])
                action = str(data.get("action", "")).lower()
                num = re.sub(r"[ ().-]", "", str(data.get("number", "")).strip())
                bl = list(cfg.get("blocked_numbers") or [])
                if action == "add" and num:
                    if num not in bl:
                        bl.append(num)
                    cfg["blocked_numbers"] = bl
                elif action == "remove" and num:
                    cfg["blocked_numbers"] = [x for x in bl if x != num]
                save_lark_config(cfg)
                self._json(200, {"ok": True, "spam_block_enabled": bool(cfg.get("spam_block_enabled", True)), "blocked_numbers": cfg.get("blocked_numbers") or []})
            elif self.path == "/api/lark_auth":
                oid = str(data.get("open_id", "")).strip()
                if not oid:
                    return self._json(400, {"allowed": False})
                cfg = load_lark_config()
                bound = cfg.get("lark_open_id") or ""
                if not bound:
                    cfg["lark_open_id"] = oid
                    save_lark_config(cfg)
                    bound = oid
                self._json(200, {"allowed": oid == bound, "channel": (cfg.get("notify_channel") or "both").lower()})
            else:
                self._json(404, {"error": "not found"})

    class DualStackHTTPServer(ThreadingHTTPServer):
        address_family = socket.AF_INET6
        def server_bind(self):
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
            super().server_bind()

    srv = DualStackHTTPServer(("::", WEB_PORT), Handler)
    srv.serve_forever()

if __name__ == "__main__":
    modem = ModemController()
    threading.Thread(target=run_lark_token_refresher, daemon=True).start()
    threading.Thread(target=run_audiosocket_server, args=(modem,), daemon=True).start()
    threading.Thread(target=start_web_server, args=(modem,), daemon=True).start()
    threading.Thread(target=tg_send, args=(f"🟢 树莓派 4G 电话/短信网关已启动！（管理面板端口：{WEB_PORT}）",), daemon=True).start()
    run_telegram_loop(modem)
