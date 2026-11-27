"""一键诊断入口：晃动定位 -> 拔插对照 -> 枚举 -> 只读查询 -> feature dump。

设计目标：任何一步出错都不丢证据。
- 所有输出实时写 report.txt（每行 flush），崩溃前的内容一定在文件里；
- 每一步单独 try/except，某一步失败不影响后面的步骤；
- 结束前停住窗口，不依赖 cmd 的 pause。
"""
from __future__ import annotations

import json
import sys
import time
import traceback
import pathlib

HERE = pathlib.Path(__file__).resolve().parent
REPORT = HERE / "report.txt"
SNAP = HERE / "snapshot_a.json"


class Tee:
    def __init__(self, stream, fh):
        self.stream = stream
        self.fh = fh

    def write(self, s):
        try:
            self.stream.write(s)
            self.stream.flush()
        except Exception:
            pass
        try:
            self.fh.write(s)
            self.fh.flush()
        except Exception:
            pass
        return len(s)

    def flush(self):
        for obj in (self.stream, self.fh):
            try:
                obj.flush()
            except Exception:
                pass

    def isatty(self):
        return False


def banner(out, text):
    out("\n" + "=" * 64)
    out(text)
    out("=" * 64)


def hold_window():
    print()
    print("-" * 64)
    print("诊断结束。报告已写入：")
    print(f"    {REPORT}")
    print("把上面这个文件发我即可。窗口会停在这里，看完再关。")
    print("-" * 64)
    for _ in range(3):
        try:
            input("按回车关闭窗口… ")
            break
        except (EOFError, KeyboardInterrupt):
            break


def main() -> int:
    fh = open(REPORT, "w", encoding="utf-8")
    real_stdout = sys.stdout
    sys.stdout = Tee(real_stdout, fh)
    sys.stderr = sys.stdout

    print(f"时间：{time.strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"Python：{sys.executable} {sys.version.split()[0]}")
    print(f"目录：{HERE}")
    print(f"报告：{REPORT}")
    print()

    try:
        import probe
    except Exception:
        banner(print, "致命错误：无法导入 probe.py")
        traceback.print_exc()
        hold_window()
        return 2

    stages = []

    def run(title, fn, *a):
        stages.append(title)
        banner(print, title)
        try:
            return fn(*a)
        except Exception:
            print(f"[该步骤出错，已记录，继续下一步]")
            traceback.print_exc()
            return None

    # 1. 晃动定位
    run("第 1 步：晃动鼠标 10 秒，看哪个接收器收到帧", probe.cmd_who, 10)

    # 2. 拔插对照（快照先落盘，中途退出也不丢）
    banner(print, "第 2 步：拔插对照")
    rows_a = None
    try:
        rows_a = probe._snapshot()
        payload = [
            {
                "vid": r.get("vendor_id"), "pid": r.get("product_id"),
                "name": r.get("product_string"),
                "page": r.get("usage_page"), "usage": r.get("usage"),
                "mi": r.get("interface_number"), "shape": r.get("shape"),
                "desc": r.get("desc_hex", ""),
            }
            for r in rows_a
        ]
        SNAP.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"[1/3] 已记录 {len(rows_a)} 个 HID 集合（快照已存 {SNAP.name}）")
    except Exception:
        print("[1/3] 记录快照失败：")
        traceback.print_exc()

    if rows_a is not None:
        print()
        print(">>> 现在请【拔掉鼠标的 2.4G 接收器】，只拔这一个，然后回这个窗口按回车…")
        try:
            input()
        except (EOFError, KeyboardInterrupt):
            print("（收不到键盘输入，跳过拔插对照）")
            rows_a = None

    if rows_a is not None:
        try:
            rows_b = probe._snapshot()
            gone = probe._delta(rows_a, rows_b)
            print(f"\n[2/3] 拔掉后剩 {len(rows_b)} 个，消失 {len(gone)} 个：")
            if gone:
                for k in sorted(gone):
                    print(f"  {probe._fmt(k)}")
                    for r in rows_a:
                        if probe._key(r) == k:
                            print(f"     报文结构：{r.get('shape')}")
                            if r.get("desc_hex"):
                                print(f"     描述符：{r['desc_hex']}")
                            break
            else:
                print("      没有集合消失 —— 可能拔的不是这只鼠标的接收器，或接收器在别的接口上。")
        except Exception:
            print("[2/3] 失败：")
            traceback.print_exc()
            gone = []

        print()
        print(">>> 请把接收器【插回原来的 USB 口】，等 2 秒，然后按回车…")
        try:
            input()
        except (EOFError, KeyboardInterrupt):
            print("（收不到键盘输入，跳过）")

        try:
            rows_c = probe._snapshot()
            back = probe._delta(rows_b, rows_c)
            print(f"\n[3/3] 插回后共 {len(rows_c)} 个，重新出现 {len(back)} 个：")
            for k in sorted(back):
                print(f"  {probe._fmt(k)}")
            if not back:
                print("      没有新增 —— 可能换了端口，或需要再等几秒。")

            vids = {k[0] for k in gone}
            print("\n" + "-" * 64)
            print("判断：")
            if not gone:
                print("  没抓到拔插差异，需重跑；确认拔的是接收器而不是鼠标电源开关。")
            elif 0x3837 in vids:
                print("  该接收器走 3837（迈从自有方案），可走 g3v2 / v3 协议树。")
            else:
                print("  该接收器的 VID 不是 3837，不是迈从自有方案的结构，")
                print("  现有的 MCHOSE 协议一条都不会碰它，需要按未知协议逆向。")
            print("-" * 64)
        except Exception:
            print("[3/3] 失败：")
            traceback.print_exc()

    # 3. 枚举 + 查询
    run("第 3 步：全部 HID 集合", probe.cmd_list)
    run("第 4 步：已知只读查询（形状不符则零发送）", probe.cmd_probe)
    run("第 5 步：只读 dump 厂商 feature 报告（零写入）", probe.cmd_feat)

    print()
    print(f"完成。共执行 {len(stages)} 个阶段。")
    hold_window()
    return 0


if __name__ == "__main__":
    sys.exit(main())
