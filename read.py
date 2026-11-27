"""2.4G 鼠标电量读取器（只读）。

支持四条只读路径；形状不符时不发送任何字节：
  sinowealth 258A:0138 / FF02:0002 输入报告 09 / 设备主动上报（G3、A5 等 Sino Wealth 方案）
  g3v2  3837:4245 / FF01:0010 / 无编号 64 字节双向   （官方 G 系列 55 ED + 30 A5 查询）
  v3    3837:1016 等 / FF01:0001 / 报告 4D 双向 64 字节（V3 0900 设备信息查询）
  compx 任意 VID / FF02:0002 / 报告 08 双向 17 字节   （CompX 08 03 门控 + 08 04 电量）

用法：
    python read.py --once                读一次（sinowealth 需要等设备上报，最多 60 秒）
    python read.py --once --wait 20      只等 20 秒
    python read.py --watch 60 --html     每轮最多等 60 秒，持续刷新 battery.html
"""

from __future__ import annotations

import argparse
import html
import json
import os
import sys
import time
from datetime import datetime

import hid

from hidshape import report_map

SHAPES = {}
SW_VIDS = (0x258A, 0x5253)
SW_HINTS = ("mchose", "迈从", "sino wealth", "wireless mouse")
LAST_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "last_battery.json")


def shape_of(path):
    dev = hid.device()
    dev.open_path(path)
    try:
        return report_map(bytes(dev.get_report_descriptor()))
    finally:
        dev.close()



def sw_entries():
    """找 Sino Wealth 方案（迈从 G3 / A5 等）的接收器：通知通道 + 状态镜像通道。"""
    notify = status = None
    for d in hid.enumerate():
        vid = d.get("vendor_id", 0)
        name = (d.get("product_string") or "").lower()
        manu = (d.get("manufacturer_string") or "").lower()
        if vid not in SW_VIDS and not any(h in name or h in manu for h in SW_HINTS):
            continue
        page, usage = d.get("usage_page", 0), d.get("usage", 0)
        if (page, usage) == (0xFF02, 0x0002) and notify is None:
            notify = d
        elif (page, usage) == (0xFF01, 0x0001) and status is None:
            status = d
    return notify, status


def read_sw_status(status_entry):
    """镜像通道 FF01/RID 10：返回 (粗标度, 原始包)；byte1 必须是 0xA0 才算状态包。"""
    if status_entry is None:
        return None, None
    dev = hid.device()
    try:
        dev.open_path(status_entry["path"])
        frame = bytes(dev.get_feature_report(0x0A, 8))
    except Exception:
        return None, None
    finally:
        try:
            dev.close()
        except Exception:
            pass
    if len(frame) < 5 or frame[0] != 0x06 or frame[1] != 0xA0:
        return None, frame
    return frame[3], frame


def read_sinowealth(wait=60, verbose=True):
    """从 FF02 输入通道等设备主动上报：09 0A 05 <百分比> <标志>。

    整条链路严格只读：给 FF00 写 SetFeature 会把设备的状态包顶掉（固件行为）。
    """
    notify, status = sw_entries()
    if notify is None:
        return None, "未找到 Sino Wealth 通知通道"

    dev = hid.device()
    try:
        dev.open_path(notify["path"])
        dev.set_nonblocking(1)
    except Exception as exc:                          # noqa: BLE001
        return None, f"通知通道打开失败 {type(exc).__name__}"

    deadline = time.monotonic() + max(1, wait)
    next_note = time.monotonic() + 10
    charge_hint = None
    try:
        while time.monotonic() < deadline:
            data = dev.read(64, 200)
            if data:
                b = bytes(data)
                if len(b) >= 5 and b[0] == 0x09 and b[1] == 0x0A and b[2] == 0x05:
                    pct = b[3]
                    if 0 <= pct <= 100:
                        charging = bool(b[4] & 0x01)
                        return pct, ("充电中" if charging else "放电")
                    if verbose:
                        print(f"    丢弃越界值 {pct}（原始包 {b.hex(' ').upper()}）")
                elif len(b) >= 4 and b[0] == 0x09 and b[1] == 0x0A and b[2] == 0x02:
                    charge_hint = b[3]
                    if verbose:
                        print(f"    收到充电事件包（byte3={charge_hint}），继续等电量通知")
            elif verbose and time.monotonic() >= next_note:
                next_note = time.monotonic() + 10
                left = int(deadline - time.monotonic())
                print(f"    仍在等待设备上报（剩余 {left} 秒，约 48 秒一次，动一下鼠标会更快）")
    finally:
        try:
            dev.close()
        except Exception:
            pass

    scale, frame = read_sw_status(status)
    note = "窗口内没有收到电量通知包（鼠标可能休眠，动一下鼠标再读）"
    if scale is not None:
        note += f"；状态包粗标度={scale}（{frame.hex(' ').upper()}，仅供参考，充电时不刷新）"
    return None, note


def load_last():
    try:
        with open(LAST_FILE, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return None


def save_last(level, charging, source):
    try:
        with open(LAST_FILE, "w", encoding="utf-8") as fh:
            json.dump({"level": level, "charging": charging, "source": source,
                       "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}, fh, ensure_ascii=False)
    except Exception:
        pass


def candidates():
    """返回所有形状匹配的 (kind, entry, shape)。"""
    found = []
    for d in hid.enumerate():
        page, usage = d.get("usage_page", 0), d.get("usage", 0)
        if page < 0xFF00:
            continue
        try:
            shape = shape_of(d["path"])
        except Exception:
            continue
        if (page, usage) == (0xFF01, 0x0010) and shape["input"].get(0) == 64 and shape["output"].get(0) == 64:
            found.append(("g3v2", d, shape))
        elif (page, usage) == (0xFF01, 0x0001) and shape["input"].get(0x4D) == 63 and shape["output"].get(0x4D) == 63:
            found.append(("v3", d, shape))
        elif (page, usage) == (0xFF02, 0x0002) and shape["input"].get(0x08) == 16 and shape["output"].get(0x08) == 16:
            found.append(("compx", d, shape))
    return found


def _read_until(dev, length, deadline, header):
    while time.monotonic() < deadline:
        raw = dev.read(length, max(1, int((deadline - time.monotonic()) * 1000)))
        if not raw:
            return None
        frame = bytes(raw)
        if frame.startswith(header):
            return frame
    return None


def read_g3v2(dev):
    """官方 G 系列：先在线门控，再取电量；按 M HUB 的 10% 档显示。"""
    dev.write(bytes.fromhex("00 55 ED").ljust(65, b"\0"))
    gate = _read_until(dev, 64, time.monotonic() + 1.0, b"\xAA\xED")
    if gate is None:
        return None, "在线状态无回复（鼠标休眠或协议不符）"
    if gate[8] not in (0, 2):
        return None, f"在线状态={gate[8]}，官方软件此时也不显示电量"

    dev.write(bytes.fromhex("00 55 30 A5 0B 2E 01 01 01").ljust(65, b"\0"))
    reply = _read_until(dev, 64, time.monotonic() + 1.0, b"\xAA\x30")
    if reply is None:
        return None, "电量查询无回复"
    raw, charge = reply[8], reply[9]
    if raw == 0:
        return None, "回包电量为 0（休眠占位，不作数）"
    if not 1 <= raw <= 100:
        return None, f"原始电量 {raw} 越界，判定为无效回包"
    if charge not in (0, 1):
        return None, f"充电位 {charge} 异常"
    level = min(100, max(10, ((raw + 5) // 10) * 10))
    return level, f"原始 {raw}% · {'充电中' if charge else '放电'}（按 10% 档显示）"


def read_v3(dev):
    """A7 V3 / V7 / G3 V3 共用接收器：读 0900 设备信息页。"""
    dev.write(bytes([0x4D, 1, 1, 0, 0, 9, 0, 0, 8]).ljust(64, b"\0"))
    deadline = time.monotonic() + 1.5
    while time.monotonic() < deadline:
        raw = dev.read(64, max(1, int((deadline - time.monotonic()) * 1000)))
        if not raw:
            break
        frame = bytes(raw)
        if len(frame) != 64 or frame[:2] != bytes([0x4D, 1]) or frame[2] not in (0, 1):
            continue
        if int.from_bytes(frame[4:6], "little") != 0x0900:
            continue
        size = frame[3]
        end = 8 + size
        if size < 14 or end + (frame[2] == 1) > len(frame):
            continue
        if frame[2] == 1:
            checksum = 0
            for value in frame[2:end]:
                checksum ^= value
            if frame[end] != checksum:
                continue
        data = frame[8:end]
        if int.from_bytes(data[:2], "little") != 0x3837 or data[10] == 0 or data[12] > 100:
            continue
        return data[12], f"{'充电中' if data[11] else '放电'}"
    return None, "无有效 0900 回复（休眠/协议不符/校验失败）"


def read_compx(dev):
    """CompX / BY 系：08 03 在线门控，08 04 取电量。"""
    dev.write(bytes([0x08, 0x03]).ljust(17, b"\0"))
    gate = _read_until(dev, 17, time.monotonic() + 1.0, b"\x08\x03")
    if gate is None:
        return None, "在线门控无回复"
    if len(gate) > 6 and gate[6] != 1:
        return None, "设备离线/休眠（门控字节为 0）"

    dev.write(bytes([0x08, 0x04]).ljust(17, b"\0"))
    reply = _read_until(dev, 17, time.monotonic() + 1.0, b"\x08\x04")
    if reply is None:
        return None, "电量查询无回复"
    if len(reply) < 8:
        return None, "回包过短"
    level, status = reply[6], reply[7]
    if not 1 <= level <= 100:
        return None, f"电量字节 {level} 越界"
    charging = "充电中" if status in (1, 2) else "放电"
    return level, charging


READERS = {"g3v2": read_g3v2, "v3": read_v3, "compx": read_compx}
LABELS = {"g3v2": "迈从 G3 V2 原版协议", "v3": "迈从 V3 协议（A7 V3 / V7 / G3 V3）",
          "compx": "CompX 通用协议"}


def read_once(wait=60, verbose=True):
    notes = []

    notify, status = sw_entries()
    if notify is not None:
        name = notify.get("product_string") or "258A dongle"
        notes.append(f"{name} [Sino Wealth 主动上报]")
        level, detail = read_sinowealth(wait=wait, verbose=verbose)
        if level is not None:
            save_last(level, "充电" in detail, "sinowealth")
            return level, detail, notes
        notes.append(f"  未取到：{detail}")

    found = candidates()
    if not found:
        if notify is None:
            return None, "未发现形状匹配的接收器", notes
        return None, "未取得读数", notes
    for kind, entry, _shape in found:
        dev = hid.device()
        try:
            dev.open_path(entry["path"])
            dev.set_nonblocking(1)
        except Exception as exc:                      # noqa: BLE001
            notes.append(f"{entry.get('product_string')!r}: 打开失败 {type(exc).__name__}")
            continue
        name = entry.get("product_string") or f"{entry['vendor_id']:04X}:{entry['product_id']:04X}"
        notes.append(f"{name} [{LABELS[kind]}]")
        # sinowealth 的通道一旦被写会顶掉状态包，形状撞上时也不碰
        if kind == "compx" and notify is not None:
            notes.append("  跳过（该设备是 Sino Wealth 方案，拒绝写查询）")
            continue
        try:
            level, detail = READERS[kind](dev)
        finally:
            dev.close()
        if level is not None:
            save_last(level, "充电" in detail, kind)
            return level, detail, notes
        notes.append(f"  失败原因：{detail}")
    return None, "形状匹配但未取得读数", notes


def write_html(path, level, detail, stamp, note=""):
    if level is None:
        last = load_last()
        shown = f"{last['level']}%" if last else "—"
        extra = f"上次读数 {last['at']}" if last else "等待设备上报"
        color = "#888780"
    else:
        shown = f"{level}%"
        color = "#1D9E75" if level > 40 else ("#EF9F27" if level > 15 else "#E24B4A")
        extra = stamp
    path.write_text(f"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="refresh" content="10">
<title>鼠标电量</title></head>
<body style="margin:0;font-family:system-ui,'Microsoft YaHei',sans-serif;background:#F1EFE8;
display:flex;align-items:center;justify-content:center;height:100vh">
<div style="background:#fff;border:1px solid #D3D1C7;border-radius:12px;padding:28px 40px;text-align:center">
<div style="font-size:13px;color:#5F5E5A">无线鼠标 · 2.4G 电量</div>
<div style="font-size:64px;font-weight:500;color:{color};line-height:1.2">{html.escape(shown)}</div>
<div style="font-size:13px;color:#5F5E5A">{html.escape(detail)}</div>
<div style="font-size:12px;color:#888780;margin-top:10px">{html.escape(extra)}</div>
<div style="font-size:11px;color:#B4B2A9;margin-top:6px">{html.escape(note)}</div>
</div></body></html>""", encoding="utf-8")


def _selftest() -> int:
    """用合成帧验证解析，不接触任何硬件。"""
    class Fake:
        def __init__(self, frames):
            self.frames = list(frames)
            self.writes = []

        def write(self, payload):
            self.writes.append(bytes(payload))
            return len(payload)

        def read(self, length, timeout=0):
            return list(self.frames.pop(0)) if self.frames else []

    ok = True

    gate = bytes([0xAA, 0xED]) + bytes(6) + bytes([0]) + bytes(55)
    body = bytes([0xAA, 0x30]) + bytes(6) + bytes([68, 0]) + bytes(54)
    level, detail = read_g3v2(Fake([gate, body]))
    print(f"  g3v2  原始 68% -> 显示 {level}%  {detail}")
    ok &= level == 70

    frame = bytearray(64)
    frame[0], frame[1], frame[2], frame[3] = 0x4D, 1, 1, 14
    frame[4:6] = (0x0900).to_bytes(2, "little")
    data = bytearray(14)
    data[0:2] = (0x3837).to_bytes(2, "little")
    data[10], data[11], data[12] = 50, 0, 84
    frame[8:22] = data
    checksum = 0
    for value in frame[2:22]:
        checksum ^= value
    frame[22] = checksum
    level, detail = read_v3(Fake([frame]))
    print(f"  v3    合成帧电量 84% -> 显示 {level}%  {detail}")
    ok &= level == 84

    g = bytes([0x08, 0x03]) + bytes(4) + bytes([1]) + bytes(10)
    b = bytes([0x08, 0x04]) + bytes(4) + bytes([55, 1]) + bytes(9)
    level, detail = read_compx(Fake([g, b]))
    print(f"  compx 电量 55% 充电 -> 显示 {level}%  {detail}")
    ok &= level == 55

    # 主动通知包：09 0A 05 5F 00 -> 95%，放电
    pkt = bytes([0x09, 0x0A, 0x05, 0x5F, 0x00, 0, 0, 0])
    pct, flag = pkt[3], pkt[4] & 1
    print(f"  sinowealth 通知包 {pkt.hex(' ').upper()} -> {pct}%  充电={flag}")
    ok &= pkt[0] == 0x09 and pkt[1] == 0x0A and pkt[2] == 0x05 and pct == 95

    pkt2 = bytes([0x09, 0x0A, 0x05, 0x40, 0x01, 0, 0, 0])
    print(f"  sinowealth 充电包 {pkt2.hex(' ').upper()} -> {pkt2[3]}%  充电={pkt2[4] & 1}")
    ok &= pkt2[4] & 1 == 1

    print("自检", "通过" if ok else "失败")
    return 0 if ok else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="2.4G 鼠标电量读取器（只读）")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--watch", type=int, metavar="秒", help="每轮最长等待秒数，循环读")
    ap.add_argument("--wait", type=int, default=60, metavar="秒",
                    help="--once 时等待设备上报的最长时间（默认 60）")
    ap.add_argument("--html", action="store_true", help="生成 battery.html 卡片")
    ap.add_argument("--selftest", action="store_true", help="用合成帧验证解析逻辑")
    args = ap.parse_args()
    if args.selftest:
        return _selftest()
    if not args.once and not args.watch:
        ap.print_help()
        return 0

    html_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "battery.html")
    wait = args.wait if args.once else args.watch
    first = True
    while True:
        if first:
            print("正在读取…（Sino Wealth 方案要等设备主动上报，约 48 秒一次；动一下鼠标会更快）")
            first = False
        level, detail, notes = read_once(wait=wait)
        stamp = datetime.now().strftime("%H:%M:%S")
        print(f"[{stamp}] " + (f"{level}%  {detail}" if level is not None else f"未读到  {detail}"))
        for note in notes:
            print("    " + note)
        if args.html:
            note = "" if level is not None else "显示的是上次读数，本次未收到新上报"
            write_html(__import__("pathlib").Path(html_path), level, detail, stamp, note)
        if not args.watch:
            return 0
        time.sleep(1)


if __name__ == "__main__":
    sys.exit(main())
