# 2.4G 鼠标电量托盘

把 2.4G 接收器里的电量百分比，直接画在 Windows 任务栏托盘图标上。

单文件 exe、免安装、零第三方依赖；**只读协议、不联网、不收集任何数据**。
开箱支持迈从 G3（Sino Wealth `258A:0138` 接收器），协议已抽成档案表，[可自行适配其他型号](docs/ADAPTING.md)。

```
托盘图标：绿底「85」        悬停：迈从 G3 · 85% 放电 · 21:04
```

---

## 一、这个项目是怎么来的

Windows 至今没有给 2.4G 鼠标提供通用的电量接口。标准 HID 里确实有个 Battery Strength（`UsagePage 0x06`），
但这类鼠标的固件普遍不声明它——所以系统设置里看不到电量，只能开着厂商软件（M HUB / ATK HUB 之类）看，
而厂商软件动辄常驻几百 MB、还要登录。

动手前先试了现成的开源电量工具，发现它们基本只覆盖迈从官方 `3837` 方案的接收器。
而我手上这只 G3 的接收器在设备树里是 **`258A:0138`（SINO WEALTH）**——不在任何白名单里，
程序连一个字节都不会发，界面永远读不到。

于是换成自己摸协议：

1. 用 SetupAPI 枚举 HID 集合，发现它有四个集合，只有 `FF02:0002` 是厂商自定义的；
2. 只读监听这个集合，收到设备**主动推送**的 8 字节报告，约 48 秒一帧；
3. 对照厂商软件的电量，确认 `09 0A 05 32 00` 里的 `0x32` 就是 50%，`byte4 bit0` 是充电标志；
4. 整个过程只做了 `ReadFile`，没有向设备写入任何字节，确认安全后才做成常驻工具。

协议结论、抓包记录和踩过的坑都写在本文和 [`docs/ADAPTING.md`](docs/ADAPTING.md) 里，
没有任何厂商代码，全部来自公开资料与对自有设备的黑盒观察。

## 二、能做什么

| 功能 | 说明 |
| --- | --- |
| 图标即电量 | 数字直接画在托盘图标上，`≥60` 绿、`20–59` 橙、`<20` 红 |
| 低电量提醒 | 跌破 20% 弹一次 Windows 系统通知，回到 20% 以上自动复位，不重复骚扰 |
| 开机自启 | 设置里一键开关，写 `HKCU\...\Run`，立即生效 |
| 兜底显示 | 没接收器 → 灰 `--`；接收器在但鼠标睡了 → 灰 `?`；有旧读数 → 沿用并标注时间 |
| 资源占用 | 约 10 MB 内存、空闲 CPU 0%（读取线程阻塞在 `ReadFile`，主线程阻塞在 `GetMessage`） |

## 三、快速开始

**方式一：用 Release（推荐）**

[![latest release](https://img.shields.io/github/v/release/clickmans/MCHoseG3Battery)](../../releases/latest)

直接下载：[**MCHoseG3Battery.exe**](../../releases/latest/download/MCHoseG3Battery.exe)（单文件，约 8 MB），放到任意目录双击即可。不需要 Python、不需要装任何运行库。

同页还有 `MCHoseG3Battery.exe.sha256`，可用 `certutil -hashfile MCHoseG3Battery.exe SHA256` 核对下载是否完整。

托盘里没看到图标时，点任务栏的 `^` 把它拖出来（Windows 11 默认折叠新图标），程序首次运行会提示一次。

**方式二：自己构建**（需要 Python 3.9+，仅构建期需要 PyInstaller）

```bat
pip install pyinstaller
build.bat
```

产物在 `dist\MCHoseG3Battery.exe`，单文件、无控制台、带图标与版本信息。

## 四、它是怎么读到电量的

```
┌──────────┐   2.4G 私有帧   ┌──────────────┐   厂商自定义 HID 报告   ┌─────────────┐
│  鼠标     │ ───────────────▶│  2.4G 接收器  │ ─────────────────────▶│  Windows    │
└──────────┘                 └──────────────┘                        └──────┬──────┘
                                                                            │ ReadFile
                                                                     ┌──────▼──────┐
                                                                     │  本项目      │
                                                                     │ 按字节取值   │
                                                                     └─────────────┘
```

软件完全不碰射频层：接收器已经把 2.4G 帧翻译成了 HID 报告，程序只需要在正确的集合上读、按正确的下标取数。

默认档案（迈从 G3 / Sino Wealth）：

| 项 | 值 |
| --- | --- |
| 设备 | `258A:0138`，产品串 `Wireless Mouse`，厂商 `SINO WEALTH` |
| 通道 | 集合 `FF02:0002`（`UsagePage 0xFF02` / `Usage 0x0002`）的输入报告 `0x09`，8 字节 |
| 电量帧 | `09 0A 05 32 00 …` → `byte3 = 0x32 = 50%`，`byte4 bit0` = 充电中 |
| 事件帧 | `09 0A 02 xx …` → 只当"状态变了"的信号，不含电量 |
| 节拍 | 约 48 秒一帧；鼠标休眠即停发，动一下鼠标就恢复 |
| 方向 | **只读**，全程 `ReadFile`，不发送任何命令 |

**为什么只能逆向**：系统自带的电量显示依赖设备声明标准 HID 电量字段，而这类固件不声明；
厂商软件能显示，是因为它知道私有协议的字节含义。除此之外没有第三条路。

**为什么强调只读**：同一个接收器上还有键盘集合和厂商配置通道，往配置通道写数据在部分型号上会改灯效、
改 DPI，甚至让固件把字符串碎片写进状态缓冲、顶掉电量帧。本项目一律不写。

## 五、适配其他型号

支持与否只取决于：**你的接收器有没有一个能读到电量的厂商 HID 集合**，与品牌无关。

三步走，详细步骤见 [`docs/ADAPTING.md`](docs/ADAPTING.md)：

1. `python probe.py --list` 看集合结构，`python probe.py --who 10` 晃鼠标确认归属；
2. `python probe.py --listen 90` 抓原始帧，对照厂商软件的电量找出那个字节；
3. 在 `src/tray_app.py` 的 `PROFILES` 里加一条档案（集合、长度、帧头、字段下标 + 充电位），
   跑 `python src/tray_app.py --selftest` 与 `--probe` 验证。

查询-应答型设备（发一条命令才回电量）也能接：`read.py` 里已有三份现成实现
（`3837:4245` 的 `55 ED/30 A5`、`3837:1016` 的 `0900`、CompX 的 `08 03/08 04`），照着搬进读取循环即可。

## 六、目录

```
.
├─ src/tray_app.py           托盘程序全部源码（ctypes 直调 Win32，无第三方库）
├─ docs/ADAPTING.md          适配其他型号的完整指南
├─ tools/make_icon.py        生成 assets/app.ico（复用同一套 GDI 绘制）
├─ assets/app.ico            exe 图标（16/24/32/48/64/128/256）
├─ assets/version_info.txt   exe 版本资源
├─ build.spec / build.bat    PyInstaller 配置与一键构建
├─ probe.py                  只读探针：枚举 / 监听 / 晃动定位 / 拔插对照 / feature dump
├─ read.py                   命令行读取器，内含四条协议实现（可当适配参考）
├─ hidshape.py               解析 HID 报告描述符，得出每个集合的报告 ID 与长度
├─ run.py / 诊断.bat          一键诊断，结果写 report.txt
└─ 读取.bat                   不装托盘版时的简易读取 + 电量卡片
```

运行时文件都在 `%LOCALAPPDATA%\MCHoseG3Battery\`：`app.log`（滚动日志）、`state.json`（上次读数）、
`welcomed`（首启提示标记）。

## 七、命令行参数

```bat
MCHoseG3Battery.exe                     :: 正常常驻
MCHoseG3Battery.exe --probe             :: 只打印命中的设备与档案，不进托盘
MCHoseG3Battery.exe --selftest          :: 合成帧验证解析逻辑
MCHoseG3Battery.exe --test-low 19       :: 弹一次 19% 的低电量通知（只测通知）
MCHoseG3Battery.exe --dump-icon a.bmp 85 32 :: 导出图标样张
MCHoseG3Battery.exe --exit-after 20     :: 20 秒后退出（自测用）
```

## 八、隐私

- **不联网**：源码里没有任何 socket / http 调用，exe 也不含网络库；
- **不采集**：不统计、不上报、不写任何用户信息；
- **只读设备**：不修改鼠标的 DPI、灯效、宏、固件；
- **本地文件**：只写 `%LOCALAPPDATA%\MCHoseG3Battery\`（日志、上次读数、首启标记），卸载时删掉该目录即可；
- **注册表**：只有开机自启会写 `HKCU\Software\Microsoft\Windows\CurrentVersion\Run`，且由你在设置里开关。

## 九、已知限制

- 鼠标闲置几十秒会休眠、停止上报，此时显示的是最后一次读数（动一下鼠标即刷新）；
- 别和厂商软件同时开，两边抢同一个应答槽会偶尔读不到；
- 插着充电线时多数型号不再上报电量，数字会停在最后一次的值；
- 电量是鼠标自己按电压估算的，本来就会跳变，适合判断"要不要充电"，不适合算电池衰减；
- 目前只内置一条协议档案，其他型号需按第五节自行添加。

## 十、许可

[MIT](LICENSE)。协议资料来自公开信息与对自有设备的观察，与任何厂商无关，也未包含厂商代码。
