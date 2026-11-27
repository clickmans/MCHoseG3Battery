"""生成 exe 用的 app.ico（多尺寸，32bpp + 透明）。

复用 tray_app 里的 GDI 绘制逻辑，把圆角底板 + 文字的位图写成标准 ICO。
用法：python tools/make_icon.py
"""
from __future__ import annotations

import ctypes
import os
import struct
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "src"))

import tray_app as app                                        # noqa: E402

SIZES = (16, 24, 32, 48, 64, 128, 256)
TEXT = "G3"


def render_bgra(size: int) -> bytes:
    hdc = app.user32.GetDC(None)
    mem = app.gdi32.CreateCompatibleDC(hdc)
    bmi = app.BITMAPINFO()
    bmi.bmiHeader.biSize = ctypes.sizeof(app.BITMAPINFOHEADER)
    bmi.bmiHeader.biWidth = size
    bmi.bmiHeader.biHeight = -size
    bmi.bmiHeader.biPlanes = 1
    bmi.bmiHeader.biBitCount = 32
    bits = ctypes.c_void_p()
    hbm = app.gdi32.CreateDIBSection(mem, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
    app.gdi32.SelectObject(mem, hbm)
    app._paint(mem, size, TEXT, app.COLOR_OK)
    raw = ctypes.string_at(bits, size * size * 4)

    out = bytearray(raw)
    for i in range(0, len(out), 4):
        if out[i] == 0xFF and out[i + 1] == 0x00 and out[i + 2] == 0xFF:
            out[i + 3] = 0
        else:
            out[i + 3] = 0xFF

    app.gdi32.DeleteObject(hbm)
    app.gdi32.DeleteDC(mem)
    app.user32.ReleaseDC(None, hdc)

    # ICO 的 XOR 位图要求自下而上
    stride = size * 4
    rows = [bytes(out[y * stride:(y + 1) * stride]) for y in range(size)]
    return b"".join(reversed(rows))


def and_mask(size: int) -> bytes:
    row = (size + 31) // 32 * 4
    return bytes(row * size)


def build_ico(path: str) -> None:
    images = []
    for size in SIZES:
        xor = render_bgra(size)
        mask = and_mask(size)
        header = struct.pack("<IiiHHIIiiII", 40, size, size * 2, 1, 32, 0,
                             len(xor) + len(mask), 0, 0, 0, 0)
        images.append(header + xor + mask)

    offset = 6 + 16 * len(images)
    entries = b""
    for size, data in zip(SIZES, images):
        entries += struct.pack("<BBBBHHII", size % 256, size % 256, 0, 0, 1, 32,
                               len(data), offset)
        offset += len(data)
    with open(path, "wb") as fh:
        fh.write(struct.pack("<HHH", 0, 1, len(images)) + entries + b"".join(images))
    print(f"wrote {path}  ({os.path.getsize(path)} bytes, {len(images)} sizes)")


if __name__ == "__main__":
    target = os.path.join(ROOT, "assets", "app.ico")
    os.makedirs(os.path.dirname(target), exist_ok=True)
    build_ico(target)
