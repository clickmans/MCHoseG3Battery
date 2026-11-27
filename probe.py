"""2.4G 鼠标电量探针（只读诊断）。

用法：
    python probe.py --list            列出所有 HID 集合与报文字节结构
    python probe.py --listen 12       监听 12 秒，看哪个接收器在收鼠标/厂商帧
    python probe.py --probe           对形状匹配的集合发送已知只读查询，打印原始回包

设计原则：只发"读状态/读电量"的查询，不写配置、不改灯、不碰固件；
形状（集合 + 报告 ID + 长度）对不上就一个字节都不发。
"""
from __future__ import annotations

import argparse
import sys
import time

import hid

from hidshape import describe, report_map

VENDOR_PAGE_MIN = 0xFF00


def _path(d) -> str:
    p = d.get("path")
    return p.decode("utf-8", "replace") if isinstance(p, bytes) else (p or "")


def _tag(d) -> str:
    return "%04X:%04X MI%s %04X:%04X" % (
        d.get("vendor_id", 0), d.get("product_id", 0), d.get("interface_number"),
        d.get("usage_page", 0), d.get("usage", 0))


def inventory(with_hex: bool = False):
    """枚举 + 读描述符，返回带 shape 的设备条目（只读，不发任何命令）。"""
    rows = []
    for d in hid.enumerate():
        row = dict(d, path=_path(d), raw_path=d["path"])
        try:
            dev = hid.device()
            dev.open_path(d["path"])
            desc = bytes(dev.get_report_descriptor())
            row["shape"] = describe(desc)
            if with_hex:
                row["desc_hex"] = desc.hex(" ").upper()
            dev.close()
        except Exception as exc:                      # noqa: BLE001 - 诊断工具需要宽容
            row["shape"] = f"<descriptor unavailable: {type(exc).__name__}>"
            if with_hex:
                row["desc_hex"] = ""
        rows.append(row)
    return rows


def cmd_list() -> int:
    rows = inventory()
    by_device = {}
    for r in rows:
        by_device.setdefault((r["vendor_id"], r["product_id"], r.get("product_string")), []).append(r)
    print(f"HID 集合总数 {len(rows)}，物理设备 {len(by_device)}\n")
    for (vid, pid, name), items in sorted(by_device.items()):
        print(f"{vid:04X}:{pid:04X}  {name!r}")
        for r in sorted(items, key=lambda x: (x.get("interface_number", -1), x.get("usage_page", 0))):
            print(f"   MI{str(r.get('interface_number')):<3} "
                  f"{r.get('usage_page', 0):04X}:{r.get('usage', 0):04X}   {r['shape']}")
        print()
    print("说明：'x65' 表示该报告 65 字节（含报告 ID）；无编号报告按载荷计。")
    return 0


def cmd_listen(seconds: int) -> int:
    rows = [r for r in inventory() if r.get("vendor_id")]
    handles = []
    for r in rows:
        try:
            dev = hid.device()
            dev.open_path(r["raw_path"])
            dev.set_nonblocking(1)
            handles.append((r, dev))
        except Exception:
            continue
    print(f"已打开 {len(handles)} 个集合，监听 {seconds} 秒。"
          f"请现在【快速晃动鼠标、滚轮、点击左右键】，然后等结束。\n")
    deadline = time.monotonic() + seconds
    seen = {}
    try:
        while time.monotonic() < deadline:
            busy = False
            for r, dev in handles:
                try:
                    data = dev.read(64)
                except Exception:
                    continue
                if data:
                    busy = True
                    key = _tag(r)
                    cnt, first = seen.get(key, (0, None))
                    if first is None:
                        first = bytes(data)
                    seen[key] = (cnt + 1, first)
            if not busy:
                time.sleep(0.01)
    finally:
        for _, dev in handles:
            try:
                dev.close()
            except Exception:
                pass

    print("有输入上报的集合（按设备）：")
    for key, (cnt, first) in sorted(seen.items(), key=lambda kv: -kv[1][0]):
        print(f"  {key}   {cnt} 帧   首帧 {first.hex(' ').upper()}")
    if not seen:
        print("  （无）——鼠标可能休眠，或集合被系统独占")
    return 0


def _read_until(dev, length: int, deadline: float, header: bytes):
    while time.monotonic() < deadline:
        raw = dev.read(length, max(1, int((deadline - time.monotonic()) * 1000)))
        if not raw:
            return None
        frame = bytes(raw)
        if frame.startswith(header):
            return frame
    return None


def probes_for(row):
    """按形状给出候选只读查询：只有集合与长度都对上才返回步骤。"""
    shape = report_map(_descriptor(row))
    page_usage = (row.get("usage_page"), row.get("usage"))
    steps = []

    if page_usage == (0xFF01, 0x0010) and shape["input"].get(0) == 64 and shape["output"].get(0) == 64:
        steps = [
            ("在线状态", bytes.fromhex("00 55 ED").ljust(65, b"\0"), b"\xAA\xED", 64),
            ("电量", bytes.fromhex("00 55 30 A5 0B 2E 01 01 01").ljust(65, b"\0"), b"\xAA\x30", 64),
        ]
        return "mchose_g3v2", steps

    if page_usage == (0xFF01, 0x0001) and shape["input"].get(0x4D) == 63 and shape["output"].get(0x4D) == 63:
        steps = [("设备信息/电量", bytes([0x4D, 1, 1, 0, 0, 9, 0, 0, 8]).ljust(64, b"\0"), b"\x4D", 64)]
        return "mchose_v3", steps

    if page_usage == (0xFF02, 0x0002) and shape["input"].get(0x08) == 16 and shape["output"].get(0x08) == 16:
        steps = [
            ("在线门控", bytes([0x08, 0x03]).ljust(17, b"\0"), b"\x08\x03", 17),
            ("电量", bytes([0x08, 0x04]).ljust(17, b"\0"), b"\x08\x04", 17),
        ]
        return "compx_ff02", steps

    return None, []


_DESC_CACHE = {}


def _descriptor(row) -> bytes:
    key = row["raw_path"]
    if key not in _DESC_CACHE:
        dev = hid.device()
        dev.open_path(row["raw_path"])
        _DESC_CACHE[key] = bytes(dev.get_report_descriptor())
        dev.close()
    return _DESC_CACHE[key]


def cmd_probe() -> int:
    rows = inventory()
    tried = 0
    for row in rows:
        kind, steps = probes_for(row)
        if not kind or not steps:
            continue
        if row.get("usage_page", 0) < VENDOR_PAGE_MIN:
            continue
        tried += 1
        print(f"\n=== {_tag(row)}  产品串 {row.get('product_string')!r}  协议猜测 {kind} ===")
        dev = hid.device()
        try:
            dev.open_path(row["raw_path"])
            dev.set_nonblocking(1)
        except Exception as exc:                      # noqa: BLE001
            print(f"  打开失败：{type(exc).__name__} {exc}")
            continue
        try:
            for label, request, header, length in steps:
                written = dev.write(request)
                print(f"  写 {label}: {written}/{len(request)} 字节  {request[:12].hex(' ').upper()}")
                reply = _read_until(dev, length, time.monotonic() + 1.2, header)
                if reply is None:
                    print("    回包：无（休眠/不支持/长度不符）")
                else:
                    print(f"    回包：{reply.hex(' ').upper()}")
                    print(f"    解读：头 {reply[:2].hex(' ').upper()}，"
                          f"第8字节={reply[8] if len(reply) > 8 else 'NA'}，"
                          f"第9字节={reply[9] if len(reply) > 9 else 'NA'}")
                time.sleep(0.08)
        finally:
            dev.close()

    if not tried:
        print("\n没有任何集合的形状匹配已知迈从/CompX 协议，因此没有发送任何字节。")
        print("请把 `python probe.py --list` 的完整输出发给我，或在鼠标醒着时用 --listen 观察。")
    return 0


def cmd_who(seconds: int = 10) -> int:
    """晃动鼠标，看哪个接收器收到帧 —— 不需要知道协议就能定位设备。"""
    rows = [r for r in inventory()
            if r.get("vendor_id")
            and (r.get("usage_page", 0) >= VENDOR_PAGE_MIN
                 or (r.get("usage_page"), r.get("usage")) == (0x0001, 0x0002))]
    handles = []
    for r in rows:
        try:
            dev = hid.device()
            dev.open_path(r["raw_path"])
            dev.set_nonblocking(1)
            handles.append((r, dev))
        except Exception:
            continue

    print(f"已打开 {len(handles)} 个候选集合。")
    print(f"接下来 {seconds} 秒：请【持续晃动这只无线鼠标、滚轮】，不要点击按键。\n")
    deadline = time.monotonic() + seconds
    seen = {}
    try:
        while time.monotonic() < deadline:
            busy = False
            for r, dev in handles:
                try:
                    data = dev.read(64)
                except Exception:
                    continue
                if data:
                    busy = True
                    key = _tag(r)
                    cnt, first = seen.get(key, (0, None))
                    seen[key] = (cnt + 1, bytes(data) if first is None else first)
            if not busy:
                time.sleep(0.005)
    finally:
        for _, dev in handles:
            try:
                dev.close()
            except Exception:
                pass

    print("收到帧的集合：")
    for key, (cnt, first) in sorted(seen.items(), key=lambda kv: -kv[1][0]):
        print(f"  {key}   {cnt:5d} 帧   首帧 {first[:16].hex(' ').upper()}")
    if not seen:
        print("  （无）——鼠标在休眠、接收器被占用，或集合不允许并发读取。")
        return 0

    owners = {}
    for key, (cnt, _) in seen.items():
        owners.setdefault(key.split(" MI")[0], 0)
        owners[key.split(" MI")[0]] += cnt
    top = max(owners, key=owners.get)
    print()
    print(f"帧数最多的设备：{top}（{owners[top]} 帧）")
    print("如果这期间你只晃了这只鼠标，那么它就是这个接收器；这一点决定后续该逆向哪个 VID。")
    return 0


def _key(r):
    return (r.get("vendor_id", 0), r.get("product_id", 0), str(r.get("product_string")),
            r.get("usage_page", 0), r.get("usage", 0), r.get("interface_number"))


def _snapshot():
    rows = inventory(with_hex=True)
    return rows


def _count(rows):
    c = {}
    for r in rows:
        c[_key(r)] = c.get(_key(r), 0) + 1
    return c


def _delta(old_rows, new_rows):
    """old 有、new 没有的集合（按多重集计数）。"""
    old, new = _count(old_rows), _count(new_rows)
    gone = []
    for k, n in old.items():
        if new.get(k, 0) < n:
            gone.append(k)
    return gone


def _fmt(k):
    vid, pid, name, page, usage, mi = k
    return f"{vid:04X}:{pid:04X}  {name!r}  MI{mi}  {page:04X}:{usage:04X}"


def _dump(rows, keys, out):
    for k in keys:
        for r in rows:
            if _key(r) == k:
                out.append(f"  {_fmt(k)}")
                out.append(f"     报文结构：{r.get('shape')}")
                if r.get("desc_hex"):
                    out.append(f"     报告描述符：{r['desc_hex']}")
                break


def cmd_ab() -> int:
    """拔插对照：靠物理拔插确定"哪个接收器属于这只鼠标"。"""
    report = []
    say = lambda s="": (print(s), report.append(s))  # noqa: E731

    say("=" * 62)
    say("拔插对照诊断（全程只读，不会向任何设备写入数据）")
    say("=" * 62)
    say()

    rows_a = _snapshot()
    say(f"[1/3] 已记录当前 HID 集合：{len(rows_a)} 个。")
    say()
    warn = [k for k in {_key(r) for r in rows_a} if k[0] in (0x3837, 0x258A, 0x05AC)]
    if warn:
        say("      其中迈从/常见无线方案的 VID：")
        for k in sorted(warn):
            say(f"        {_fmt(k)}")
        say()

    print(">>> 现在请【拔掉鼠标的 2.4G 接收器】，只拔这一个，然后按回车继续…")
    try:
        input()
    except EOFError:
        print("（未检测到交互输入，退出）")
        return 1

    rows_b = _snapshot()
    gone = _delta(rows_a, rows_b)
    say()
    say(f"[2/3] 拔掉后剩余 {len(rows_b)} 个；消失的集合 {len(gone)} 个：")
    if gone:
        _dump(rows_a, sorted(gone), report)
    else:
        say("      没有任何集合消失 —— 可能拔的不是这只鼠标的接收器，或接收器枚举在别的接口上。")
    say()

    print(">>> 请把接收器【插回原来的 USB 口】，然后按回车继续…")
    try:
        input()
    except EOFError:
        print("（未检测到交互输入，退出）")
        return 1

    rows_c = _snapshot()
    back = _delta(rows_b, rows_c)
    say()
    say(f"[3/3] 插回后共 {len(rows_c)} 个；重新出现的集合 {len(back)} 个：")
    if back:
        _dump(rows_c, sorted(back), report)
    else:
        say("      没有新增 —— 插回可能换了端口，或需要等 2~3 秒再试。")
    say()

    vids = {k[0] for k in gone}
    say("-" * 62)
    say("判断：")
    if not gone:
        say("  这次没有捕获到拔插差异，请重跑一次；确保拔的是接收器而不是鼠标电源开关。")
    elif 0x3837 in vids:
        say("  该接收器走在 3837（迈从自有方案），可走 g3v2 / v3 协议树。")
        say("  下一步：把本报告发我，我按实际产品串与集合长度对齐门禁。")
    else:
        say("  该接收器的 VID 不是 3837，不是迈从自有方案的报文结构。")
        say("  也就是说：当前任何已知协议代码都不会碰它，只能按未知协议逆向。")
        say("  需要你在 M HUB 显示电量时抓一次 USB 包，才能确定查询与回包。")
    say("-" * 62)

    print()
    return 0


def cmd_feat() -> int:
    """只读 dump 所有厂商集合的 feature 报告：不发送任何命令，纯读取当前状态。"""
    rows = [r for r in inventory() if r.get("vendor_id")]
    hit = 0
    for r in rows:
        if r.get("usage_page", 0) < VENDOR_PAGE_MIN:
            continue
        try:
            dev = hid.device()
            dev.open_path(r["raw_path"])
        except Exception as exc:                      # noqa: BLE001
            print(f"{_tag(r)}  打开失败 {type(exc).__name__}")
            continue
        feat = report_map(_descriptor(r)).get("feature", {})
        ids = sorted(feat) if feat else [0]
        for rid in ids:
            size = max(feat.get(rid, 0), 8)
            data = None
            for attempt in (size, size + 1):
                try:
                    data = bytes(dev.get_feature_report(rid, attempt))
                    break
                except Exception:                     # noqa: BLE001
                    continue
            hit += 1
            if data is None:
                print(f"{_tag(r)}  feature {rid:02X}  读取失败")
                continue
            nz = sum(1 for b in data if b)
            print(f"{_tag(r)}  feature {rid:02X}  长度 {len(data)}  非零字节 {nz}")
            print(f"     {data[:32].hex(' ').upper()}")
        dev.close()
    if not hit:
        print("\n没有可读的厂商 feature 报告。")
    else:
        print("\n以上均为纯读取，未向设备写入任何字节。若某集合的回包里出现 0~100 的"
              "孤立数值，很可能就是电量。")
    return 0


class _Tee:
    """把输出同时写到屏幕和报告文件，方便用户一次性把结果发回来。"""

    def __init__(self, stream, path):
        self.stream = stream
        self.fh = open(path, "a", encoding="utf-8")

    def write(self, s):
        self.stream.write(s)
        self.fh.write(s)
        return len(s)

    def flush(self):
        self.stream.flush()
        self.fh.flush()


def main() -> int:
    ap = argparse.ArgumentParser(description="2.4G 鼠标电量探针（只读）")
    ap.add_argument("--list", action="store_true", help="列出 HID 集合与报文结构")
    ap.add_argument("--listen", type=int, metavar="秒", help="监听输入上报，用于识别接收器")
    ap.add_argument("--probe", action="store_true", help="发送已知只读电量查询")
    ap.add_argument("--feat", action="store_true", help="只读 dump 厂商 feature 报告（零写入）")
    ap.add_argument("--ab", action="store_true", help="拔插对照：自动找出属于这只鼠标的接收器")
    ap.add_argument("--who", type=int, nargs="?", const=10, metavar="秒",
                    help="晃动鼠标，看哪个接收器收到帧（默认 10 秒）")
    ap.add_argument("--log", metavar="文件", help="同时把输出追加写入该文件")
    args = ap.parse_args()
    if args.log:
        sys.stdout = _Tee(sys.stdout, args.log)
    if args.list:
        return cmd_list()
    if args.who:
        return cmd_who(args.who)
    if args.ab:
        return cmd_ab()
    if args.listen:
        return cmd_listen(args.listen)
    if args.probe:
        return cmd_probe()
    if args.feat:
        return cmd_feat()
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
