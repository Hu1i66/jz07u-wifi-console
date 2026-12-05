"""SMS-DELIVER and carrier balance decoders from the SP970 console."""
from datetime import datetime, timedelta, timezone

def _address(raw):
    return "".join(f"{value & 15:x}{value >> 4:x}" for value in raw)


_GSM = (
    "@£$¥èéùìòÇ\nØø\rÅåΔ_ΦΓΛΩΠΨΣΘΞ\x1bÆæßÉ"
    " !\"#¤%&'()*+,-./0123456789:;<=>?"
    "¡ABCDEFGHIJKLMNOPQRSTUVWXYZÄÖÑÜ§¿abcdefghijklmnopqrstuvwxyzäöñüà"
)
_GSM_EXT = dict(zip((10, 20, 40, 41, 47, 60, 61, 62, 64, 101), "\f^{}\\[~]|€"))


def _gsm_text(data, start, end):
    bits = int.from_bytes(data, "little")
    characters = iter((bits >> (offset * 7)) & 127 for offset in range(start, end))
    return "".join(_GSM_EXT.get(next(characters, -1), "") if value == 27 else _GSM[value]
                   for value in characters)


def _alphabet(dcs):
    if dcs & 0x80 == 0:
        if dcs & 0x20:  # Compressed payloads are not text we can display.
            return None
        return dcs & 0x0C
    group = dcs & 0xF0
    if group in (0xC0, 0xD0):
        return 0
    if group == 0xE0:
        return 8
    if group == 0xF0:
        return dcs & 4
    return None


def _segment(header):
    offset = 1
    while offset + 2 <= len(header):
        tag, length = header[offset:offset + 2]
        value = header[offset + 2:offset + 2 + length]
        if len(value) != length:
            raise ValueError("invalid SMS user data header")
        if (tag, length) in {(0, 3), (8, 4)}:
            number, count, part = int.from_bytes(value[:-2], "big"), value[-2], value[-1]
            if not 1 <= part <= count:
                raise ValueError("invalid SMS segment")
            return tag, number, count, part
        offset += 2 + length
    return None


def _deliver(pdu):
    offset = pdu[0] + 1
    flags, digits, address_type = pdu[offset:offset + 3]
    if flags & 3:
        return None
    offset += 3
    address_end = offset + (digits + 1) // 2
    address = pdu[offset:address_end]
    if address_type & 0x70 == 0x50:
        # The address length still counts semi-octets, even when packed as GSM septets.
        sender = "".join(char for char in _gsm_text(address, 0, digits * 4 // 7) if char.isprintable()).strip()
    else:
        sender = _address(address)[:digits].translate(str.maketrans("abcde", "*#abc"))
        if sender and address_type & 0x70 == 0x10:
            sender = "+" + sender
    dcs = pdu[address_end + 1]
    stamp = pdu[address_end + 2:address_end + 9]
    year, month, day, hour, minute, second = (int(_address(bytes((value,)))) for value in stamp[:6])
    quarters = int(_address(bytes((stamp[6] & 0xF7,))))
    zone = timezone(timedelta(minutes=quarters * (-15 if stamp[6] & 8 else 15)))
    received_at = datetime(2000 + year, month, day, hour, minute, second, tzinfo=zone)
    length = pdu[address_end + 9]
    data = pdu[address_end + 10:]
    alphabet = _alphabet(dcs)
    header_size = data[0] + 1 if flags & 0x40 else 0
    if alphabet == 8:
        if len(data) < length or header_size > length:
            return None
        text = data[header_size:length].decode("utf-16-be")
    elif alphabet == 0:
        start = (header_size * 8 + 6) // 7
        if len(data) * 8 < length * 7 or start > length:
            return None
        text = _gsm_text(data, start, length)
    else:
        return None
    return {"sender": sender or "未知发送方", "text": text, "received_at": received_at,
            "segment": _segment(data[:header_size]) if header_size else None}


def _incoming(pdu):
    try:
        return _deliver(pdu) if pdu else None
    except (ValueError, IndexError):
        return None


import re
import unicodedata
from decimal import Decimal

BEIJING = timezone(timedelta(hours=8))
MB_PER_GB = 1024
AMOUNT = re.compile(r"[0-9]{1,8}(?:\.[0-9]{1,3})?")
VALUE = r"([0-9]{1,8}(?:\.[0-9]{1,3})?)\s*(GB|MB|G|M)(?![A-Z])"
QUANTITY = r"[0-9]{1,8}(?:\.[0-9]{1,3})?\s*(?:GB|MB|G|M)(?![A-Z])"
GENERAL = r"(?:全国|国内)?(?:通用|通用上网)流量"
TOTAL = r"(?:本月|当月|套餐)(?:内|总|合计)?(?:上网|数据)?流量"
REMAINDER = r"(?:(?:可用)?剩余|结余|还剩|可用)"
QUERY_INTERVAL = timedelta(hours=24)
BYTES_PER_MB = 1024 * 1024
CARRIER_CUTOFF = re.compile(
    r"截[至止]\s*(\d{4})年(\d{1,2})月(\d{1,2})日\s*(\d{1,2})时(\d{1,2})分"
)


def parse_amount(amount, unit):
    if unit not in {"GB", "MB"} or not AMOUNT.fullmatch(amount):
        raise ValueError("请输入非负数，最多保留三位小数。")
    return float(Decimal(amount) * (MB_PER_GB if unit == "GB" else 1))


def carrier_allowance(message):
    """Accept only an explicit current general or total remaining value."""
    message = unicodedata.normalize("NFKC", message).upper()
    for kind, label in (("general", GENERAL), ("total", TOTAL)):
        amounts = set()
        # The Guangxi reminder reports the cap, subtotal and remainder in one sentence.
        usage_summary = (rf"{label}\s*(?:共有|共计|总计|总量(?:为)?|共)\s*{QUANTITY}(?:\s*{QUANTITY})?\s*,\s*"
                         rf"(?:截[至止][^,。;\n]{{1,42}},\s*)?"
                         rf"已(?:经)?(?:使用|用)\s*{QUANTITY}(?:\s*{QUANTITY})?\s*,\s*{REMAINDER}")
        for prefix in (rf"{label}\s*{REMAINDER}", rf"{REMAINDER}\s*{label}", usage_summary):
            for match in re.finditer(rf"{prefix}\s*[:=为]?\s*{VALUE}(?:\s*{VALUE})?", message):
                amount, unit, extra, extra_unit = match.groups()
                amount_mb = parse_amount(amount, unit[0] + "B")
                if extra and unit[0] != extra_unit[0]:
                    amount_mb += parse_amount(extra, extra_unit[0] + "B")
                amounts.add(amount_mb)
        if len(amounts) == 1:
            return kind, amounts.pop()
        if amounts:
            return None
    return None


def carrier_reading(message, received_at):
    parsed = carrier_allowance(message)
    if parsed is None:
        return None
    as_of = received_at
    cutoff = CARRIER_CUTOFF.search(unicodedata.normalize("NFKC", message))
    if cutoff:
        try:
            as_of = datetime(*map(int, cutoff.groups()), tzinfo=BEIJING)
        except ValueError:
            return None
        if as_of > received_at:
            return None
    return (*parsed, as_of, received_at)
