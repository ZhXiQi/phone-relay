import json
import math
import os
import re
import threading
import time
import urllib.parse
import urllib.request

DATA_DIR = os.environ.get("PHONE_RELAY_DATA_DIR", "/opt/phone-relay")
HISTORY_FILE = os.environ.get("PHONE_RELAY_HISTORY_FILE", os.path.join(DATA_DIR, "history.json"))
LOC_CACHE_FILE = os.environ.get("PHONE_RELAY_LOC_CACHE_FILE", os.path.join(DATA_DIR, "phone_loc_cache.json"))
SPAM_CACHE_FILE = os.environ.get("PHONE_RELAY_SPAM_CACHE_FILE", os.path.join(DATA_DIR, "spam_cache.json"))
LARK_CONFIG_FILE = os.environ.get("PHONE_RELAY_CONFIG_FILE", os.path.join(DATA_DIR, "lark_config.json"))
DIAL_TARGET_FILE = os.environ.get("PHONE_RELAY_DIAL_TARGET_FILE", "/var/run/asterisk/sim7600_dial_target")

BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
try:
    ALLOWED_CHAT_ID = int(os.environ.get("TELEGRAM_ALLOWED_CHAT_ID", "0") or "0")
except ValueError:
    ALLOWED_CHAT_ID = 0

HISTORY_LOCK = threading.Lock()
LOC_CACHE_LOCK = threading.Lock()
SPAM_CACHE_LOCK = threading.Lock()
LARK_CONFIG_LOCK = threading.Lock()

DEFAULT_SPAM_KEYWORDS = ["骚扰", "诈骗", "广告", "推销", "中介", "催收", "贷款", "响一声"]

_LAST_GOOD_CONFIG = None
_LAST_GOOD_CONFIG_PATH = None


def _default_lark_config():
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
        "spam_keywords": list(DEFAULT_SPAM_KEYWORDS),
        "at_port": "/dev/ttyUSB2",
        "pcm_port": "/dev/ttyUSB4",
        "audiosocket_host": "127.0.0.1",
        "audiosocket_port": 9092,
        "web_port": 8088,
        "web_auth_token": "",
        "web_allowed_hosts": [],
        "hat_flight_gpio": 4,
        "hat_pwrkey_gpio": 6,
        "post_call_pcm_reset": True,
        "auto_volte_mbn": True,
    }


def _atomic_write_json(path, obj, mode=0o600, indent=None):
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode if mode is not None else 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=indent)
    if mode is not None:
        os.chmod(tmp, mode)
    os.replace(tmp, path)


def _read_lark_config_unlocked(strict_on_corrupt=False):
    global _LAST_GOOD_CONFIG, _LAST_GOOD_CONFIG_PATH
    try:
        with open(LARK_CONFIG_FILE, "r", encoding="utf-8") as f:
            raw = f.read()
    except FileNotFoundError:
        return _default_lark_config()
    except OSError as e:
        if strict_on_corrupt:
            raise RuntimeError(f"无法读取配置文件 {LARK_CONFIG_FILE}: {e}") from None
        if _LAST_GOOD_CONFIG is not None and _LAST_GOOD_CONFIG_PATH == LARK_CONFIG_FILE:
            return json.loads(json.dumps(_LAST_GOOD_CONFIG))
        return _default_lark_config()

    if not raw.strip():
        return _default_lark_config()

    try:
        cfg = json.loads(raw)
        if not isinstance(cfg, dict):
            raise ValueError("top-level JSON must be an object")
        _LAST_GOOD_CONFIG = json.loads(raw)
        _LAST_GOOD_CONFIG_PATH = LARK_CONFIG_FILE
        return cfg
    except Exception as e:
        print(f"WARNING: Invalid JSON in {LARK_CONFIG_FILE} ({e}); refusing to clobber existing file.", flush=True)
        if strict_on_corrupt:
            raise RuntimeError("配置文件 lark_config.json JSON 格式损坏，已拒绝覆盖写入以保护密钥") from None
        if _LAST_GOOD_CONFIG is not None and _LAST_GOOD_CONFIG_PATH == LARK_CONFIG_FILE:
            return json.loads(json.dumps(_LAST_GOOD_CONFIG))
        return _default_lark_config()


def load_lark_config():
    with LARK_CONFIG_LOCK:
        return _read_lark_config_unlocked(strict_on_corrupt=False)


def save_lark_config(cfg):
    global _LAST_GOOD_CONFIG, _LAST_GOOD_CONFIG_PATH
    with LARK_CONFIG_LOCK:
        _atomic_write_json(LARK_CONFIG_FILE, cfg, mode=0o600, indent=2)
        _LAST_GOOD_CONFIG = json.loads(json.dumps(cfg))
        _LAST_GOOD_CONFIG_PATH = LARK_CONFIG_FILE


def update_lark_config(mutator):
    """Atomically load, mutate, and save lark_config.json under LARK_CONFIG_LOCK without clobbering corrupt files."""
    global _LAST_GOOD_CONFIG, _LAST_GOOD_CONFIG_PATH
    with LARK_CONFIG_LOCK:
        cfg = _read_lark_config_unlocked(strict_on_corrupt=True)
        mutator(cfg)
        _atomic_write_json(LARK_CONFIG_FILE, cfg, mode=0o600, indent=2)
        _LAST_GOOD_CONFIG = json.loads(json.dumps(cfg))
        _LAST_GOOD_CONFIG_PATH = LARK_CONFIG_FILE
        return cfg


def safe_ring_retry_sec(val, default=1.0):
    try:
        f = float(default if val is None else val)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(f):
        return default
    return max(0.5, min(10.0, f))


def safe_telegram_chat_id(cfg=None):
    if cfg is None:
        cfg = load_lark_config()
    raw = cfg.get("telegram_allowed_chat_id")
    if raw is None or raw == "":
        return ALLOWED_CHAT_ID
    try:
        return int(raw) or ALLOWED_CHAT_ID
    except (TypeError, ValueError):
        return ALLOWED_CHAT_ID


def get_runtime_settings(cfg=None):
    if cfg is None:
        cfg = load_lark_config()
    at_port = str(os.environ.get("AT_PORT") or cfg.get("at_port") or "/dev/ttyUSB2").strip()
    pcm_port = str(os.environ.get("PCM_PORT") or cfg.get("pcm_port") or "/dev/ttyUSB4").strip()
    audiosocket_host = str(os.environ.get("AUDIOSOCKET_HOST") or cfg.get("audiosocket_host") or "127.0.0.1").strip()
    try:
        audiosocket_port = int(os.environ.get("AUDIOSOCKET_PORT") or cfg.get("audiosocket_port") or 9092)
    except (TypeError, ValueError):
        audiosocket_port = 9092
    try:
        web_port = int(os.environ.get("WEB_PORT") or cfg.get("web_port") or 8088)
    except (TypeError, ValueError):
        web_port = 8088
    return {
        "at_port": at_port,
        "pcm_port": pcm_port,
        "audiosocket_host": audiosocket_host,
        "audiosocket_port": audiosocket_port,
        "web_port": web_port,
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


def get_web_auth_token(cfg=None):
    if cfg is None:
        cfg = load_lark_config()
    return str(os.environ.get("WEB_AUTH_TOKEN") or cfg.get("web_auth_token") or "").strip()


def get_web_allowed_hosts(cfg=None):
    if cfg is None:
        cfg = load_lark_config()
    hosts = set()
    env_hosts = os.environ.get("WEB_ALLOWED_HOSTS", "")
    for item in env_hosts.split(","):
        h = item.strip().lower().rstrip(".")
        if h:
            hosts.add(h)
    raw_list = cfg.get("web_allowed_hosts") or []
    if isinstance(raw_list, list):
        for item in raw_list:
            h = str(item or "").strip().lower().rstrip(".")
            if h:
                hosts.add(h)
    return hosts


def load_history():
    with HISTORY_LOCK:
        try:
            with open(HISTORY_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, list) else []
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
                if not isinstance(items, list):
                    items = []
        except Exception:
            items = []
        items.insert(0, entry)
        items = items[:200]
        try:
            _atomic_write_json(HISTORY_FILE, items)
        except Exception as e:
            print("History save err:", e, flush=True)


def _http_get_text(url, timeout=1.0, user_agent="Mozilla/5.0", max_bytes=262144):
    req = urllib.request.Request(url, headers={"User-Agent": user_agent})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read(max_bytes).decode("utf-8", errors="ignore")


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
        raw = _http_get_text(
            f"https://cx.shouji.360.cn/phonearea.php?number={urllib.parse.quote(digits)}",
            timeout=max_time,
        )
        res = json.loads(raw)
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
            try:
                _atomic_write_json(LOC_CACHE_FILE, cache)
            except Exception:
                pass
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
    fetch_ok = False
    try:
        html = _http_get_text(
            f"https://www.so.com/s?q={urllib.parse.quote(digits)}",
            timeout=max_time,
        )
        fetch_ok = True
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
    if fetch_ok:
        with SPAM_CACHE_LOCK:
            try:
                with open(SPAM_CACHE_FILE, "r", encoding="utf-8") as f:
                    cache = json.load(f)
            except Exception:
                cache = {}
            cache[digits] = {"tag": tag, "ts": now}
            if len(cache) > 5000:
                cache.pop(next(iter(cache)))
            try:
                _atomic_write_json(SPAM_CACHE_FILE, cache)
            except Exception:
                pass
    return tag, fetch_ok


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
        kws = cfg.get("spam_keywords") or list(DEFAULT_SPAM_KEYWORDS)
        tag, _ = lookup_online_spam(digits, kws, max_time=max_time, cache_only=not allow_online)
        if tag:
            return True, f"在线标记({tag})"
    return False, ""
