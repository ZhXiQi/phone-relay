import json
import threading
import time
import urllib.error
import urllib.request

from .config import BOT_TOKEN, load_lark_config, safe_telegram_chat_id

_LARK_TOKEN_CACHE = {"token": "", "exp": 0.0}
_LARK_TOKEN_LOCK = threading.Lock()
_LARK_TOKEN_EXPIRED_CODES = {99991661, 99991663, 99991664, 99991668}


def _http_json(url, payload=None, headers=None, method=None, timeout=10, redact_tokens=()):
    data = None
    req_headers = dict(headers or {})
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw)
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", errors="replace")
            return json.loads(body)
        except Exception:
            msg = f"HTTP {e.code}: {body[:200] or e.reason}"
            for tok in redact_tokens:
                if tok:
                    msg = msg.replace(tok, "***")
            raise RuntimeError(msg) from None
    except Exception as e:
        msg = str(e)
        for tok in redact_tokens:
            if tok:
                msg = msg.replace(tok, "***")
        raise RuntimeError(msg) from None


def tg_api(method, payload=None, timeout=35):
    cfg = load_lark_config()
    tok = cfg.get("telegram_bot_token") or BOT_TOKEN
    if not tok:
        raise RuntimeError("telegram_bot_token not configured")
    url = f"https://api.telegram.org/bot{tok}/{method}"
    try:
        res = _http_json(url, payload=payload, timeout=timeout, redact_tokens=(tok,))
    except Exception as e:
        raise RuntimeError(f"tg_api({method}) failed: {e}") from None
    if not isinstance(res, dict) or not res.get("ok"):
        desc = res.get("description") if isinstance(res, dict) else str(res)
        raise RuntimeError(f"tg_api({method}) error: {desc or res}")
    return res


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
        res = _http_json(
            f"{domain}/open-apis/auth/v3/tenant_access_token/internal",
            payload={"app_id": app_id, "app_secret": app_secret},
            timeout=10,
            redact_tokens=(app_secret,),
        )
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
        domain = (cfg.get("lark_domain") or "https://open.larksuite.com").rstrip("/")
        payload = {
            "receive_id": open_id,
            "msg_type": "text",
            "content": json.dumps({"text": text}, ensure_ascii=False),
        }
        tok = lark_get_token(cfg)
        if not tok:
            print("Lark send error: failed to get tenant_access_token", flush=True)
            return
        res = _http_json(
            f"{domain}/open-apis/im/v1/messages?receive_id_type=open_id",
            payload=payload,
            headers={"Authorization": f"Bearer {tok}"},
            timeout=10,
            redact_tokens=(tok,),
        )
        # Auto-refresh token once if Lark reports an expired/invalid tenant_access_token
        if res.get("code", 0) in _LARK_TOKEN_EXPIRED_CODES:
            tok = lark_get_token(cfg, force_refresh=True)
            if tok:
                res = _http_json(
                    f"{domain}/open-apis/im/v1/messages?receive_id_type=open_id",
                    payload=payload,
                    headers={"Authorization": f"Bearer {tok}"},
                    timeout=10,
                    redact_tokens=(tok,),
                )
        if res.get("code", 0) != 0:
            print("Lark send error:", res, flush=True)
            return
        msg_id = (res.get("data") or {}).get("message_id")
        if urgent and msg_id:
            ures = _http_json(
                f"{domain}/open-apis/im/v1/messages/{msg_id}/urgent_app?user_id_type=open_id",
                payload={"user_id_list": [open_id]},
                headers={"Authorization": f"Bearer {tok}"},
                method="PATCH",
                timeout=10,
                redact_tokens=(tok,),
            )
            if ures.get("code", 0) != 0:
                print("Lark urgent warn:", ures, flush=True)
    except Exception as e:
        print("Lark send error:", e, flush=True)


def tg_send_raw(text):
    cfg = load_lark_config()
    tok = cfg.get("telegram_bot_token") or BOT_TOKEN
    chat_id = safe_telegram_chat_id(cfg)
    if not tok or not chat_id:
        return
    try:
        tg_api("sendMessage", {"chat_id": chat_id, "text": text}, timeout=10)
    except Exception as e:
        print("TG send error:", e, flush=True)


def tg_send(text, urgent=False):
    ch = (load_lark_config().get("notify_channel") or "both").lower()
    if ch in ("telegram", "both"):
        tg_send_raw(text)
    if ch in ("lark", "both"):
        lark_send(text, urgent=urgent)
