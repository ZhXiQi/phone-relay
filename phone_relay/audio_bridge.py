import math
import os
import re
import select
import socket
import struct
import termios
import threading
import time

from .config import DIAL_TARGET_FILE, get_runtime_settings
from .modem import ModemController, open_serial_raw

_VALID_DIAL_RE = re.compile(r"^[+*#0-9]{1,32}$")

# Precomputed 20ms (160 samples @ 8kHz, 16-bit LE) AudioSocket frames:
# 450 Hz * 160 / 8000 = 9.0 exact sine cycles -> zero phase clicks across frame boundaries.
_AUDIOSOCKET_RINGBACK_PKT = struct.pack("!BH", 0x10, 320) + struct.pack(
    "<160h", *(int(2800 * math.sin(2.0 * math.pi * 450.0 * i / 8000.0)) for i in range(160))
)
_AUDIOSOCKET_SILENCE_PKT = struct.pack("!BH", 0x10, 320) + (b"\x00" * 320)


def _pcm_peak(buf):
    """Return max absolute 16-bit signed LE sample amplitude in a PCM byte buffer."""
    usable = len(buf) & ~1
    if usable <= 0:
        return 0
    mv = memoryview(buf[:usable]).cast("h")
    lo = min(mv)
    hi = max(mv)
    return max(-lo, hi)


def _send_all_nb(sock, data, timeout=0.08):
    view = memoryview(data)
    sent = 0
    deadline = time.monotonic() + timeout
    while sent < len(data):
        try:
            n = sock.send(view[sent:])
            if n <= 0:
                return False
            sent += n
        except BlockingIOError:
            rem = deadline - time.monotonic()
            if rem <= 0:
                return False
            _, w, _ = select.select([], [sock], [], min(0.02, rem))
            if not w:
                continue
        except OSError:
            return False
    return True


def _write_pcm_aligned(write_fn, uplink_buf, pcm_tx_rem, need):
    """Write clock-locked PCM bytes while preserving remainder alignment on BlockingIOError/partial writes."""
    if pcm_tx_rem:
        try:
            n_w = write_fn(bytes(pcm_tx_rem))
        except BlockingIOError:
            return 0
        if n_w > 0:
            del pcm_tx_rem[:n_w]
        return n_w

    if len(uplink_buf) >= need:
        out_chunk = bytes(uplink_buf[:need])
        del uplink_buf[:need]
    elif uplink_buf:
        out_chunk = bytes(uplink_buf) + (b"\x00" * (need - len(uplink_buf)))
        uplink_buf.clear()
    else:
        out_chunk = b"\x00" * need

    try:
        n_w = write_fn(out_chunk)
    except BlockingIOError:
        return 0
    if 0 < n_w < len(out_chunk):
        pcm_tx_rem.extend(out_chunk[n_w:])
    return n_w


def _consume_dial_target(path=None):
    if path is None:
        path = DIAL_TARGET_FILE
    target = ""
    try:
        with open(path, "r", encoding="utf-8") as f:
            target = f.read().strip()
    except Exception:
        return ""
    try:
        os.unlink(path)
    except Exception:
        pass
    if not _VALID_DIAL_RE.fullmatch(target):
        if target:
            print(f"Rejected invalid dial target: {target!r}", flush=True)
        return ""
    return target


def audiosocket_bridge(conn, modem: ModemController):
    pcm_fd = None
    rx_bytes = 0
    tx_bytes = 0
    rx_peak = 0
    tx_peak = 0
    rx_nonzero = 0
    tx_nonzero = 0
    first_nz_rx_logged = False
    first_nz_tx_logged = False
    tx_zero_streak = 0
    tx_max_zero_frames = 0
    tx_max_read_gap_ms = 0
    rx_max_gap_ms = 0
    bridge_start_ts = 0.0
    last_pcm_read_ts = 0.0
    last_rx_frame_ts = 0.0
    started_call = False
    try:
        conn.settimeout(5.0)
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
        if not (uuid_hex.endswith("0001") or uuid_hex.endswith("0002")):
            return

        if not modem._bridge_lock.acquire(timeout=5.0):
            print("AudioSocket bridge busy (previous call still cleaning up)", flush=True)
            return
        try:
            is_outbound = False
            if uuid_hex.endswith("0001"):
                if modem.call_state != "ringing":
                    print(f"AudioSocket 0001 ignored: modem call_state is {modem.call_state!r}", flush=True)
                    return
                modem._call_gen += 1
                call_gen = modem._call_gen
                modem.pcm_ready.clear()
                modem.pcm_stop_event.clear()
                modem.call_direction = "in"
                modem.call_answered = False
                modem.call_state = "active"
                ata_res = modem.send_at("ATA")
                print("ATA:", ata_res, flush=True)
                if ata_res.get("status") != "OK":
                    if modem.call_state == "active":
                        modem._handle_call_end()
                    return
                modem.call_answered = True
                if not modem.call_start_ts:
                    modem.call_start_ts = time.time()
                started_call = True

                # Let VOICE CALL: BEGIN enable CPCMREG=1 asynchronously without blocking AudioSocket;
                # fallback once after 1.5s only if modem did not emit VOICE CALL: BEGIN.
                def _ata_pcm_fallback(gen=call_gen):
                    time.sleep(1.5)
                    if modem.call_state == "active" and modem._call_gen == gen and not modem.pcm_ready.is_set():
                        modem.enable_pcm_reliable("ATA-fallback", delay=0.0, force_recycle=False, call_gen=gen)

                threading.Thread(target=_ata_pcm_fallback, daemon=True).start()
            elif uuid_hex.endswith("0002"):
                is_outbound = True
                target = _consume_dial_target()
                if not target:
                    return
                if modem.call_state != "idle":
                    print(f"AudioSocket 0002 rejected ({target}): modem busy ({modem.call_state})", flush=True)
                    return
                modem._call_gen += 1
                call_gen = modem._call_gen
                modem.pcm_ready.clear()
                modem.pcm_stop_event.clear()
                modem.caller_num = target
                modem.call_direction = "out"
                modem.call_answered = False
                modem.call_start_ts = 0.0
                modem.call_state = "active"
                atd_res = modem.send_at(f"ATD{target};")
                print("ATD:", atd_res, flush=True)
                if atd_res.get("status") != "OK":
                    with modem._ring_lock:
                        if modem.call_state == "active" and modem._call_gen == call_gen:
                            modem.call_state = "idle"
                            modem.call_direction = ""
                            modem.call_answered = False
                            modem.caller_num = ""
                            modem.call_start_ts = 0.0
                    return
                started_call = True

            conn.setblocking(False)
            pcm_buf = b""
            uplink_buf = bytearray()
            downlink_buf = bytearray()
            pcm_tx_rem = bytearray()
            next_tone_ts = time.monotonic()
            tone_tick = 0
            while not modem.pcm_stop_event.is_set():
                if pcm_fd is None and modem.pcm_ready.is_set():
                    try:
                        pcm_fd = open_serial_raw(modem.pcm_port)
                        uplink_buf.clear()
                        downlink_buf.clear()
                        pcm_tx_rem.clear()
                        now_open = time.monotonic()
                        if bridge_start_ts <= 0.0:
                            bridge_start_ts = now_open
                        last_pcm_read_ts = now_open
                        last_rx_frame_ts = now_open
                        print("AudioSocket opened PCM_PORT after CPCMREG=1 OK", flush=True)
                    except OSError as e:
                        print(f"AudioSocket open {modem.pcm_port} failed: {e}", flush=True)
                        modem.pcm_ready.clear()
                        time.sleep(0.2)

                if pcm_fd is None:
                    now = time.monotonic()
                    if now >= next_tone_ts:
                        pkt = (
                            _AUDIOSOCKET_RINGBACK_PKT
                            if (is_outbound and (tone_tick % 250) < 50)
                            else _AUDIOSOCKET_SILENCE_PKT
                        )
                        if not _send_all_nb(conn, pkt, timeout=0.05):
                            break
                        tone_tick += 1
                        next_tone_ts += 0.02
                        if now - next_tone_ts > 0.2:
                            next_tone_ts = now + 0.02

                watch_fds = [conn, pcm_fd] if pcm_fd is not None else [conn]
                sel_timeout = 0.02 if pcm_fd is None else 0.1
                rlist, _, _ = select.select(watch_fds, [], [], sel_timeout)
                if conn in rlist:
                    try:
                        data = conn.recv(4096)
                    except BlockingIOError:
                        data = b""
                    if not data:
                        break
                    pcm_buf += data
                    hangup_rx = False
                    while len(pcm_buf) >= 3:
                        t, l = struct.unpack("!BH", pcm_buf[:3])
                        if len(pcm_buf) < 3 + l:
                            break
                        frame = pcm_buf[3:3 + l]
                        pcm_buf = pcm_buf[3 + l:]
                        if t == 0x00:
                            hangup_rx = True
                            break
                        elif t == 0x03 and frame:
                            dtmf_ch = frame[:1].decode("ascii", errors="ignore")
                            modem.enqueue_dtmf(dtmf_ch)
                        elif t == 0x10 and frame:
                            now_rx = time.monotonic()
                            if pcm_fd is not None and last_rx_frame_ts > 0.0:
                                gap_rx = now_rx - last_rx_frame_ts
                                gap_rx_ms = int(gap_rx * 1000)
                                if gap_rx_ms > rx_max_gap_ms:
                                    rx_max_gap_ms = gap_rx_ms
                                if gap_rx >= 0.25:
                                    print(
                                        f"AudioSocket rx gap from Asterisk: {gap_rx:.2f}s @ t+{now_rx - bridge_start_ts:.1f}s",
                                        flush=True,
                                    )
                            last_rx_frame_ts = now_rx
                            pk = _pcm_peak(frame)
                            if pk > rx_peak:
                                rx_peak = pk
                            if pk > 0:
                                rx_nonzero += 1
                                if not first_nz_rx_logged:
                                    first_nz_rx_logged = True
                                    print(f"AudioSocket first non-zero rx pcm: peak={pk}", flush=True)
                            if pcm_fd is not None:
                                uplink_buf.extend(frame)
                                # Cap uplink buffer at 640 bytes (40ms) to keep latency low
                                if len(uplink_buf) > 640:
                                    del uplink_buf[:-640]
                    if hangup_rx:
                        break
                if pcm_fd is not None and pcm_fd in rlist:
                    try:
                        audio = os.read(pcm_fd, 640)
                    except BlockingIOError:
                        audio = b""
                    except OSError:
                        break
                    if audio:
                        now_tx = time.monotonic()
                        if last_pcm_read_ts > 0.0:
                            gap_tx = now_tx - last_pcm_read_ts
                            gap_tx_ms = int(gap_tx * 1000)
                            if gap_tx_ms > tx_max_read_gap_ms:
                                tx_max_read_gap_ms = gap_tx_ms
                            if gap_tx >= 0.15:
                                print(
                                    f"AudioSocket USB PCM read stall: {gap_tx:.2f}s @ t+{now_tx - bridge_start_ts:.1f}s",
                                    flush=True,
                                )
                        last_pcm_read_ts = now_tx
                        if tx_bytes == 0:
                            print("AudioSocket first tx pcm:", len(audio), flush=True)
                        tx_bytes += len(audio)
                        pk = _pcm_peak(audio)
                        if pk > tx_peak:
                            tx_peak = pk
                        if pk > 0:
                            tx_nonzero += 1
                            if not first_nz_tx_logged:
                                first_nz_tx_logged = True
                                print(f"AudioSocket first non-zero tx pcm: peak={pk}", flush=True)
                        # Send strict 320-byte (20ms) slin16 frames to Asterisk AudioSocket
                        downlink_buf.extend(audio)
                        send_ok = True
                        while len(downlink_buf) >= 320:
                            chunk320 = bytes(downlink_buf[:320])
                            del downlink_buf[:320]
                            fpk = _pcm_peak(chunk320)
                            if fpk == 0:
                                tx_zero_streak += 1
                                if tx_zero_streak > tx_max_zero_frames:
                                    tx_max_zero_frames = tx_zero_streak
                            else:
                                if tx_zero_streak >= 25:
                                    print(
                                        f"AudioSocket SIM7600 tx silence gap: {tx_zero_streak * 0.02:.2f}s "
                                        f"@ t+{now_tx - bridge_start_ts:.1f}s",
                                        flush=True,
                                    )
                                tx_zero_streak = 0
                            if not _send_all_nb(conn, struct.pack("!BH", 0x10, 320) + chunk320, timeout=0.08):
                                send_ok = False
                                break
                        if not send_ok:
                            break
                        # Clock-lock uplink writes 1:1 to SIM7600's actual PCM read rate
                        # while preserving 16-bit sample alignment across partial writes / EAGAIN.
                        try:
                            n_w = _write_pcm_aligned(
                                lambda b: os.write(pcm_fd, b),
                                uplink_buf,
                                pcm_tx_rem,
                                len(audio),
                            )
                            if rx_bytes == 0 and n_w > 0:
                                print("AudioSocket first rx frame:", n_w, flush=True)
                            rx_bytes += n_w
                        except OSError:
                            break
        finally:
            if started_call:
                print(
                    f"AudioSocket bridge closed: rx_bytes={rx_bytes}, tx_bytes={tx_bytes}, "
                    f"rx_peak={rx_peak}, tx_peak={tx_peak}, rx_nz={rx_nonzero}, tx_nz={tx_nonzero}, "
                    f"tx_max_gap_ms={tx_max_read_gap_ms}, rx_max_gap_ms={rx_max_gap_ms}, "
                    f"tx_max_zero_ms={tx_max_zero_frames * 20}",
                    flush=True,
                )
                modem._call_gen += 1
                modem.pcm_ready.clear()
                if modem.call_state == "active":
                    modem.send_at("AT+CHUP")
                    modem._handle_call_end()
                time.sleep(0.25)
                print("CPCMREG=0 on close:", modem.send_at("AT+CPCMREG=0", timeout=3.0), flush=True)
            if pcm_fd is not None:
                try:
                    termios.tcflush(pcm_fd, termios.TCIOFLUSH)
                except Exception:
                    pass
                try:
                    os.close(pcm_fd)
                except Exception:
                    pass
                pcm_fd = None
            if started_call and modem.pcm_session_dirty:
                threading.Thread(target=modem.schedule_post_call_pcm_reset, daemon=True).start()
            modem._bridge_lock.release()
    except socket.timeout:
        print("AudioSocket handshake timed out", flush=True)
    except Exception as e:
        print("AudioSocket bridge err:", e, flush=True)
    finally:
        try:
            conn.close()
        except Exception:
            pass


def run_audiosocket_server(modem: ModemController):
    settings = get_runtime_settings()
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((settings["audiosocket_host"], settings["audiosocket_port"]))
    srv.listen(4)
    while True:
        conn, _ = srv.accept()
        threading.Thread(target=audiosocket_bridge, args=(conn, modem), daemon=True).start()
