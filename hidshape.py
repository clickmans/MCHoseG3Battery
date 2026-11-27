"""HID 报告描述符解析：把描述符拆成每个集合的报告 ID 与字节长度。"""
from __future__ import annotations


def _items(desc: bytes):
    """Yield (kind, tag, value) for short HID items; long items are skipped."""
    i, n = 0, len(desc)
    while i < n:
        b = desc[i]
        if b == 0xFE:                      # long item
            if i + 1 >= n:
                return
            i += 3 + desc[i + 1]
            continue
        size = (0, 1, 2, 4)[b & 0x03]
        body = desc[i + 1:i + 1 + size]
        if len(body) != size:
            return
        value = int.from_bytes(body, "little") if size else 0
        yield (b >> 2) & 0x03, (b >> 4) & 0x0F, value
        i += 1 + size


def report_map(desc: bytes) -> dict:
    """{direction: {report_id: byte_length}} for one interface descriptor."""
    out = {"input": {}, "output": {}, "feature": {}}
    rid, size, count = 0, 0, 0
    main = {0x8: "input", 0x9: "output", 0xB: "feature"}
    for kind, tag, value in _items(desc):
        if kind == 1:                      # global
            if tag == 0x7:
                size = value
            elif tag == 0x8:
                rid = value
            elif tag == 0x9:
                count = value
        elif kind == 0 and tag in main:    # main: Input / Output / Feature
            table = out[main[tag]]
            table[rid] = table.get(rid, 0) + (size * count + 7) // 8
    return out


def describe(desc: bytes) -> str:
    """Compact one-line summary such as 'in 08x17 | out 08x17'."""
    parts = []
    for direction in ("input", "output", "feature"):
        table = report_map(desc)[direction]
        if not table:
            continue
        short = {"input": "in", "output": "out", "feature": "feat"}[direction]
        parts.append(short + " " + " ".join(f"{rid:02X}x{size}" for rid, size in sorted(table.items())))
    return " | ".join(parts)
