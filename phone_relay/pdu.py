import re
import threading

GSM7_BASIC = (
    "@£$¥èéùìòÇ\nØø\rÅåΔ_ΦΓΛΩΠΨΣΘΞ\x1bÆæßÉ !\"#¤%&'()*+,-./0123456789:;<=>?"
    "¡ABCDEFGHIJKLMNOPQRSTUVWXYZÄÖÑÜ§¿abcdefghijklmnopqrstuvwxyzäöñüà"
)

_REF_LOCK = threading.Lock()
_REF_COUNTER = 0


def _next_concat_ref():
    global _REF_COUNTER
    with _REF_LOCK:
        _REF_COUNTER = (_REF_COUNTER + 1) & 0xFF
        return _REF_COUNTER


def decode_semi_octets(hex_str):
    out = []
    for i in range(0, len(hex_str), 2):
        pair = hex_str[i:i + 2]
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
        out.append(digits[i + 1] + digits[i])
    return "".join(out)


def decode_gsm7(data_bytes, num_septets, skip_bits=0):
    chars = []
    ext = False
    ext_map = {
        0x0A: "\f", 0x14: "^", 0x28: "{", 0x29: "}", 0x2F: "\\",
        0x3C: "[", 0x3D: "~", 0x3E: "]", 0x40: "|", 0x65: "€",
    }
    total_bits = len(data_bytes) * 8
    pos = skip_bits
    septets_read = 0
    while septets_read < num_septets and pos + 7 <= total_bits:
        val = 0
        for b in range(7):
            byte_i = (pos + b) // 8
            bit_i = (pos + b) % 8
            if data_bytes[byte_i] & (1 << bit_i):
                val |= (1 << b)
        pos += 7
        septets_read += 1
        if ext:
            chars.append(ext_map.get(val, " "))
            ext = False
        elif val == 0x1B:
            ext = True
        else:
            chars.append(GSM7_BASIC[val] if val < len(GSM7_BASIC) else " ")
    return "".join(chars)


def _extract_dcs_coding(dcs):
    """Map 3GPP TS 23.038 SMS Data Coding Scheme byte to alphabet: 0=GSM-7, 1=8-bit, 2=UCS-2."""
    top2 = dcs & 0xC0
    if top2 in (0x00, 0x40):
        alpha = (dcs >> 2) & 0x03
        return 0 if alpha == 3 else alpha
    top4 = dcs & 0xF0
    if top4 in (0xC0, 0xD0):
        return 0
    if top4 == 0xE0:
        return 2
    if top4 == 0xF0:
        return 1 if (dcs & 0x04) else 0
    return 1


def decode_pdu(pdu_hex):
    pdu_hex = pdu_hex.strip()
    pos = 0
    smsc_len = int(pdu_hex[pos:pos + 2], 16)
    pos += 2 + smsc_len * 2
    pdu_type = int(pdu_hex[pos:pos + 2], 16)
    pos += 2
    udhi = (pdu_type & 0x40) != 0
    oa_len = int(pdu_hex[pos:pos + 2], 16)
    pos += 2
    oa_type = int(pdu_hex[pos:pos + 2], 16)
    pos += 2
    oa_hex_len = oa_len + (oa_len % 2)
    oa_raw = pdu_hex[pos:pos + oa_hex_len]
    pos += oa_hex_len
    if (oa_type & 0x70) == 0x50:
        sender = decode_gsm7(bytes.fromhex(oa_raw), (oa_len * 4) // 7)
    else:
        sender = decode_semi_octets(oa_raw)
        if (oa_type & 0x70) == 0x10 and not sender.startswith("+"):
            sender = "+" + sender
    pos += 2  # PID
    dcs = int(pdu_hex[pos:pos + 2], 16)
    pos += 2
    scts_raw = pdu_hex[pos:pos + 14]
    pos += 14
    scts = decode_semi_octets(scts_raw)
    ts = f"20{scts[0:2]}-{scts[2:4]}-{scts[4:6]} {scts[6:8]}:{scts[8:10]}:{scts[10:12]}" if len(scts) >= 12 else ""
    udl = int(pdu_hex[pos:pos + 2], 16)
    pos += 2
    coding = _extract_dcs_coding(dcs)
    raw_ud = bytes.fromhex(pdu_hex[pos:])
    if coding == 0:
        ud_bytes = raw_ud[: (udl * 7 + 7) // 8]
    else:
        ud_bytes = raw_ud[:udl]
    udh_info = None
    ud_offset = 0
    if udhi and len(ud_bytes) > 0:
        udh_len = ud_bytes[0]
        udh = ud_bytes[1:1 + udh_len]
        ud_offset = min(len(ud_bytes), 1 + udh_len)
        i = 0
        while i + 1 < len(udh):
            iei, ielen = udh[i], udh[i + 1]
            if iei == 0x00 and ielen == 3 and i + 4 < len(udh):
                udh_info = (udh[i + 2], udh[i + 3], udh[i + 4])
            elif iei == 0x08 and ielen == 4 and i + 5 < len(udh):
                udh_info = ((udh[i + 2] << 8) | udh[i + 3], udh[i + 4], udh[i + 5])
            i += 2 + ielen
    if coding == 2:
        text = ud_bytes[ud_offset:].decode("utf-16-be", errors="replace")
    elif coding == 0:
        skip_bits = (ud_offset * 8 + 6) // 7 * 7 if udhi else 0
        septets_in_udh = skip_bits // 7
        text = decode_gsm7(ud_bytes, max(0, udl - septets_in_udh), skip_bits)
    else:
        text = ud_bytes[ud_offset:].decode("latin1", errors="replace")
    return sender, ts, text, udh_info


def _split_utf16_chunks(text, max_bytes):
    """Split text into UTF-16-BE byte chunks without ever breaking a surrogate pair."""
    chunks = []
    cur = bytearray()
    for ch in text:
        enc = ch.encode("utf-16-be")
        if cur and len(cur) + len(enc) > max_bytes:
            chunks.append(bytes(cur))
            cur = bytearray()
        cur.extend(enc)
    if cur or not chunks:
        chunks.append(bytes(cur))
    return chunks


def _parse_dest_number(number):
    num = str(number or "").strip()
    if num.startswith("+"):
        toa = "91"
        digits = re.sub(r"\D", "", num[1:])
    else:
        toa = "81"
        digits = re.sub(r"\D", "", num)
    if not digits or len(digits) > 20:
        raise ValueError("无效的收件人号码")
    return toa, f"{len(digits):02X}", encode_semi_octets(digits)


def encode_pdu_parts(number, text, ref=None):
    """Encode SMS into one or more UCS-2 PDUs (with 8-bit UDH concatenation for long SMS)."""
    toa, da_len, da_enc = _parse_dest_number(number)

    full_ud = str(text or "").encode("utf-16-be")
    if len(full_ud) <= 140:
        udl = f"{len(full_ud):02X}"
        pdu = f"001100{da_len}{toa}{da_enc}0008AA{udl}{full_ud.hex().upper()}"
        return [((len(pdu) // 2) - 1, pdu)]

    # Multi-part concatenated SMS: 6-byte UDH (05 00 03 ref total seq) leaves 134 bytes (67 code units) per segment.
    segments = _split_utf16_chunks(str(text or ""), 134)
    if len(segments) > 255:
        segments = segments[:255]
    ref_num = _next_concat_ref() if ref is None else (int(ref) & 0xFF)
    total = len(segments)
    out = []
    for seq, seg in enumerate(segments, start=1):
        udh = bytes([0x05, 0x00, 0x03, ref_num, total, seq])
        ud = udh + seg
        udl = f"{len(ud):02X}"
        # 0x51 = SMS-SUBMIT (0x01) | VPF relative (0x10) | UDHI (0x40)
        pdu = f"005100{da_len}{toa}{da_enc}0008AA{udl}{ud.hex().upper()}"
        out.append(((len(pdu) // 2) - 1, pdu))
    return out


def encode_pdu(number, text):
    """Backwards-compatible single-part encoder (never splits a UTF-16 surrogate pair)."""
    parts = encode_pdu_parts(number, text)
    if len(parts) == 1:
        return parts[0]
    toa, da_len, da_enc = _parse_dest_number(number)
    first_chunk = _split_utf16_chunks(str(text or ""), 140)[0]
    udl = f"{len(first_chunk):02X}"
    pdu = f"001100{da_len}{toa}{da_enc}0008AA{udl}{first_chunk.hex().upper()}"
    return (len(pdu) // 2) - 1, pdu
