import os
import queue
import re
import select
import subprocess
import termios
import threading
import time

from .config import (
    _norm_num,
    add_history,
    check_spam_block,
    format_num_with_loc,
    get_runtime_settings,
    get_sip_mode,
    get_vps_trunk_name,
    load_lark_config,
    lookup_online_spam,
    lookup_phone_location,
    safe_ring_retry_sec,
)
from .notify import tg_send
from .pdu import decode_pdu, encode_pdu_parts

_CALL_RESULT_CODES = ("NO CARRIER", "BUSY", "NO ANSWER", "NO DIALTONE")
_VALID_DTMF_CHARS = frozenset("0123456789*#ABCD")
_CARRIER_MBN_MAP = (
    (("46000", "46002", "46004", "46007", "46008", "46013", "46020"), "Volte_OpenMkt-Commercial-CMCC", "中国移动"),
    (("46001", "46006", "46009", "46010"), "CU_VoLTE", "中国联通"),
    (("46003", "46005", "46011", "46012"), "VoLTE_OpenMkt-Commercial-CT", "中国电信"),
)


def _get_gpio_pin(cfg, key, default):
    raw = cfg.get(key, default)
    try:
        return int(raw) if raw is not None and str(raw).strip() != "" else -1
    except (TypeError, ValueError):
        return -1


def _resolve_carrier_mbn(imsi):
    s = re.sub(r"\D", "", str(imsi or ""))
    if len(s) < 5:
        return None, ""
    plmn5 = s[:5]
    for prefixes, mbn_name, label in _CARRIER_MBN_MAP:
        if plmn5 in prefixes:
            return mbn_name, label
    return None, ""


def open_serial_raw(path):
    fd = os.open(path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    attrs = termios.tcgetattr(fd)
    attrs[0] = 0
    attrs[1] = 0
    attrs[2] = termios.B115200 | termios.CS8 | termios.CREAD | termios.CLOCAL
    attrs[3] = 0
    attrs[4] = termios.B115200
    attrs[5] = termios.B115200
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


def _run_asterisk_async(cmd):
    def _runner():
        try:
            subprocess.run(
                cmd,
                timeout=15,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
        except Exception:
            pass
    threading.Thread(target=_runner, daemon=True).start()


class ModemController:
    def __init__(self, auto_connect=True):
        settings = get_runtime_settings()
        self.at_port = settings["at_port"]
        self.pcm_port = settings["pcm_port"]

        self.lock = threading.Lock()
        self._fd_lock = threading.Lock()
        self._waiters_lock = threading.Lock()
        self._ring_lock = threading.Lock()
        self._bridge_lock = threading.Lock()
        self._pcm_enable_lock = threading.Lock()
        self._pcm_reset_lock = threading.Lock()
        self._dtmf_lock = threading.Lock()
        self._dtmf_queue = queue.Queue(maxsize=32)
        self._dtmf_worker_running = False
        self._sms_parts_lock = threading.Lock()
        self._sms_reading_lock = threading.Lock()
        self._sms_reading_indices = set()
        self._ring_timer = None
        self.fd = None
        self.modem_online = False
        self._suppress_reconnect = False
        self.pcm_8k_ok = True
        self.pcm_session_dirty = False
        self.pcm_resetting = False
        self._creset_attempted = False
        self._mbn_rebooted_for = ""
        self.buf = b""
        self.waiters = []
        self._last_timeout_ts = 0.0
        self.call_state = "idle"
        self.call_direction = ""
        self.call_answered = False
        self._call_gen = 0
        self.caller_num = ""
        self.call_start_ts = 0.0
        self.call_notified = False
        self.sms_parts = {}
        self.pcm_stop_event = threading.Event()
        self.pcm_ready = threading.Event()
        self._last_csq = "-"
        self._last_op = "未知"
        self._status_ts = 0.0

        if auto_connect:
            self._try_connect(initial=True)
            self.reader_thread = threading.Thread(target=self._read_loop, daemon=True)
            self.reader_thread.start()
            if self.modem_online:
                self.init_modem()

    def _add_waiter(self, waiter):
        with self._waiters_lock:
            self.waiters.append(waiter)

    def _remove_waiter(self, waiter):
        with self._waiters_lock:
            if waiter in self.waiters:
                self.waiters.remove(waiter)

    def _try_connect(self, initial=False):
        with self._fd_lock:
            if self.fd is not None:
                return True
            if not os.path.exists(self.at_port):
                if initial:
                    print(f"SIM7600 AT port {self.at_port} not found at startup; will auto-reconnect.", flush=True)
                self.modem_online = False
                return False
            try:
                self.fd = open_serial_raw(self.at_port)
                self.buf = b""
                self.modem_online = True
                print(f"SIM7600 AT port {self.at_port} connected.", flush=True)
                return True
            except Exception as e:
                if initial:
                    print(f"SIM7600 open error: {e}; will auto-reconnect.", flush=True)
                self.fd = None
                self.modem_online = False
                return False

    def _mark_disconnected(self, reason=""):
        was_online = False
        with self._fd_lock:
            was_online = self.modem_online or (self.fd is not None)
            old_fd = self.fd
            self.fd = None
            self.modem_online = False
            self.buf = b""
            if old_fd is not None:
                try:
                    os.close(old_fd)
                except Exception:
                    pass
        with self._waiters_lock:
            pending = list(self.waiters)
        for item in pending:
            ev, res = item[0], item[1]
            res["status"] = "MODEM_OFFLINE"
            ev.set()
        self.pcm_stop_event.set()
        if self.call_state != "idle":
            self._handle_call_end()
        if was_online:
            print(f"SIM7600 disconnected ({reason}); waiting for {self.at_port} to recover...", flush=True)

    def _power_cycle_hat_gpio(self, pwrkey_pin):
        """Cold power-cycle a 40-pin stacked SIM7600 HAT via BCM GPIO6 (PWRKEY) when software reset cannot clear DSP latch."""
        if pwrkey_pin < 0 or not os.path.exists("/usr/bin/pinctrl"):
            return False
        print(f"Cold power-cycling SIM7600 via GPIO{pwrkey_pin} (PWRKEY 3.2s shutdown)...", flush=True)
        self._suppress_reconnect = True
        try:
            self._mark_disconnected("GPIO PWRKEY power-cycle")
            subprocess.run(["/usr/bin/pinctrl", "set", str(pwrkey_pin), "op", "dh"], timeout=2.0, check=False)
            time.sleep(3.2)
            subprocess.run(["/usr/bin/pinctrl", "set", str(pwrkey_pin), "op", "dl"], timeout=2.0, check=False)
            for _ in range(60):
                time.sleep(0.5)
                if not os.path.exists(self.at_port):
                    break
            if os.path.exists(self.at_port):
                print(f"GPIO{pwrkey_pin} PWRKEY did not power off {self.at_port}; falling back to AT+CFUN=6", flush=True)
                return False
            time.sleep(3.0)
            if not os.path.exists(self.at_port):
                print(f"Pulsing GPIO{pwrkey_pin} HIGH 1.2s to cold-boot SIM7600...", flush=True)
                subprocess.run(["/usr/bin/pinctrl", "set", str(pwrkey_pin), "op", "dh"], timeout=2.0, check=False)
                time.sleep(1.2)
                subprocess.run(["/usr/bin/pinctrl", "set", str(pwrkey_pin), "op", "dl"], timeout=2.0, check=False)
            return True
        finally:
            self._suppress_reconnect = False

    def _check_volte_ims_status(self, wait_secs=0.0):
        """Check VoLTE IMS bearer ('ims', typically cid=2) without stealing cid=2 via manual AT+CGACT=1,2."""
        if not self.modem_online or self.call_state != "idle":
            return False
        cgd = self.send_at("AT+CGDCONT?", timeout=3.0)
        if cgd.get("status") != "OK":
            return False
        ims_cid = None
        for line in cgd.get("lines", []):
            m = re.match(r'\+CGDCONT:\s*(\d+)\s*,\s*"[^"]*"\s*,\s*"([^"]*)"', line)
            if m and m.group(2).strip().lower() == "ims":
                ims_cid = int(m.group(1))
                break
        if ims_cid is None:
            return False
        deadline = time.monotonic() + max(0.0, float(wait_secs))
        while True:
            cga = self.send_at("AT+CGACT?", timeout=3.0)
            if cga.get("status") != "OK":
                return False
            cga_txt = "\n".join(cga.get("lines", []))
            if re.search(rf"\+CGACT:\s*{ims_cid}\s*,\s*1\b", cga_txt):
                print(f"init VoLTE IMS bearer (cid={ims_cid}): active", flush=True)
                return True
            if time.monotonic() >= deadline or not self.modem_online or self.call_state != "idle":
                print(f"init VoLTE IMS bearer (cid={ims_cid}): pending internal IMS registration", flush=True)
                return False
            time.sleep(2.0)

    def _ensure_carrier_volte_mbn(self, cfg):
        """Auto-select SIM7600's built-in VoLTE MBN profile matching the inserted SIM's IMSI (CMCC / Unicom / Telecom)."""
        if not cfg.get("auto_volte_mbn", True) or not self.modem_online or self.call_state != "idle":
            return False

        # Ensure auto APN matching is active so CT/CU/CMCC data + IMS APNs populate cleanly
        apn_q = self.send_at("AT+CAUTOAPN?", timeout=2.5)
        if apn_q.get("status") == "OK" and "+CAUTOAPN: 0" in " ".join(apn_q.get("lines", [])):
            self.send_at("AT+CAUTOAPN=1", timeout=2.5)

        cimi = self.send_at("AT+CIMI", timeout=2.5)
        if cimi.get("status") != "OK":
            return False
        imsi = "".join(cimi.get("lines", []))
        target_mbn, carrier_label = _resolve_carrier_mbn(imsi)
        if not target_mbn:
            return False

        mlist = self.send_at('AT+CMCFG="list"', timeout=3.0)
        if mlist.get("status") != "OK":
            return False
        profiles = {}
        for line in mlist.get("lines", []):
            m = re.match(r'\+CMCFG:\s*([^\s,]+)\s*,\s*([^\s,]+)', line)
            if m:
                profiles[m.group(1).lower()] = (m.group(1), m.group(2).lower())
        if not profiles:
            return False

        entry = profiles.get(target_mbn.lower())
        if not entry:
            print(f"init VoLTE MBN: profile {target_mbn} not found for {carrier_label}", flush=True)
            return False
        exact_name, state = entry
        if state == "active":
            print(f"init VoLTE MBN ({carrier_label}): {exact_name} already active", flush=True)
            return False

        print(f"init VoLTE MBN mismatch for {carrier_label}: switching to {exact_name}...", flush=True)
        sel = self.send_at(f'AT+CMCFG="select","{exact_name}"', timeout=4.0)
        print(f'init AT+CMCFG="select","{exact_name}": {sel.get("status")}', flush=True)
        if sel.get("status") != "OK":
            return False

        if self._mbn_rebooted_for != exact_name and self.call_state == "idle":
            self._mbn_rebooted_for = exact_name
            pwr_pin = _get_gpio_pin(cfg, "hat_pwrkey_gpio", 6)
            self.pcm_resetting = True
            if self._power_cycle_hat_gpio(pwr_pin):
                return True
            self.pcm_resetting = False
            self.send_at("AT+CFUN=6", timeout=3.0)
        return False

    def init_modem(self):
        if not self.modem_online:
            return
        cfg = load_lark_config()
        # Wait for AT parser readiness after cold boot / USB hot-plug and disable echo early
        for _ in range(5):
            if not self.modem_online:
                return
            r_at = self.send_at("ATE0", timeout=2.0)
            if r_at.get("status") == "OK":
                break
            time.sleep(1.0)

        # Ensure RF is enabled (and GPIO4 FLIGHTMODE pulled low if needed) BEFORE SIM/SMS/IMS setup
        cfun = self.send_at("AT+CFUN?", timeout=3.0)
        if not self.modem_online or cfun.get("status") == "MODEM_OFFLINE":
            return
        cfun_txt = " ".join(cfun.get("lines", []))
        cfun_enabled = False
        if cfun.get("status") == "OK" and cfun_txt and "+CFUN: 1" not in cfun_txt:
            print(f"init AT+CFUN? => {cfun_txt}, enabling RF...", flush=True)
            r_cfun = self.send_at("AT+CFUN=1", timeout=5.0)
            hat_gpio_pin = _get_gpio_pin(cfg, "hat_flight_gpio", 4)
            if r_cfun.get("status") != "OK" and hat_gpio_pin >= 0 and os.path.exists("/usr/bin/pinctrl"):
                print(
                    f"AT+CFUN=1 blocked (HAT FLIGHTMODE pin?); pulling GPIO{hat_gpio_pin} low via pinctrl",
                    flush=True,
                )
                try:
                    subprocess.run(["/usr/bin/pinctrl", "set", str(hat_gpio_pin), "op", "dl"], timeout=2.0, check=False)
                    time.sleep(0.5)
                    r_cfun = self.send_at("AT+CFUN=1", timeout=5.0)
                except Exception as e:
                    print(f"pinctrl GPIO{hat_gpio_pin} error: {e}", flush=True)
            print(f"init AT+CFUN=1: {r_cfun.get('status')}", flush=True)
            cfun_enabled = True

        # Wait up to 6s for SIM card readiness after cold boot so CMGF/CNMI/IMS do not fail with SIM busy
        for _ in range(6):
            if not self.modem_online:
                return
            cpin = self.send_at("AT+CPIN?", timeout=2.5)
            cpin_txt = " ".join(cpin.get("lines", []))
            if cpin.get("status") == "OK" and (not cpin_txt or "+CPIN: READY" in cpin_txt):
                break
            if "not inserted" in cpin_txt.lower():
                break
            time.sleep(1.0)

        for cmd in ["ATE0", "AT+CLIP=1", "AT+CMGF=0", "AT+CNMI=2,1,0,0,0", "AT+CPCMFRM=0"]:
            if not self.modem_online:
                return
            res = self.send_at(cmd)
            if res.get("status") == "MODEM_OFFLINE":
                return
            if cmd == "AT+CPCMFRM=0" and res.get("status") != "OK":
                # Audio DSP can take ~1-2s after CFUN=1 / cold boot before accepting CPCMFRM=0
                time.sleep(1.5 if cfun_enabled else 0.6)
                if not self.modem_online:
                    return
                res = self.send_at(cmd)
                if res.get("status") == "MODEM_OFFLINE":
                    return
            print(f"init {cmd}: {res.get('status')}", flush=True)
            if cmd == "AT+CPCMFRM=0":
                if res.get("status") == "OK":
                    self.pcm_8k_ok = True
                    self._creset_attempted = False
                else:
                    frm_q = self.send_at("AT+CPCMFRM?")
                    if frm_q.get("status") == "MODEM_OFFLINE":
                        return
                    frm_txt = " ".join(frm_q.get("lines", []))
                    if "+CPCMFRM: 0" in frm_txt:
                        self.pcm_8k_ok = True
                    elif "+CPCMFRM: 1" in frm_txt:
                        self.pcm_8k_ok = False
                        print(
                            f"WARNING: SIM7600 PCM frame rate latched ({frm_txt}); AudioSocket requires 8kHz (CPCMFRM=0).",
                            flush=True,
                        )
                        if not self._creset_attempted and self.call_state == "idle":
                            self._creset_attempted = True
                            pwr_pin = _get_gpio_pin(cfg, "hat_pwrkey_gpio", 6)
                            if self._power_cycle_hat_gpio(pwr_pin):
                                return
                            print("Issuing AT+CFUN=6 reset fallback...", flush=True)
                            self.send_at("AT+CFUN=6", timeout=3.0)

        if self._ensure_carrier_volte_mbn(cfg):
            return
        try:
            self._check_volte_ims_status(wait_secs=16.0 if self.pcm_resetting else 0.0)
        finally:
            self.pcm_resetting = False

        # Log read-only audio path/gain/mute state after IMS/DSP settles
        audio_diag = []
        for qcmd in ("AT+CSDVC?", "AT+CLVL?", "AT+CMUT?"):
            qres = self.send_at(qcmd, timeout=2.0)
            if qres.get("status") == "MODEM_OFFLINE":
                return
            audio_diag.append(f"{qcmd[:-1]}={' '.join(qres.get('lines', [])) or qres.get('status')}")
        print("init audio state:", ", ".join(audio_diag), flush=True)
        threading.Thread(target=self.flush_stored_sms, daemon=True).start()

    def send_at(self, cmd, timeout=3.0):
        with self.lock:
            fd = self.fd
            if fd is None:
                return {"lines": [], "status": "MODEM_OFFLINE", "prompt": False}
            # Brief quiet drain after a previous timeout so late OK/ERROR doesn't pollute this command
            if self._last_timeout_ts and (time.monotonic() - self._last_timeout_ts) < 0.8:
                time.sleep(0.25)
                self._last_timeout_ts = 0.0
            ev = threading.Event()
            res = {"lines": [], "status": None, "prompt": False}
            waiter = (ev, res, False, str(cmd or "").strip().upper())
            self._add_waiter(waiter)
            try:
                write_all(fd, (cmd + "\r\n").encode("ascii"))
            except OSError as e:
                self._remove_waiter(waiter)
                self._mark_disconnected(f"write {cmd}: {e}")
                return {"lines": [], "status": "MODEM_OFFLINE", "prompt": False}
            done = ev.wait(timeout)
            self._remove_waiter(waiter)
            if not done:
                self._last_timeout_ts = time.monotonic()
                print(f"send_at timeout ({timeout}s): {cmd}", flush=True)
            return res

    def send_sms(self, number, text):
        try:
            parts = encode_pdu_parts(number, text)
        except ValueError as e:
            return False, str(e)
        with self.lock:
            fd = self.fd
            if fd is None:
                return False, "SIM7600 未连接"
            for idx, (tpdu_len, pdu) in enumerate(parts, start=1):
                ev = threading.Event()
                res = {"lines": [], "status": None, "prompt": False}
                w1 = (ev, res, True, "AT+CMGS")
                self._add_waiter(w1)
                try:
                    write_all(fd, f"AT+CMGS={tpdu_len}\r\n".encode("ascii"))
                except OSError as e:
                    self._remove_waiter(w1)
                    self._mark_disconnected(f"sms cmgs: {e}")
                    return False, "SIM7600 连接断开"
                ev.wait(5.0)
                self._remove_waiter(w1)
                if not res["prompt"]:
                    try:
                        os.write(fd, b"\x1b")
                    except OSError:
                        pass
                    return False, f"No > prompt (part {idx}/{len(parts)})"
                ev2 = threading.Event()
                res2 = {"lines": [], "status": None, "prompt": False}
                w2 = (ev2, res2, False, "AT+CMGS_PDU")
                self._add_waiter(w2)
                try:
                    write_all(fd, pdu.encode("ascii") + b"\x1a")
                except OSError as e:
                    self._remove_waiter(w2)
                    self._mark_disconnected(f"sms pdu: {e}")
                    return False, "SIM7600 连接断开"
                ev2.wait(15.0)
                self._remove_waiter(w2)
                if res2["status"] != "OK":
                    err_info = "\n".join(res2["lines"]) or str(res2["status"] or "timeout")
                    return False, f"part {idx}/{len(parts)} failed: {err_info}"
                if idx < len(parts):
                    time.sleep(0.3)
            add_history("sms_out", number, text)
            return True, f"sent ({len(parts)} part{'s' if len(parts) > 1 else ''})"

    def get_modem_status_cached(self, max_age=12.0):
        if not self.modem_online:
            if self.pcm_resetting:
                return "-", "正在刷新语音通道（约 35 秒自动恢复）"
            return "-", "SIM7600 离线 (请检查USB线/供电)"
        now_st = time.monotonic()
        if self.call_state == "idle" and (self._status_ts == 0.0 or (now_st - self._status_ts) >= max_age):
            csq_lines = "\n".join(self.send_at("AT+CSQ")["lines"])
            cops_lines = "\n".join(self.send_at("AT+COPS?")["lines"])
            csq_m = re.search(r"\+CSQ:\s*(\d+)", csq_lines)
            csq_str = csq_lines or self._last_csq
            if csq_m:
                v = int(csq_m.group(1))
                dbm = -113 + 2 * v if v < 32 else None
                csq_str = f"{v}/31 ({dbm} dBm)" if dbm is not None else csq_lines
            cops_m = re.search(r'"([^"]+)"', cops_lines)
            op_str = cops_m.group(1) if cops_m else (cops_lines or self._last_op or "未知")
            self._last_csq = csq_str
            self._last_op = op_str
            self._status_ts = now_st
        return self._last_csq, self._last_op

    def _read_loop(self):
        while True:
            fd = self.fd
            if fd is None:
                if self._suppress_reconnect:
                    time.sleep(0.5)
                    continue
                time.sleep(2.0)
                if not self._suppress_reconnect and self._try_connect():
                    time.sleep(1.5)
                    threading.Thread(target=self.init_modem, daemon=True).start()
                continue
            try:
                r, _, _ = select.select([fd], [], [], 0.5)
                if not r:
                    continue
                chunk = os.read(fd, 4096)
                if not chunk:
                    self._mark_disconnected("EOF on AT port")
                    continue
                self.buf += chunk
                if b"> " in self.buf:
                    woke_prompt = False
                    with self._waiters_lock:
                        for item in self.waiters:
                            ev, res, wp = item[0], item[1], item[2]
                            if wp and not res["prompt"]:
                                res["prompt"] = True
                                ev.set()
                                woke_prompt = True
                    if woke_prompt:
                        self.buf = self.buf.replace(b"> ", b"", 1)
                while b"\n" in self.buf:
                    line_b, self.buf = self.buf.split(b"\n", 1)
                    line = line_b.decode("utf-8", errors="replace").strip()
                    if line:
                        self._handle_line(line)
            except OSError as e:
                self._mark_disconnected(f"read error: {e}")
            except Exception as e:
                print("Serial read error:", e, flush=True)
                time.sleep(1)

    def _handle_line(self, line):
        is_std_final = (
            line in ("OK", "ERROR", "NO DIALTONE")
            or line.startswith("+CME ERROR:")
            or line.startswith("+CMS ERROR:")
        )
        is_call_final = line in _CALL_RESULT_CODES

        with self._waiters_lock:
            head = self.waiters[0] if self.waiters else None

        if head is not None:
            ev, res = head[0], head[1]
            cmd_upper = head[3] if len(head) > 3 else ""
            if is_std_final:
                res["status"] = line
                ev.set()
                return
            if is_call_final and cmd_upper.startswith(("ATA", "ATD")):
                res["status"] = line
                ev.set()
            elif not line.startswith(("RING", "+CLIP:", "+CMTI:", "NO CARRIER", "BUSY", "NO ANSWER", "VOICE CALL:", "MISSED_CALL:")):
                res["lines"].append(line)

        if line == "RING":
            if self.call_state == "idle":
                with self._ring_lock:
                    if self.call_state == "idle":
                        self.call_state = "ringing"
                        self.call_direction = "in"
                        self.call_answered = False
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
            self.call_answered = True
            if not self.call_start_ts:
                self.call_start_ts = time.time()
            gen = self._call_gen
            print("VOICE CALL: BEGIN -> enabling CPCMREG=1", flush=True)
            threading.Thread(target=self.enable_pcm_reliable, args=("BEGIN", 0.15, False, gen), daemon=True).start()
        elif line in ("NO CARRIER", "BUSY", "NO ANSWER") or line.startswith("VOICE CALL: END") or line.startswith("MISSED_CALL:"):
            self._handle_call_end()

    def _toggle_pcm_port_dtr(self):
        # Opening and closing /dev/ttyUSB4 toggles USB DTR via the option driver,
        # which lets SIM7600 cleanly release a wedged PCM DSP session before CPCMREG=0.
        try:
            pfd = open_serial_raw(self.pcm_port)
            time.sleep(0.1)
            try:
                termios.tcflush(pfd, termios.TCIOFLUSH)
            except Exception:
                pass
            os.close(pfd)
        except Exception as e:
            print(f"PCM port DTR toggle err: {e}", flush=True)

    def enable_pcm_reliable(self, source="BEGIN", delay=0.15, force_recycle=False, call_gen=None):
        if delay > 0:
            time.sleep(delay)
        if self.call_state != "active" or (call_gen is not None and call_gen != self._call_gen):
            return False
        if force_recycle:
            acquired = self._pcm_enable_lock.acquire(timeout=5.0)
        else:
            acquired = self._pcm_enable_lock.acquire(blocking=False)
        if not acquired:
            print(f"CPCMREG on {source} skipped (PCM enable already in progress)", flush=True)
            return False
        try:
            if self.call_state != "active" or (call_gen is not None and call_gen != self._call_gen):
                return False
            if not force_recycle and self.pcm_ready.is_set():
                return True
            self.pcm_session_dirty = True
            if not force_recycle:
                t0 = time.monotonic()
                res = self.send_at("AT+CPCMREG=1", timeout=4.5)
                dt = time.monotonic() - t0
                print(f"CPCMREG on {source} ({dt:.2f}s): {res}", flush=True)
                if self.call_state != "active" or (call_gen is not None and call_gen != self._call_gen):
                    return False
                if res.get("status") == "OK":
                    self.pcm_ready.set()
                    return True
                print(
                    f"CPCMREG on {source} failed ({dt:.2f}s), toggling {self.pcm_port} + retrying CPCMREG=1...",
                    flush=True,
                )
            else:
                print(f"CPCMREG on {source} stall watchdog, toggling {self.pcm_port} + recycling CPCMREG=0 -> 1...", flush=True)
            self._toggle_pcm_port_dtr()
            if self.call_state != "active" or (call_gen is not None and call_gen != self._call_gen):
                return False
            if force_recycle:
                t_r0 = time.monotonic()
                r0 = self.send_at("AT+CPCMREG=0", timeout=4.0)
                print(f"CPCMREG=0 recycle ({source}, {time.monotonic() - t_r0:.2f}s): {r0}", flush=True)
                time.sleep(0.25)
                if self.call_state != "active" or (call_gen is not None and call_gen != self._call_gen):
                    return False
            t1 = time.monotonic()
            res2 = self.send_at("AT+CPCMREG=1", timeout=4.5)
            dt2 = time.monotonic() - t1
            print(f"CPCMREG=1 retry ({source}, {dt2:.2f}s): {res2}", flush=True)
            if self.call_state == "active" and (call_gen is None or call_gen == self._call_gen) and res2.get("status") == "OK":
                self.pcm_ready.set()
                return True
            return False
        finally:
            self._pcm_enable_lock.release()

    def enqueue_dtmf(self, digit):
        """Queue an out-of-band VoLTE DTMF digit (0-9, *, #, A-D) to be sent in order via AT+VTS without blocking PCM audio."""
        s = str(digit or "").strip().upper()
        if not s:
            return False
        d = s[0]
        if d not in _VALID_DTMF_CHARS or self.call_state != "active" or not self.modem_online:
            return False
        try:
            self._dtmf_queue.put_nowait((self._call_gen, d))
        except queue.Full:
            return False
        with self._dtmf_lock:
            if not self._dtmf_worker_running:
                self._dtmf_worker_running = True
                threading.Thread(target=self._drain_dtmf_queue, daemon=True).start()
        return True

    def _drain_dtmf_queue(self):
        while True:
            try:
                gen, d = self._dtmf_queue.get_nowait()
            except queue.Empty:
                with self._dtmf_lock:
                    if self._dtmf_queue.empty():
                        self._dtmf_worker_running = False
                        return
                continue
            if self.call_state == "active" and gen == self._call_gen and self.modem_online:
                res = self.send_at(f"AT+VTS={d}", timeout=2.0)
                if res.get("status") != "OK" and self.call_state == "active" and gen == self._call_gen:
                    res = self.send_at(f'AT+VTS="{d}"', timeout=2.0)
                print(f"DTMF AT+VTS={d}: {res.get('status')}", flush=True)
                time.sleep(0.08)

    def schedule_post_call_pcm_reset(self):
        """Background cold-refresh of SIM7600 via GPIO6 after an active USB-PCM call finishes (works around LE20B01 ALSA PCM leak)."""
        if not self.pcm_session_dirty:
            return False
        cfg = load_lark_config()
        if not cfg.get("post_call_pcm_reset", True):
            return False
        pwr_pin = _get_gpio_pin(cfg, "hat_pwrkey_gpio", 6)
        if pwr_pin < 0 or not os.path.exists("/usr/bin/pinctrl"):
            return False
        if not self._pcm_reset_lock.acquire(blocking=False):
            return False
        try:
            time.sleep(1.0)
            if self.call_state != "idle" or not self.pcm_session_dirty:
                return False
            self.pcm_session_dirty = False
            self.pcm_resetting = True
            print("Post-call PCM refresh: cold-cycling SIM7600 via GPIO6 so next call has clean 8kHz audio...", flush=True)
            ok = self._power_cycle_hat_gpio(pwr_pin)
            if not ok:
                self.pcm_resetting = False
            return ok
        finally:
            self._pcm_reset_lock.release()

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
        state = {"trunk": trunk, "configured": False, "registered": False, "available": False, "rtt_ms": None, "status": "unconfigured"}
        try:
            ep_out = subprocess.check_output(
                ["asterisk", "-rx", f"pjsip show endpoint {trunk}"],
                text=True, stderr=subprocess.STDOUT, timeout=2.5,
            )
            if "Unable to find object" in ep_out or not ep_out.strip():
                return state
            state["configured"] = True
            contact_avail = False
            for line in ep_out.splitlines():
                if "Contact:" in line and "Avail" in line and "Unavail" not in line:
                    contact_avail = True
                    m_rtt = re.search(r"Avail\s+(\d+(?:\.\d+)?)", line)
                    if m_rtt:
                        state["rtt_ms"] = round(float(m_rtt.group(1)), 1)
                    break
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

    def _get_ring_channels(self, include_bridge=False):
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
                    or "@callback-vps" in ch
                    or "@callback-both" in ch
                )
                if include_bridge and not is_target:
                    is_target = (
                        "@sim7600-in" in ch
                        or "@from-sip" in ch
                        or "@from-vps" in ch
                        or ch.startswith("AudioSocket/")
                    )
                if is_target:
                    chans.append(ch)
                    if ("PJSIP/1001" in ch or f"PJSIP/{trunk}" in ch) and len(fields) > 4 and fields[4] in ("Ringing", "Up"):
                        is_ringing_or_up = True
        except Exception:
            pass
        return chans, is_ringing_or_up

    def _hangup_ring_channels(self, chans=None, include_bridge=False):
        if chans is None:
            chans, _ = self._get_ring_channels(include_bridge=include_bridge)
        for ch in chans:
            try:
                subprocess.run(["asterisk", "-rx", f"channel request hangup {ch}"], timeout=2, check=False)
            except Exception:
                pass
        deadline = time.time() + 0.6
        while time.time() < deadline:
            rem, _ = self._get_ring_channels(include_bridge=include_bridge)
            if not rem:
                break
            time.sleep(0.1)

    def hangup_active_call(self):
        self.send_at("AT+CHUP")
        chans, _ = self._get_ring_channels(include_bridge=True)
        if chans:
            self._hangup_ring_channels(chans, include_bridge=True)
        if self.call_state != "idle":
            self._handle_call_end()

    def _originate_ring(self, loc="", context="ring-1001"):
        cid = re.sub(r"[^+0-9*#]", "", self.caller_num or "")
        ext = cid if cid else "s"
        loc_compact = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff_-]", "", (loc or "").replace(" ", ""))
        cname = f"{cid}-{loc_compact}" if (cid and loc_compact) else (cid or "Unknown")
        cname = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff+*#_-]", "", cname) or "Unknown"
        subprocess.run(["asterisk", "-rx", f"dialplan set global CALLER_NAME {cname}"], timeout=2, check=False)
        _run_asterisk_async(["asterisk", "-rx", f"channel originate Local/{ext}@{context} extension answer_sim@sim7600-in"])

    def originate_callback(self, number):
        if self.pcm_resetting:
            return False, "SIM7600 正在重置语音通道（约需 20~30 秒），请稍候再拨", ""
        if not self.modem_online:
            return False, "SIM7600 当前离线，无法发起呼叫（请检查 USB 线或供电）", ""
        if self.call_state != "idle":
            return False, "当前正在通话或振铃中，请先挂断", ""
        num = re.sub(r"[^*#0-9+]", "", str(number or ""))
        if not num or len(num) > 32:
            return False, "号码为空或格式无效", ""
        active_chans, _ = self._get_ring_channels(include_bridge=True)
        if active_chans:
            return False, "已有正在振铃的回拨请求，请先接听或挂断", ""
        mode = get_sip_mode()
        if mode == "vps":
            vps_st = self._get_vps_trunk_state()
            if not vps_st["available"]:
                return False, "VPS 中继当前离线，无法通过 VPS 发起回拨（可先切回 local 模式）", ""
            _run_asterisk_async(["asterisk", "-rx", f"channel originate Local/{num}@callback-vps extension {num}@from-sip"])
            return True, "", "VPS PushKit（iOS 原生来电）"
        if mode == "both":
            vps_st = self._get_vps_trunk_state()
            local_st = self._get_sip_contact_state()
            if vps_st["available"] and local_st["available"]:
                _run_asterisk_async(["asterisk", "-rx", f"channel originate Local/{num}@callback-both extension {num}@from-sip"])
                return True, "", "本地 Linphone + VPS PushKit"
            if vps_st["available"]:
                _run_asterisk_async(["asterisk", "-rx", f"channel originate Local/{num}@callback-vps extension {num}@from-sip"])
                return True, "", "VPS PushKit"
        _run_asterisk_async(["asterisk", "-rx", f"channel originate PJSIP/1001 extension {num}@from-sip"])
        return True, "", "Linphone"

    def _ring_vps_loop(self, cached_loc="", mode="vps"):
        originated_once = False
        while self.call_state == "ringing":
            chans, _ = self._get_ring_channels()
            if chans:
                # Do NOT prematurely interrupt PushKit wakeup / CallKit ringing window
                time.sleep(1.0)
                continue
            vps_st = self._get_vps_trunk_state()
            local_avail = bool(self._get_sip_contact_state().get("available")) if mode == "both" else False
            if vps_st["available"] or local_avail:
                if originated_once:
                    for _ in range(6):
                        if self.call_state != "ringing":
                            return
                        time.sleep(0.5)
                if self.call_state != "ringing":
                    return
                originated_once = True
                if mode == "both":
                    if vps_st["available"] and local_avail:
                        context = "ring-both"
                    elif vps_st["available"]:
                        context = "ring-vps"
                    else:
                        context = "ring-1001"
                else:
                    context = "ring-vps"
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

            interval = safe_ring_retry_sec(load_lark_config().get("ring_retry_sec", 1))
            time.sleep(interval)

    def _abort_ring_as_blocked(self, num, reason, loc=None):
        with self._ring_lock:
            if self.call_state != "ringing":
                return False
            self.call_state = "idle"
            self.call_direction = ""
            self.call_answered = False
            self.caller_num = ""
            self.call_start_ts = 0.0
        self.send_at("AT+CHUP")
        add_history("call_blocked", num, f"已拦截: {reason}")
        threading.Thread(
            target=tg_send,
            args=(f"🛡️ 已拦截骚扰来电：{format_num_with_loc(num, loc=loc)}\n原因：{reason}", False),
            daemon=True,
        ).start()
        return True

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
        blocked, reason = check_spam_block(caller_num, allow_online=False)
        if blocked:
            self._abort_ring_as_blocked(num, reason)
            return

        loc_holder = [lookup_phone_location(num, cache_only=True)]
        spam_holder = [(False, "")]
        cfg = load_lark_config()
        need_online_spam = bool(cfg.get("spam_block_enabled", True) and cfg.get("spam_online_check", True) and caller_num)
        raw_n, digits_n = _norm_num(caller_num)
        if need_online_spam:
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
            self._abort_ring_as_blocked(num, reason, loc=loc_holder[0])
            return

        loc = loc_holder[0]
        sip_mode = get_sip_mode(cfg)
        if sip_mode == "vps":
            vps_st = self._get_vps_trunk_state()
            threading.Thread(target=self._ring_vps_loop, args=(loc, "vps"), daemon=True).start()
            if vps_st["available"]:
                hint = "已通过 VPS 中继推送振铃（若使用 Linphone 锁屏离线，打开 App 后约 4 秒内自动重响；Groundwire PushKit 可直接锁屏接听）。"
            else:
                hint = "⚠️ VPS 中继当前离线，无法触发推送，请检查 VPS 隧道或发送 /sipmode local 切回本地 Linphone。"
        elif sip_mode == "both":
            vps_st = self._get_vps_trunk_state()
            sip_st = self._get_sip_contact_state()
            if vps_st["available"]:
                threading.Thread(target=self._ring_vps_loop, args=(loc, "both"), daemon=True).start()
                if sip_st["available"]:
                    hint = "已同时触发 VPS 中继与本地 Linphone 振铃，请接听。"
                else:
                    hint = "已通过 VPS 中继呼叫手机分机（本地 1001 未注册；若手机端使用 Linphone 休眠，打开 App 后约 4 秒内自动重响）。"
            else:
                threading.Thread(target=self._ring_retry_loop, args=(loc,), daemon=True).start()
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
            if prev == "idle":
                return
            num = self.caller_num or "未知号码"
            was_dir = self.call_direction
            was_answered = self.call_answered
            start_ts = self.call_start_ts
            self.call_state = "idle"
            self.call_direction = ""
            self.call_answered = False
            self.caller_num = ""
            self.call_start_ts = 0.0
        self.pcm_stop_event.set()
        if prev == "ringing" or (prev == "active" and was_dir == "in" and not was_answered):
            add_history("call_missed", num, "未接来电")
            threading.Thread(target=tg_send, args=(f"📵 未接来电：{format_num_with_loc(num)}",), daemon=True).start()
            threading.Thread(target=self._hangup_ring_channels, daemon=True).start()
        elif prev == "active":
            if was_dir == "out" and not was_answered:
                add_history("call_done", num, "呼出未接通", duration=0)
                threading.Thread(target=tg_send, args=(f"📞 呼出未接通：{format_num_with_loc(num)}",), daemon=True).start()
            else:
                dur = max(0, int(time.time() - start_ts)) if start_ts else 0
                label = "呼出结束" if was_dir == "out" else "通话结束"
                add_history("call_done", num, label, duration=dur)
                threading.Thread(target=tg_send, args=(f"📞 {label}：{format_num_with_loc(num)}（时长 {dur} 秒）",), daemon=True).start()

    def _claim_sms_index(self, idx):
        with self._sms_reading_lock:
            if idx in self._sms_reading_indices:
                return False
            self._sms_reading_indices.add(idx)
            return True

    def _release_sms_index(self, idx):
        with self._sms_reading_lock:
            self._sms_reading_indices.discard(idx)

    def read_and_forward_sms(self, idx):
        time.sleep(0.2)
        if not self._claim_sms_index(idx):
            return
        try:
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
        finally:
            self._release_sms_index(idx)

    def flush_stored_sms(self):
        time.sleep(1.5)
        res = self.send_at("AT+CMGL=4", timeout=5.0)
        claimed = []
        i = 0
        lines = res["lines"]
        try:
            while i < len(lines):
                m = re.match(r'\+CMGL:\s*(\d+),', lines[i])
                if m and i + 1 < len(lines):
                    idx = int(m.group(1))
                    pdu = lines[i + 1]
                    i += 2
                    if not self._claim_sms_index(idx):
                        continue
                    claimed.append(idx)
                    try:
                        sender, ts, text, udh = decode_pdu(pdu)
                        self._emit_sms(sender, ts, text, udh)
                    except Exception as e:
                        print("PDU err:", e, flush=True)
                else:
                    i += 1
            for idx in claimed:
                self.send_at(f"AT+CMGD={idx}")
        finally:
            for idx in claimed:
                self._release_sms_index(idx)

    def _emit_sms(self, sender, ts, text, udh):
        if udh:
            ref, total, seq = udh
            key = (sender, ref, total)
            full_text = None
            need_timer = False
            with self._sms_parts_lock:
                if key not in self.sms_parts:
                    need_timer = True
                self.sms_parts.setdefault(key, {})[seq] = text
                if len(self.sms_parts[key]) >= total:
                    full_text = "".join(self.sms_parts[key].get(k, "") for k in range(1, total + 1))
                    del self.sms_parts[key]
                    need_timer = False
            if full_text is not None:
                add_history("sms_in", sender, full_text)
                tg_send(f"📩 短信 {format_num_with_loc(sender)}\n{full_text}\n{ts}\n\n回复：/sms {sender} 内容")
            elif need_timer:
                def flush_partial(k=key, s=sender, t=ts):
                    part_text = None
                    with self._sms_parts_lock:
                        if k in self.sms_parts:
                            part_text = "".join(self.sms_parts[k].get(x, "") for x in sorted(self.sms_parts[k]))
                            del self.sms_parts[k]
                    if part_text is not None:
                        add_history("sms_in", s, part_text)
                        tg_send(f"📩 短信 {format_num_with_loc(s)}\n{part_text}\n{t}\n\n回复：/sms {s} 内容")
                t_flush = threading.Timer(6.0, flush_partial)
                t_flush.daemon = True
                t_flush.start()
        else:
            add_history("sms_in", sender, text)
            tg_send(f"📩 短信 {format_num_with_loc(sender)}\n{text}\n{ts}\n\n回复：/sms {sender} 内容")
