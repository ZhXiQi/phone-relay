#!/usr/bin/env python3
"""Phone Relay entrypoint: SIM7600 4G SMS & VoIP Gateway."""
import re
import subprocess
import threading
import time

from phone_relay.audio_bridge import run_audiosocket_server
from phone_relay.config import (
    BOT_TOKEN,
    get_runtime_settings,
    get_sip_mode,
    load_lark_config,
    safe_ring_retry_sec,
    safe_telegram_chat_id,
    update_lark_config,
)
from phone_relay.modem import ModemController
from phone_relay.notify import run_lark_token_refresher, tg_api, tg_send, tg_send_raw
from phone_relay.web import start_web_server


def run_telegram_loop(modem: ModemController):
    offset = 0
    last_err_log = 0.0
    while True:
        try:
            cfg = load_lark_config()
            tok = cfg.get("telegram_bot_token") or BOT_TOKEN
            allowed_id = safe_telegram_chat_id(cfg)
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
                    update_lark_config(lambda c: c.__setitem__("lark_urgent_call", val))
                    tg_send_raw(f"✅ Lark 来电加急已{'开启' if val else '关闭'}")
                    continue
                ret_m = re.match(r"^/retry\s+(\d+(?:\.\d+)?)$", text, re.I)
                if ret_m:
                    sec = safe_ring_retry_sec(ret_m.group(1))
                    update_lark_config(lambda c: c.__setitem__("ring_retry_sec", sec))
                    tg_send_raw(f"✅ 来电重试振铃间隔已设为：{sec:g} 秒")
                    continue
                spam_m = re.match(r"^/spam\s+(on|off)$", text, re.I)
                if spam_m:
                    val = spam_m.group(1).lower() == "on"
                    update_lark_config(lambda c: c.__setitem__("spam_block_enabled", val))
                    tg_send_raw(f"✅ 骚扰电话拦截已{'开启' if val else '关闭'}")
                    continue
                blk_m = re.match(r"^/block\s+(\+?[\d*#(). -]{2,32})$", text, re.I)
                if blk_m:
                    item = re.sub(r"[ ().-]", "", blk_m.group(1))

                    def _add_blk(c, num=item):
                        bl = list(c.get("blocked_numbers") or [])
                        if num not in bl:
                            bl.append(num)
                        c["blocked_numbers"] = bl

                    update_lark_config(_add_blk)
                    tg_send_raw(f"🛡️ 已加入拦截黑名单：{item}")
                    continue
                ublk_m = re.match(r"^/unblock\s+(\+?[\d*#(). -]{2,32})$", text, re.I)
                if ublk_m:
                    item = re.sub(r"[ ().-]", "", ublk_m.group(1))
                    update_lark_config(
                        lambda c, num=item: c.__setitem__(
                            "blocked_numbers",
                            [x for x in (c.get("blocked_numbers") or []) if x != num],
                        )
                    )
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
                    update_lark_config(lambda c: c.__setitem__("notify_channel", new_ch))
                    tg_send_raw(f"✅ 通知渠道已切换为：{new_ch}")
                    continue
                sm_m = re.match(r"^/sipmode\s+(local|vps|both)$", text, re.I)
                if sm_m:
                    new_sm = sm_m.group(1).lower()
                    update_lark_config(lambda c: c.__setitem__("sip_mode", new_sm))
                    sm_label = {
                        "local": "本地直连 (Linphone)",
                        "vps": "VPS PushKit (CallKit)",
                        "both": "双路同振 (本地+VPS)",
                    }[new_sm]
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
                    csq, op = modem.get_modem_status_cached()
                    sip_line = []
                    try:
                        sip = subprocess.check_output(
                            ["asterisk", "-rx", "pjsip show endpoint 1001"],
                            text=True, stderr=subprocess.STDOUT, timeout=2.5,
                        )
                        sip_line = [l for l in sip.splitlines() if "1001" in l][:2]
                    except Exception:
                        pass
                    vps_st = modem._get_vps_trunk_state()
                    vps_txt = "在线 (PushKit)" if vps_st["available"] else ("离线" if vps_st["configured"] else "未配置")
                    tg_send_raw(
                        f"📡 运营商：{op}\n📶 信号：{csq}\n\n"
                        f"☎️ SIP 状态（模式: {sm_now}）：\n" + ("\n".join(sip_line) or "离线") +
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
                    modem.hangup_active_call()
                    tg_send_raw("📵 已发送挂断指令")
        except Exception as e:
            ch_now = (load_lark_config().get("notify_channel") or "both").lower()
            now_err = time.monotonic()
            if ch_now != "lark" or (now_err - last_err_log) >= 1800:
                print("TG poll error:", e, flush=True)
                last_err_log = now_err
            time.sleep(60 if ch_now == "lark" else 5)


def main():
    settings = get_runtime_settings()
    modem = ModemController()
    threading.Thread(target=run_lark_token_refresher, daemon=True).start()
    threading.Thread(target=run_audiosocket_server, args=(modem,), daemon=True).start()
    threading.Thread(target=start_web_server, args=(modem,), daemon=True).start()
    threading.Thread(
        target=tg_send,
        args=(f"🟢 树莓派 4G 电话/短信网关已启动！（管理面板端口：{settings['web_port']}）",),
        daemon=True,
    ).start()
    run_telegram_loop(modem)


if __name__ == "__main__":
    main()
