"""MCHOSE G3 2.4G 电量托盘（单文件 exe，零第三方依赖）。

只用 ctypes 直调 Win32：
  setupapi / hid   —— 枚举 258A:0138 接收器并读取主动上报的电量包
  user32/shell32   —— 托盘图标、右键菜单、设置窗口
  gdi32            —— 把百分比画到图标上

设计要点：
  * 读取线程阻塞在 ReadFile 上，不轮询，空闲时 CPU 为 0；
  * 主线程阻塞在 GetMessage 上，同样不轮询；
  * 图标只在数值/状态变化时重绘，其余时间不做事；
  * 一小时定时器只做看门狗（重算工具提示、标记过期），不读设备。
"""
from __future__ import annotations

import ctypes
import json
import os
import sys
import threading
import time
from ctypes import wintypes as wt

APP_NAME = "MCHOSE G3 Battery"
MUTEX_NAME = r"Global\MCHoseG3BatteryTray"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE = "MCHoseG3BatteryTray"

# ---------------------------------------------------------------------------
# 协议档案
#
# 一个档案 = 一台（或一类）设备「主动上报电量」的取数规则。适配新型号时
# 通常只需要往 PROFILES 里加一条，下面的枚举、解析、图标、提醒代码都不用改。
# 字段说明见 docs/ADAPTING.md。
# ---------------------------------------------------------------------------
PROFILES = [
    {
        "id": "sinowealth-258a0138",
        "label": "迈从 G3",
        # 匹配：报告集合（UsagePage/Usage）+ 输入报告最小长度
        "usage_page": 0xFF02,
        "usage": 0x0002,
        "in_len_min": 8,
        # 同一集合可能被多个接收器共享，用下面三项排序挑最像的（不匹配也能用，只是分数低）
        "vid_pid": (0x258A, 0x0138),
        "vids": (0x258A, 0x5253),
        "hints": ("mchose", "迈从", "sino wealth", "wireless mouse"),
        # 解析：报文头 + 类型字节 + 字段下标
        "header": b"\x09\x0a",
        "kind_index": 2,
        "kind_level": 0x05,
        "kind_event": 0x02,
        "level_index": 3,
        "flag_index": 4,
        "charging_bit": 0x01,
    },
]

STALE_SECONDS = 3 * 3600          # 超过 3 小时没新包视为过期（变灰）
HOURLY_MS = 3600 * 1000
LOW_THRESHOLD = 20                # 低电量提醒阈值：低于该值才提醒

WM_APP = 0x8000
WM_TRAY = WM_APP + 1
WM_STATE = WM_APP + 2             # 读取线程 -> UI 线程：状态变了
WM_LOW = WM_APP + 3               # 读取线程 -> UI 线程：需要弹低电量提醒
ID_HOURLY = 1

MENU_REFRESH = 1001
MENU_SETTINGS = 1002
MENU_EXIT = 1003
MENU_ABOUT = 1004

ID_AUTOSTART = 2001
ID_INFO = 2002
ID_SAVE = 2003
ID_CANCEL = 2004

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)
setupapi = ctypes.WinDLL("setupapi", use_last_error=True)
hid = ctypes.WinDLL("hid", use_last_error=True)

LRESULT = ctypes.c_ssize_t
HWND = wt.HWND
HANDLE = wt.HANDLE
HICON = wt.HICON
HBITMAP = wt.HBITMAP
HGDIOBJ = wt.HGDIOBJ
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, HWND, wt.UINT, wt.WPARAM, wt.LPARAM)


# --------------------------------------------------------------------------
# 结构体
# --------------------------------------------------------------------------
class GUID(ctypes.Structure):
    _fields_ = [("Data1", wt.DWORD), ("Data2", wt.WORD), ("Data3", wt.WORD),
                ("Data4", ctypes.c_ubyte * 8)]


class WNDCLASSW(ctypes.Structure):
    _fields_ = [("style", wt.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int), ("hInstance", wt.HINSTANCE),
                ("hIcon", HICON), ("hCursor", HANDLE), ("hbrBackground", wt.HBRUSH),
                ("lpszMenuName", wt.LPCWSTR), ("lpszClassName", wt.LPCWSTR)]


class MSG(ctypes.Structure):
    _fields_ = [("hWnd", HWND), ("message", wt.UINT), ("wParam", wt.WPARAM),
                ("lParam", wt.LPARAM), ("time", wt.DWORD), ("pt", wt.POINT)]


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [("cbSize", wt.DWORD), ("hWnd", HWND), ("uID", wt.UINT), ("uFlags", wt.UINT),
                ("uCallbackMessage", wt.UINT), ("hIcon", HICON), ("szTip", wt.WCHAR * 128),
                ("dwState", wt.DWORD), ("dwStateMask", wt.DWORD), ("szInfo", wt.WCHAR * 256),
                ("uVersion", wt.UINT), ("szInfoTitle", wt.WCHAR * 64), ("dwInfoFlags", wt.DWORD),
                ("guidItem", GUID), ("hBalloonIcon", HICON)]


class ICONINFO(ctypes.Structure):
    _fields_ = [("fIcon", wt.BOOL), ("xHotspot", wt.DWORD), ("yHotspot", wt.DWORD),
                ("hbmMask", HBITMAP), ("hbmColor", HBITMAP)]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", wt.DWORD), ("biWidth", ctypes.c_long), ("biHeight", ctypes.c_long),
                ("biPlanes", wt.WORD), ("biBitCount", wt.WORD), ("biCompression", wt.DWORD),
                ("biSizeImage", wt.DWORD), ("biXPelsPerMeter", ctypes.c_long),
                ("biYPelsPerMeter", ctypes.c_long), ("biClrUsed", wt.DWORD),
                ("biClrImportant", wt.DWORD)]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", wt.DWORD * 3)]


class SP_DEVICE_INTERFACE_DATA(ctypes.Structure):
    _fields_ = [("cbSize", wt.DWORD), ("InterfaceClassGuid", GUID),
                ("Flags", wt.DWORD), ("Reserved", ctypes.c_void_p)]


class SP_DEVICE_INTERFACE_DETAIL_DATA_W(ctypes.Structure):
    _fields_ = [("cbSize", wt.DWORD), ("DevicePath", wt.WCHAR * 1)]


class HIDD_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("Size", wt.DWORD), ("VendorID", wt.WORD), ("ProductID", wt.WORD),
                ("VersionNumber", wt.WORD)]


class HIDP_CAPS(ctypes.Structure):
    _fields_ = [("Usage", wt.USHORT), ("UsagePage", wt.USHORT),
                ("InputReportByteLength", wt.USHORT), ("OutputReportByteLength", wt.USHORT),
                ("FeatureReportByteLength", wt.USHORT), ("Reserved", wt.USHORT * 17),
                ("NumberLinkCollectionNodes", wt.USHORT), ("NumberInputButtonCaps", wt.USHORT),
                ("NumberInputValueCaps", wt.USHORT), ("NumberInputDataIndices", wt.USHORT),
                ("NumberOutputButtonCaps", wt.USHORT), ("NumberOutputValueCaps", wt.USHORT),
                ("NumberOutputDataIndices", wt.USHORT), ("NumberFeatureButtonCaps", wt.USHORT),
                ("NumberFeatureValueCaps", wt.USHORT), ("NumberFeatureDataIndices", wt.USHORT)]


# --------------------------------------------------------------------------
# 函数签名（64 位下必须显式声明，否则句柄会被截断）
# --------------------------------------------------------------------------
kernel32.GetModuleHandleW.restype = wt.HMODULE
kernel32.GetModuleHandleW.argtypes = [wt.LPCWSTR]
kernel32.CreateMutexW.restype = HANDLE
kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wt.BOOL, wt.LPCWSTR]
kernel32.CloseHandle.argtypes = [HANDLE]
kernel32.CreateFileW.restype = HANDLE
kernel32.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.c_void_p,
                                 wt.DWORD, wt.DWORD, HANDLE]
kernel32.ReadFile.argtypes = [HANDLE, ctypes.c_void_p, wt.DWORD,
                              ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
kernel32.ReadFile.restype = wt.BOOL

user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
user32.CreateWindowExW.restype = HWND
user32.CreateWindowExW.argtypes = [wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD, ctypes.c_int,
                                   ctypes.c_int, ctypes.c_int, ctypes.c_int, HWND, HANDLE,
                                   wt.HINSTANCE, ctypes.c_void_p]
user32.DefWindowProcW.restype = LRESULT
user32.DefWindowProcW.argtypes = [HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
user32.GetMessageW.argtypes = [ctypes.POINTER(MSG), HWND, wt.UINT, wt.UINT]
user32.DispatchMessageW.argtypes = [ctypes.POINTER(MSG)]
user32.TranslateMessage.argtypes = [ctypes.POINTER(MSG)]
user32.PostMessageW.argtypes = [HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
user32.SendMessageW.restype = LRESULT
user32.SendMessageW.argtypes = [HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
user32.DestroyWindow.argtypes = [HWND]
user32.IsWindow.argtypes = [HWND]
user32.CreatePopupMenu.restype = HANDLE
user32.AppendMenuW.argtypes = [HANDLE, wt.UINT, ctypes.c_size_t, wt.LPCWSTR]
user32.TrackPopupMenu.argtypes = [HANDLE, wt.UINT, ctypes.c_int, ctypes.c_int,
                                  ctypes.c_int, HWND, ctypes.c_void_p]
user32.DestroyMenu.argtypes = [HANDLE]
user32.SetForegroundWindow.argtypes = [HWND]
user32.GetCursorPos.argtypes = [ctypes.POINTER(wt.POINT)]
user32.SetTimer.argtypes = [HWND, ctypes.c_size_t, wt.UINT, ctypes.c_void_p]
user32.KillTimer.argtypes = [HWND, ctypes.c_size_t]
user32.GetSystemMetrics.argtypes = [ctypes.c_int]
user32.GetDC.restype = wt.HDC
user32.GetDC.argtypes = [HWND]
user32.ReleaseDC.argtypes = [HWND, wt.HDC]
user32.FillRect.argtypes = [wt.HDC, ctypes.POINTER(wt.RECT), wt.HBRUSH]
user32.DrawTextW.argtypes = [wt.HDC, wt.LPCWSTR, ctypes.c_int, ctypes.POINTER(wt.RECT), wt.UINT]
user32.PostQuitMessage.argtypes = [ctypes.c_int]
user32.ShowWindow.argtypes = [HWND, ctypes.c_int]
user32.GetDlgItem.restype = HWND
user32.GetDlgItem.argtypes = [HWND, ctypes.c_int]
user32.MessageBoxW.argtypes = [HWND, wt.LPCWSTR, wt.LPCWSTR, wt.UINT]
user32.LoadCursorW.restype = HANDLE
user32.LoadCursorW.argtypes = [wt.HINSTANCE, ctypes.c_void_p]
user32.TrackPopupMenu.restype = ctypes.c_int

gdi32.GetStockObject.restype = HGDIOBJ
gdi32.GetStockObject.argtypes = [ctypes.c_int]

shell32.Shell_NotifyIconW.argtypes = [wt.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]

gdi32.CreateCompatibleDC.restype = wt.HDC
gdi32.CreateCompatibleDC.argtypes = [wt.HDC]
gdi32.CreateDIBSection.restype = HBITMAP
gdi32.CreateDIBSection.argtypes = [wt.HDC, ctypes.POINTER(BITMAPINFO), wt.UINT,
                                   ctypes.POINTER(ctypes.c_void_p), HANDLE, wt.DWORD]
gdi32.SelectObject.restype = HGDIOBJ
gdi32.SelectObject.argtypes = [wt.HDC, HGDIOBJ]
gdi32.DeleteObject.argtypes = [HGDIOBJ]
gdi32.DeleteDC.argtypes = [wt.HDC]
gdi32.CreateSolidBrush.restype = wt.HBRUSH
gdi32.CreateSolidBrush.argtypes = [wt.DWORD]
gdi32.CreatePen.restype = HGDIOBJ
gdi32.CreatePen.argtypes = [ctypes.c_int, ctypes.c_int, wt.DWORD]
gdi32.CreateFontW.restype = HGDIOBJ
gdi32.CreateFontW.argtypes = [ctypes.c_int] * 5 + [wt.DWORD] * 8 + [wt.LPCWSTR]
gdi32.SetBkMode.argtypes = [wt.HDC, ctypes.c_int]
gdi32.SetTextColor.argtypes = [wt.HDC, wt.DWORD]
gdi32.RoundRect.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                            ctypes.c_int, ctypes.c_int, ctypes.c_int]
gdi32.GetTextExtentPoint32W.argtypes = [wt.HDC, wt.LPCWSTR, ctypes.c_int,
                                        ctypes.POINTER(wt.SIZE)]
gdi32.CreateBitmap.restype = HBITMAP
gdi32.CreateBitmap.argtypes = [ctypes.c_int, ctypes.c_int, wt.UINT, wt.UINT, ctypes.c_void_p]
user32.CreateIconIndirect.argtypes = [ctypes.POINTER(ICONINFO)]
user32.CreateIconIndirect.restype = HICON
user32.DestroyIcon.argtypes = [HICON]

setupapi.SetupDiGetClassDevsW.restype = HANDLE
setupapi.SetupDiGetClassDevsW.argtypes = [ctypes.POINTER(GUID), wt.LPCWSTR, HWND, wt.DWORD]
setupapi.SetupDiEnumDeviceInterfaces.argtypes = [HANDLE, ctypes.c_void_p,
                                                 ctypes.POINTER(GUID), wt.DWORD,
                                                 ctypes.POINTER(SP_DEVICE_INTERFACE_DATA)]
setupapi.SetupDiGetDeviceInterfaceDetailW.argtypes = [HANDLE, ctypes.POINTER(SP_DEVICE_INTERFACE_DATA),
                                                      ctypes.c_void_p, wt.DWORD,
                                                      ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
setupapi.SetupDiDestroyDeviceInfoList.argtypes = [HANDLE]

hid.HidD_GetAttributes.argtypes = [HANDLE, ctypes.POINTER(HIDD_ATTRIBUTES)]
hid.HidD_GetPreparsedData.argtypes = [HANDLE, ctypes.POINTER(ctypes.c_void_p)]
hid.HidD_FreePreparsedData.argtypes = [ctypes.c_void_p]
hid.HidP_GetCaps.argtypes = [ctypes.c_void_p, ctypes.POINTER(HIDP_CAPS)]
hid.HidD_GetProductString.argtypes = [HANDLE, ctypes.c_void_p, wt.ULONG]
hid.HidD_GetManufacturerString.argtypes = [HANDLE, ctypes.c_void_p, wt.ULONG]

DIGCF_PRESENT = 0x02
DIGCF_DEVICEINTERFACE = 0x10
GENERIC_READ = 0x80000000
FILE_SHARE_READ = 0x01
FILE_SHARE_WRITE = 0x02
OPEN_EXISTING = 3
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

NIF_MESSAGE, NIF_ICON, NIF_TIP, NIM_ADD, NIM_MODIFY, NIM_DELETE = 0x1, 0x2, 0x4, 0, 1, 2
NIF_INFO = 0x10
NIIF_INFO, NIIF_WARNING = 0x1, 0x2
WM_DESTROY, WM_COMMAND, WM_TIMER, WM_CLOSE, WM_CREATE = 0x2, 0x111, 0x113, 0x10, 0x1
WM_RBUTTONUP, WM_CONTEXTMENU, WM_LBUTTONUP = 0x205, 0x7B, 0x202
DT_CENTER, DT_VCENTER, DT_SINGLELINE, DT_NOPREFIX = 0x1, 0x4, 0x20, 0x200
PS_NULL = 8
SM_CXSMICON, SM_CYSMICON = 49, 50
MF_STRING, MF_SEPARATOR = 0x0, 0x800
TPM_RIGHTBUTTON, TPM_BOTTOMALIGN, TPM_LEFTALIGN, TPM_RETURNCMD = 0x2, 0x20, 0x0, 0x100
WS_OVERLAPPED, WS_CAPTION, WS_SYSMENU, WS_VISIBLE, WS_CHILD = 0x0, 0xC00000, 0x80000, 0x10000000, 0x40000000
BS_AUTOCHECKBOX, BS_PUSHBUTTON, BS_DEFPUSHBUTTON = 0x3, 0x0, 0x1
WM_SETFONT, DEFAULT_GUI_FONT = 0x30, 17
BM_GETCHECK, BST_CHECKED = 0xF0, 1
SW_SHOW, SW_HIDE = 5, 0


def _rgb(r: int, g: int, b: int) -> int:
    return r | (g << 8) | (b << 16)


# 配色（深底白字，托盘里最清楚）
COLOR_OK = _rgb(0x16, 0xA3, 0x4A)      # >= 60
COLOR_MID = _rgb(0xF5, 0x9E, 0x0B)     # 20 - 59
COLOR_LOW = _rgb(0xDC, 0x26, 0x26)     # < 20
COLOR_NONE = _rgb(0x6B, 0x72, 0x80)    # 未读到
COLOR_STALE = _rgb(0x9C, 0xA3, 0xAF)   # 过期


def app_dir() -> str:
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def data_dir() -> str:
    base = os.path.join(os.environ.get("LOCALAPPDATA", app_dir()), "MCHoseG3Battery")
    try:
        os.makedirs(base, exist_ok=True)
    except OSError:
        base = app_dir()
    return base


LOG_PATH = os.path.join(data_dir(), "app.log")
STATE_PATH = os.path.join(data_dir(), "state.json")


def log(msg: str) -> None:
    try:
        if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > 256 * 1024:
            os.replace(LOG_PATH, LOG_PATH + ".1")
        with open(LOG_PATH, "a", encoding="utf-8") as fh:
            fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {msg}\n")
    except OSError:
        pass


# --------------------------------------------------------------------------
# HID 枚举与读取
# --------------------------------------------------------------------------
HID_GUID = GUID(0x4D1E55B2, 0xF16F, 0x11CF, (ctypes.c_ubyte * 8)(0x88, 0xCB, 0x00, 0x11, 0x11, 0x00, 0x00, 0x30))


def _open(path: str, access: int) -> int:
    h = kernel32.CreateFileW(path, access, FILE_SHARE_READ | FILE_SHARE_WRITE,
                             None, OPEN_EXISTING, 0, None)
    return 0 if h == INVALID_HANDLE_VALUE else h


def _caps(h) -> tuple[int, int, int, int]:
    pre = ctypes.c_void_p()
    if not hid.HidD_GetPreparsedData(h, ctypes.byref(pre)):
        return 0, 0, 0, 0
    try:
        caps = HIDP_CAPS()
        if not hid.HidP_GetCaps(pre, ctypes.byref(caps)):
            return 0, 0, 0, 0
        return caps.UsagePage, caps.Usage, caps.InputReportByteLength, caps.FeatureReportByteLength
    finally:
        hid.HidD_FreePreparsedData(pre)


def _attr(h) -> tuple[int, int]:
    a = HIDD_ATTRIBUTES()
    a.Size = ctypes.sizeof(HIDD_ATTRIBUTES)
    if not hid.HidD_GetAttributes(h, ctypes.byref(a)):
        return 0, 0
    return a.VendorID, a.ProductID


def _product(h) -> str:
    buf = ctypes.create_unicode_buffer(128)
    try:
        if hid.HidD_GetProductString(h, buf, ctypes.sizeof(buf)):
            return buf.value
    except OSError:
        pass
    return ""


def enumerate_hid():
    """返回 [(path, vid, pid, product)]，只读查询，不打开读句柄。"""
    out = []
    devs = setupapi.SetupDiGetClassDevsW(ctypes.byref(HID_GUID), None, None,
                                         DIGCF_PRESENT | DIGCF_DEVICEINTERFACE)
    if devs == INVALID_HANDLE_VALUE:
        return out
    try:
        idx = 0
        while True:
            did = SP_DEVICE_INTERFACE_DATA()
            did.cbSize = ctypes.sizeof(SP_DEVICE_INTERFACE_DATA)
            if not setupapi.SetupDiEnumDeviceInterfaces(devs, None, ctypes.byref(HID_GUID), idx,
                                                        ctypes.byref(did)):
                break
            idx += 1
            need = wt.DWORD()
            setupapi.SetupDiGetDeviceInterfaceDetailW(devs, ctypes.byref(did), None, 0,
                                                      ctypes.byref(need), None)
            if need.value < 8:
                continue
            buf = ctypes.create_string_buffer(need.value)
            ctypes.cast(buf, ctypes.POINTER(wt.DWORD))[0] = 8 if ctypes.sizeof(
                ctypes.c_void_p) == 8 else 6
            if not setupapi.SetupDiGetDeviceInterfaceDetailW(devs, ctypes.byref(did), buf,
                                                             need.value, ctypes.byref(need), None):
                continue
            path = ctypes.wstring_at(ctypes.addressof(buf)
                                     + SP_DEVICE_INTERFACE_DETAIL_DATA_W.DevicePath.offset)
            h = _open(path, 0)
            if not h:
                continue
            try:
                vid, pid = _attr(h)
                out.append((path, vid, pid, _product(h), _caps(h)))
            finally:
                kernel32.CloseHandle(h)
    finally:
        setupapi.SetupDiDestroyDeviceInfoList(devs)
    return out


def find_target():
    """按 PROFILES 逐个比对，返回得分最高的 (score, path, vid, pid, product, in_len, profile)。"""
    best = None
    for path, vid, pid, product, caps in enumerate_hid():
        page, usage, in_len, _feat = caps
        for profile in PROFILES:
            if (page, usage) != (profile["usage_page"], profile["usage"]):
                continue
            if in_len < profile["in_len_min"]:
                continue
            name = (product or "").lower()
            score = 0
            if (vid, pid) == profile["vid_pid"]:
                score = 3
            elif vid in profile["vids"]:
                score = 2
            elif any(hint in name for hint in profile["hints"]):
                score = 1
            if score and (best is None or score > best[0]):
                best = (score, path, vid, pid, product, in_len, profile)
    return best


def parse_kind(profile, frame):
    """校验报文前缀，返回类型字节；不匹配返回 None。"""
    header = profile["header"]
    if header and not frame.startswith(header):
        return None
    idx = profile["kind_index"]
    return frame[idx] if len(frame) > idx else None


def parse_level(profile, frame):
    """按档案解析电量帧，返回 (百分比, 充电中)；字段非法返回 None。"""
    idx = profile["level_index"]
    if len(frame) <= idx:
        return None
    pct = frame[idx]
    if not 0 <= pct <= 100:
        return None
    charging = False
    flag = profile["flag_index"]
    if flag is not None and len(frame) > flag:
        charging = bool(frame[flag] & profile["charging_bit"])
    return pct, charging


# --------------------------------------------------------------------------
# 状态
# --------------------------------------------------------------------------
class State:
    def __init__(self):
        self.pct = None
        self.charging = False
        self.stamp = 0.0
        self.device = ""
        self.label = "鼠标"        # 当前命中的协议档案名称
        self.status = "init"     # init | waiting | ok | no_device | stale
        self.lock = threading.Lock()

    def set(self, **kw):
        with self.lock:
            for k, v in kw.items():
                setattr(self, k, v)

    def snapshot(self):
        with self.lock:
            return (self.pct, self.charging, self.stamp, self.device, self.status)


STATE = State()
STOP = threading.Event()
UI_HWND = [None]
HICON_CURRENT = [None]
ICON_KEY = [(None, None, None, None)]
SETTINGS_HWND = [None]


# --------------------------------------------------------------------------
# GDI 绘制图标
# --------------------------------------------------------------------------
def _paint(mem, size: int, text: str, bg: int) -> None:
    """在给定 HDC 上画出「圆角底板 + 居中文字」。"""
    key = _rgb(255, 0, 255)
    rect = wt.RECT(0, 0, size, size)
    keybrush = gdi32.CreateSolidBrush(key)
    user32.FillRect(mem, ctypes.byref(rect), keybrush)
    gdi32.DeleteObject(keybrush)

    pad = 1 if size >= 24 else 0
    brush = gdi32.CreateSolidBrush(bg)
    pen = gdi32.CreatePen(PS_NULL, 0, 0)
    old_pen = gdi32.SelectObject(mem, pen)
    old_brush = gdi32.SelectObject(mem, brush)
    radius = max(3, size // 4)
    gdi32.RoundRect(mem, pad, pad, size - pad, size - pad, radius, radius)
    gdi32.SelectObject(mem, old_brush)
    gdi32.SelectObject(mem, old_pen)
    gdi32.DeleteObject(brush)
    gdi32.DeleteObject(pen)

    gdi32.SetBkMode(mem, 1)                    # TRANSPARENT
    gdi32.SetTextColor(mem, _rgb(255, 255, 255))
    height = max(6, int(size * (0.74 if size <= 20 else 0.82)))
    font = None
    old_font = None
    while height > 5:
        font = gdi32.CreateFontW(-height, 0, 0, 0, 700, 0, 0, 0, 1, 4, 0, 4, 0, "Segoe UI")
        old_font = gdi32.SelectObject(mem, font)
        sz = wt.SIZE()
        gdi32.GetTextExtentPoint32W(mem, text, len(text), ctypes.byref(sz))
        if sz.cx <= size - 2 or height <= 6:
            break
        gdi32.SelectObject(mem, old_font)
        gdi32.DeleteObject(font)
        font, old_font = None, None
        height -= 1
    if font is None:
        font = gdi32.CreateFontW(-6, 0, 0, 0, 700, 0, 0, 0, 1, 4, 0, 4, 0, "Segoe UI")
        old_font = gdi32.SelectObject(mem, font)

    tr = wt.RECT(0, 0, size, size)
    user32.DrawTextW(mem, text, len(text), ctypes.byref(tr),
                     DT_CENTER | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX)
    gdi32.SelectObject(mem, old_font)
    gdi32.DeleteObject(font)


def render_icon(text: str, bg: int, size: int) -> int:
    """把文本画在圆角底板上，返回 HICON（调用方负责 DestroyIcon）。"""
    screen = user32.GetDC(None)
    mem = gdi32.CreateCompatibleDC(screen)
    bmi = BITMAPINFO()
    bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    bmi.bmiHeader.biWidth = size
    bmi.bmiHeader.biHeight = -size            # 负值 = 自上而下
    bmi.bmiHeader.biPlanes = 1
    bmi.bmiHeader.biBitCount = 32
    bmi.bmiHeader.biCompression = 0

    bits = ctypes.c_void_p()
    hbm = gdi32.CreateDIBSection(mem, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
    old = gdi32.SelectObject(mem, hbm)

    _paint(mem, size, text, bg)

    # GDI 不写 alpha：用洋红做透明色键
    raw = ctypes.string_at(bits, size * size * 4)
    data = bytearray(raw)
    for i in range(0, len(data), 4):
        if data[i] == 0xFF and data[i + 1] == 0x00 and data[i + 2] == 0xFF:
            data[i + 3] = 0
        else:
            data[i + 3] = 0xFF
    ctypes.memmove(bits, bytes(data), len(data))

    gdi32.SelectObject(mem, old)
    mask = gdi32.CreateBitmap(size, size, 1, 1, None)
    info = ICONINFO()
    info.fIcon = True
    info.hbmColor = hbm
    info.hbmMask = mask
    icon = user32.CreateIconIndirect(ctypes.byref(info))
    gdi32.DeleteObject(mask)
    gdi32.DeleteObject(hbm)
    gdi32.DeleteDC(mem)
    user32.ReleaseDC(None, screen)
    return icon


def icon_spec():
    pct, charging, stamp, device, status = STATE.snapshot()
    size = user32.GetSystemMetrics(SM_CXSMICON) or 16
    stale = pct is not None and (time.time() - stamp) > STALE_SECONDS
    if pct is None:
        text = "--" if status in ("init", "no_device") else "?"
        bg = COLOR_NONE
    else:
        text = str(pct)
        if stale:
            bg = COLOR_STALE
        elif pct < 20:
            bg = COLOR_LOW
        elif pct < 60:
            bg = COLOR_MID
        else:
            bg = COLOR_OK
    return text, bg, size, stale


def tooltip_text():
    pct, charging, stamp, device, status = STATE.snapshot()
    if pct is None:
        if status == "no_device":
            return "未检测到 2.4G 接收器（258A:0138）"
        if status == "waiting":
            return "已找到接收器，等待鼠标上报（动一下鼠标）"
        return "正在初始化…"
    when = time.strftime("%H:%M", time.localtime(stamp))
    tail = "充电中" if charging else "放电"
    label = STATE.label or "鼠标"
    text = f"{label} · {pct}% {tail} · {when}"
    if (time.time() - stamp) > STALE_SECONDS:
        text += "（读数已过期）"
    return text


def update_tray():
    hwnd = UI_HWND[0]
    if not hwnd:
        return
    text, bg, size, _stale = icon_spec()
    key = (text, bg, size, STATE.snapshot()[4])
    if key != ICON_KEY[0]:
        icon = render_icon(text, bg, size)
        if icon:
            nid = NOTIFYICONDATAW()
            nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
            nid.hWnd = hwnd
            nid.uID = 1
            nid.uFlags = NIF_ICON
            nid.hIcon = icon
            shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid))
            if HICON_CURRENT[0]:
                user32.DestroyIcon(HICON_CURRENT[0])
            HICON_CURRENT[0] = icon
        ICON_KEY[0] = key
    nid = NOTIFYICONDATAW()
    nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
    nid.hWnd = hwnd
    nid.uID = 1
    nid.uFlags = NIF_TIP
    nid.szTip = tooltip_text()[:127]
    shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid))


# --------------------------------------------------------------------------
# 低电量提醒
# --------------------------------------------------------------------------
LOW_LOCK = threading.Lock()
LOW_WARNED = [False]              # 已经提醒过、尚未回到阈值以上


def notify_low_battery(pct: int, charging: bool = False) -> bool:
    """用 Windows 系统通知（任务栏右下角）提示充电；失败只记日志。"""
    hwnd = UI_HWND[0]
    if not hwnd:
        return False
    nid = NOTIFYICONDATAW()
    nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
    nid.hWnd = hwnd
    nid.uID = 1
    nid.uFlags = NIF_INFO
    nid.szInfoTitle = "鼠标电量不足"
    if charging:
        nid.szInfo = f"当前电量仅 {pct}%，已检测到正在充电，请保持充电至充满。"
    else:
        nid.szInfo = f"当前电量仅 {pct}%，请及时为鼠标充电。"
    nid.dwInfoFlags = NIIF_WARNING
    try:
        ok = bool(shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid)))
    except OSError:
        ok = False
    log(f"低电量提醒 {pct}%（充电={charging}）：{'已弹出' if ok else '弹出失败'}")
    return ok


def check_low_battery(pct: int, charging: bool) -> None:
    """边沿触发：跌破 20% 只提醒一次，回到 20% 及以上才重新武装。"""
    with LOW_LOCK:
        if pct >= LOW_THRESHOLD:
            if LOW_WARNED[0]:
                LOW_WARNED[0] = False
                log(f"电量回到 {pct}%，低电量提醒已复位")
            return
        if LOW_WARNED[0]:
            return
        LOW_WARNED[0] = True
    hwnd = UI_HWND[0]
    if hwnd:
        user32.PostMessageW(hwnd, WM_LOW, pct, 1 if charging else 0)


# --------------------------------------------------------------------------
# 后台读取线程
# --------------------------------------------------------------------------
def reader_loop():
    while not STOP.is_set():
        target = find_target()
        if not target:
            STATE.set(status="no_device", device="")
            log("未找到目标接收器，10 秒后重试")
            _notify_ui()
            STOP.wait(10)
            continue

        _score, path, vid, pid, product, in_len, profile = target
        STATE.set(device=product or f"{vid:04X}:{pid:04X}", label=profile["label"])
        h = _open(path, GENERIC_READ)
        if not h:
            log(f"打开读通道失败 {path}")
            STATE.set(status="waiting")
            _notify_ui()
            STOP.wait(10)
            continue

        STATE.set(status="waiting")
        _notify_ui()
        log(f"开始监听 {product!r} {vid:04X}:{pid:04X} 报告长度 {in_len} 档案 {profile['id']}")
        buf = ctypes.create_string_buffer(in_len)
        read = wt.DWORD()
        try:
            while not STOP.is_set():
                ok = kernel32.ReadFile(h, buf, in_len, ctypes.byref(read), None)
                if not ok or read.value == 0:
                    break
                frame = bytes(buf.raw[:read.value])
                kind = parse_kind(profile, frame)
                if kind is None:
                    continue
                if kind == profile["kind_level"]:
                    parsed = parse_level(profile, frame)
                    if parsed is None:
                        log(f"丢弃非法电量帧：{frame.hex(' ')}")
                        continue
                    pct, charging = parsed
                    changed = (pct, charging) != (STATE.pct, STATE.charging)
                    STATE.set(pct=pct, charging=charging,
                              stamp=time.time(), status="ok")
                    log(f"电量 {pct}% 充电={charging}")
                    if changed:
                        save_state()
                    check_low_battery(pct, charging)
                    _notify_ui()
                elif kind == profile["kind_event"]:
                    log(f"设备事件 {frame.hex(' ')}")
        except OSError:
            pass
        finally:
            kernel32.CloseHandle(h)
        if STOP.is_set():
            break
        log("读通道中断（接收器拔出或系统休眠），3 秒后重连")
        STATE.set(status="waiting")
        _notify_ui()
        STOP.wait(3)


def _notify_ui():
    hwnd = UI_HWND[0]
    if hwnd:
        user32.PostMessageW(hwnd, WM_STATE, 0, 0)


def save_state():
    pct, charging, stamp, device, _status = STATE.snapshot()
    if pct is None:
        return
    try:
        with open(STATE_PATH, "w", encoding="utf-8") as fh:
            json.dump({"pct": pct, "charging": charging, "at": stamp, "device": device}, fh)
    except OSError:
        pass


def load_state():
    """优先用自己的 state.json；没有就兼容同目录下 read.py 留下的 last_battery.json。"""
    for path in (STATE_PATH, os.path.join(app_dir(), "last_battery.json")):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            continue
        pct = data.get("pct", data.get("level"))
        if not isinstance(pct, int) or not 0 <= pct <= 100:
            continue
        stamp = data.get("at", 0)
        if isinstance(stamp, str):
            try:
                stamp = time.mktime(time.strptime(stamp, "%Y-%m-%d %H:%M:%S"))
            except ValueError:
                stamp = 0.0
        STATE.set(pct=pct, charging=bool(data.get("charging")),
                  stamp=float(stamp), device=data.get("device", ""), status="ok")
        return


# --------------------------------------------------------------------------
# 开机自启动
# --------------------------------------------------------------------------
def exe_command() -> str:
    if getattr(sys, "frozen", False):
        return f'"{os.path.abspath(sys.executable)}"'
    script = os.path.abspath(__file__)
    return f'"{sys.executable}" "{script}"'


def autostart_enabled() -> bool:
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            value, _ = winreg.QueryValueEx(key, RUN_VALUE)
            return bool(value)
    except OSError:
        return False


def set_autostart(enable: bool) -> bool:
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
            if enable:
                winreg.SetValueEx(key, RUN_VALUE, 0, winreg.REG_SZ, exe_command())
            else:
                try:
                    winreg.DeleteValue(key, RUN_VALUE)
                except FileNotFoundError:
                    pass
        log(f"开机自启动 -> {enable}")
        return True
    except OSError as exc:
        log(f"写注册表失败 {exc}")
        return False


# --------------------------------------------------------------------------
# 窗口
# --------------------------------------------------------------------------
def show_menu(hwnd):
    menu = user32.CreatePopupMenu()
    user32.AppendMenuW(menu, MF_STRING, MENU_REFRESH, "立即刷新")
    user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
    user32.AppendMenuW(menu, MF_STRING, MENU_SETTINGS, "设置…")
    user32.AppendMenuW(menu, MF_STRING, MENU_ABOUT, "关于")
    user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
    user32.AppendMenuW(menu, MF_STRING, MENU_EXIT, "退出")
    pt = wt.POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    user32.SetForegroundWindow(hwnd)
    cmd = user32.TrackPopupMenu(menu, TPM_RIGHTBUTTON | TPM_BOTTOMALIGN | TPM_LEFTALIGN
                                | TPM_RETURNCMD, pt.x, pt.y, 0, hwnd, None)
    user32.PostMessageW(hwnd, 0, 0, 0)
    user32.DestroyMenu(menu)
    return cmd


def on_menu(cmd):
    if cmd == MENU_EXIT:
        shutdown()
    elif cmd == MENU_SETTINGS:
        open_settings()
    elif cmd == MENU_REFRESH:
        update_tray()
        _notify_ui()
    elif cmd == MENU_ABOUT:
        pct, charging, stamp, device, _s = STATE.snapshot()
        body = f"设备：{device or '未检测到'}\n读数：{'--' if pct is None else str(pct) + '%'}"
        user32.MessageBoxW(UI_HWND[0], body, "关于", 0x40)


def settings_proc(hwnd, msg, wparam, lparam):
    if msg == WM_CREATE:
        hinst = kernel32.GetModuleHandleW(None)
        font = gdi32.GetStockObject(DEFAULT_GUI_FONT)

        def child(cls, text, style, x, y, w, h, cid):
            ctrl = user32.CreateWindowExW(0, cls, text, WS_CHILD | WS_VISIBLE | style,
                                          x, y, w, h, hwnd, cid, hinst, None)
            user32.SendMessageW(ctrl, WM_SETFONT, font, 1)
            return ctrl

        ctrl = child("BUTTON", "开机自动启动（登录后自动运行）", BS_AUTOCHECKBOX, 20, 20, 330, 26, ID_AUTOSTART)
        if autostart_enabled():
            user32.SendMessageW(ctrl, BM_SETCHECK, BST_CHECKED, 0)
        pct, charging, stamp, device, status = STATE.snapshot()
        info = f"设备：{device or '未检测到接收器'}\n"
        if pct is None:
            info += "电量：暂无读数"
        else:
            info += f"电量：{pct}%  {'充电中' if charging else '放电'}\n"
            info += f"更新：{time.strftime('%H:%M:%S', time.localtime(stamp))}"
        child("STATIC", info, 0, 20, 54, 340, 60, ID_INFO)
        child("BUTTON", "保存", BS_DEFPUSHBUTTON, 210, 130, 70, 28, ID_SAVE)
        child("BUTTON", "取消", BS_PUSHBUTTON, 290, 130, 70, 28, ID_CANCEL)
        return 0

    if msg == WM_COMMAND:
        cid = wparam & 0xFFFF
        if cid == ID_SAVE:
            checked = user32.SendMessageW(user32.GetDlgItem(hwnd, ID_AUTOSTART), BM_GETCHECK, 0, 0)
            set_autostart(checked == BST_CHECKED)
            user32.DestroyWindow(hwnd)
            SETTINGS_HWND[0] = None
            return 0
        if cid == ID_CANCEL:
            user32.DestroyWindow(hwnd)
            SETTINGS_HWND[0] = None
            return 0

    if msg == WM_CLOSE:
        user32.DestroyWindow(hwnd)
        SETTINGS_HWND[0] = None
        return 0
    return user32.DefWindowProcW(hwnd, msg, wparam, lparam)


SETTINGS_PROC = WNDPROC(settings_proc)


def open_settings():
    if SETTINGS_HWND[0] and user32.IsWindow(SETTINGS_HWND[0]):
        user32.SetForegroundWindow(SETTINGS_HWND[0])
        return
    hinst = kernel32.GetModuleHandleW(None)
    wc = WNDCLASSW()
    wc.lpfnWndProc = SETTINGS_PROC
    wc.hInstance = hinst
    wc.lpszClassName = "MCHoseG3Settings"
    wc.hbrBackground = 16 + 1          # COLOR_BTNFACE + 1
    wc.hCursor = user32.LoadCursorW(None, 32512)      # IDC_ARROW
    user32.RegisterClassW(ctypes.byref(wc))
    w = 400
    h = 210
    sw = user32.GetSystemMetrics(0)
    sh = user32.GetSystemMetrics(1)
    x = (sw - w) // 2
    y = (sh - h) // 2
    hwnd = user32.CreateWindowExW(0, "MCHoseG3Settings", APP_NAME + " 设置",
                                  WS_OVERLAPPED | WS_CAPTION | WS_SYSMENU,
                                  x, y, w, h, None, None, hinst, None)
    if not hwnd:
        log("设置窗口创建失败")
        return
    SETTINGS_HWND[0] = hwnd
    user32.ShowWindow(hwnd, SW_SHOW)


def promote_tray_icon():
    """尽量把我们自己的托盘项设为“始终显示”，减少被折叠进 ^ 里的情况。"""
    try:
        import winreg
        exe = os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__)
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Control Panel\NotifyIconSettings", 0,
                            winreg.KEY_READ | winreg.KEY_WRITE) as root:
            idx = 0
            while True:
                try:
                    name = winreg.EnumKey(root, idx)
                except OSError:
                    break
                idx += 1
                try:
                    with winreg.OpenKey(root, name, 0, winreg.KEY_READ | winreg.KEY_WRITE) as sub:
                        path, _ = winreg.QueryValueEx(sub, "ExecutablePath")
                        if os.path.normcase(path) == os.path.normcase(exe):
                            winreg.SetValueEx(sub, "IsPromoted", 0, winreg.REG_DWORD, 1)
                            log("已把托盘项标记为常显")
                            return True
                except OSError:
                    continue
    except OSError:
        pass
    return False


def show_first_run_tip(hwnd):
    """首次运行提示：图标默认可能在 ^ 折叠区里，引导用户拖出来。"""
    marker = os.path.join(data_dir(), "welcomed")
    if os.path.exists(marker):
        return
    nid = NOTIFYICONDATAW()
    nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
    nid.hWnd = hwnd
    nid.uID = 1
    nid.uFlags = NIF_INFO
    nid.szInfoTitle = "迈从 G3 电量"
    nid.szInfo = "已启动。若托盘里看不到数字图标，点任务栏的 ^ 把它拖出来。"
    nid.dwInfoFlags = NIIF_INFO
    shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid))
    try:
        open(marker, "w").close()
    except OSError:
        pass


def tray_rect(hwnd):
    """查托盘项的实际位置；拿不到说明图标还在 ^ 折叠区里。"""
    class NOTIFYICONIDENTIFIER(ctypes.Structure):
        _fields_ = [("cbSize", wt.DWORD), ("hWnd", HWND), ("uID", wt.UINT), ("guidItem", GUID)]

    nid = NOTIFYICONIDENTIFIER()
    nid.cbSize = ctypes.sizeof(NOTIFYICONIDENTIFIER)
    nid.hWnd = hwnd
    nid.uID = 1
    rc = wt.RECT()
    try:
        shell32.Shell_NotifyIconGetRect.argtypes = [ctypes.POINTER(NOTIFYICONIDENTIFIER),
                                                    ctypes.POINTER(wt.RECT)]
        if shell32.Shell_NotifyIconGetRect(ctypes.byref(nid), ctypes.byref(rc)) == 0:
            return (rc.left, rc.top, rc.right, rc.bottom)
    except OSError:
        pass
    return None


def wnd_proc(hwnd, msg, wparam, lparam):
    if msg == WM_CREATE:
        return 0
    if msg == WM_TRAY:
        event = lparam & 0xFFFF
        if event in (WM_RBUTTONUP, WM_CONTEXTMENU):
            on_menu(show_menu(hwnd))
            return 0
        if event == WM_LBUTTONUP:
            update_tray()
            return 0
        return 0
    if msg == WM_STATE:
        update_tray()
        return 0
    if msg == WM_LOW:
        notify_low_battery(int(wparam), bool(lparam))
        return 0
    if msg == WM_TIMER and wparam == ID_HOURLY:
        update_tray()
        return 0
    if msg == WM_TIMER and wparam == 99:       # 自测用：定时退出
        shutdown()
        return 0
    if msg == WM_TIMER and wparam == 98:       # 自测用：自动打开设置窗口
        open_settings()
        return 0
    if msg == WM_DESTROY:
        user32.PostQuitMessage(0)
        return 0
    return user32.DefWindowProcW(hwnd, msg, wparam, lparam)


MAIN_PROC = WNDPROC(wnd_proc)


def shutdown():
    log("退出")
    STOP.set()
    hwnd = UI_HWND[0]
    if hwnd:
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = hwnd
        nid.uID = 1
        shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
        if HICON_CURRENT[0]:
            user32.DestroyIcon(HICON_CURRENT[0])
        user32.DestroyWindow(hwnd)
    user32.PostQuitMessage(0)


# --------------------------------------------------------------------------
# 入口
# --------------------------------------------------------------------------
def dump_icon_bmp(path: str, text: str, size: int = 32):
    """调试用：把画出来的图标存成 BMP，便于在无界面环境下核对。"""
    try:
        value = int(text)
        bg = COLOR_OK if value >= 60 else (COLOR_MID if value >= 20 else COLOR_LOW)
    except ValueError:
        bg = COLOR_NONE
    hdc = user32.GetDC(None)
    mem = gdi32.CreateCompatibleDC(hdc)
    bmi = BITMAPINFO()
    bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    bmi.bmiHeader.biWidth = size
    bmi.bmiHeader.biHeight = -size
    bmi.bmiHeader.biPlanes = 1
    bmi.bmiHeader.biBitCount = 32
    bits = ctypes.c_void_p()
    hbm = gdi32.CreateDIBSection(mem, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
    gdi32.SelectObject(mem, hbm)
    _paint(mem, size, text, bg)
    data = ctypes.string_at(bits, size * size * 4)
    with open(path, "wb") as fh:
        header = BITMAPINFOHEADER()
        header.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        header.biWidth = size
        header.biHeight = -size                # 负值：数据按自上而下写
        header.biPlanes = 1
        header.biBitCount = 32
        header.biSizeImage = size * size * 4
        fh.write(b"BM")
        fh.write((14 + ctypes.sizeof(header) + len(data)).to_bytes(4, "little"))
        fh.write(b"\0\0\0\0")
        fh.write((14 + ctypes.sizeof(header)).to_bytes(4, "little"))
        fh.write(bytes(header))
        fh.write(data)
    gdi32.DeleteObject(hbm)
    gdi32.DeleteDC(mem)
    user32.ReleaseDC(None, hdc)


def _selftest() -> int:
    """用合成帧验证「报文识别 + 电量解析」，不接触任何硬件。

    输出保持 ASCII：CI（Windows runner，控制台码页非 936）里也能正常打印。
    """
    profile = PROFILES[0]
    ok = True
    for frame, want in (
        (b"\x09\x0a\x05\x32\x00\x00\x00\x00", (50, False)),
        (b"\x09\x0a\x05\x0f\x01\x00\x00\x00", (15, True)),
        (b"\x09\x0a\x05\x64\x00", (100, False)),
    ):
        kind = parse_kind(profile, frame)
        got = parse_level(profile, frame)
        good = kind == profile["kind_level"] and got == want
        ok &= good
        print(f"  {frame.hex(' '):24s} kind={kind} -> {got} expect {want} {'OK' if good else 'FAIL'}")
    for frame in (b"\x08\x0a\x05\x32\x00", b"\x09\x0b\x05\x32\x00", b"\x09\x0a\x05\xc8\x00"):
        kind = parse_kind(profile, frame)
        got = parse_level(profile, frame)
        good = kind != profile["kind_level"] or got is None
        ok &= good
        print(f"  {frame.hex(' '):24s} kind={kind} -> {got} expect invalid {'OK' if good else 'FAIL'}")
    print("selftest", "PASS" if ok else "FAIL")
    return 0 if ok else 1


def main() -> int:
    if "--dump-icon" in sys.argv:
        idx = sys.argv.index("--dump-icon")
        path = sys.argv[idx + 1]
        text = sys.argv[idx + 2] if len(sys.argv) > idx + 2 else "50"
        size = int(sys.argv[idx + 3]) if len(sys.argv) > idx + 3 else 32
        dump_icon_bmp(path, text, size)
        return 0

    if "--selftest" in sys.argv:
        return _selftest()

    if "--probe" in sys.argv:
        target = find_target()
        if target:
            score, path, vid, pid, product, in_len, profile = target
            print(f"命中档案 {profile['id']}（score={score}）")
            print(f"  {vid:04X}:{pid:04X} {product!r} 输入报告 {in_len} 字节")
            print(f"  {path}")
        else:
            print("没有设备符合任何已知档案")
        for item in enumerate_hid():
            if item[1] in (0x258A, 0x5253):
                print("  候选:", item[1:])
        return 0

    mutex = kernel32.CreateMutexW(None, False, MUTEX_NAME)
    if ctypes.get_last_error() == 183:          # ERROR_ALREADY_EXISTS
        return 0

    log("启动")
    load_state()

    hinst = kernel32.GetModuleHandleW(None)
    wc = WNDCLASSW()
    wc.lpfnWndProc = MAIN_PROC
    wc.hInstance = hinst
    wc.lpszClassName = "MCHoseG3TrayWnd"
    wc.hCursor = user32.LoadCursorW(None, 32512)      # IDC_ARROW
    user32.RegisterClassW(ctypes.byref(wc))
    hwnd = user32.CreateWindowExW(0, "MCHoseG3TrayWnd", APP_NAME, 0, 0, 0, 0, 0,
                                  None, None, hinst, None)
    if not hwnd:
        log("主窗口创建失败")
        return 1
    UI_HWND[0] = hwnd

    # 托盘图标（先用当前状态画一张）
    text, bg, size, _ = icon_spec()
    icon = render_icon(text, bg, size)
    nid = NOTIFYICONDATAW()
    nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
    nid.hWnd = hwnd
    nid.uID = 1
    nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
    nid.uCallbackMessage = WM_TRAY
    nid.hIcon = icon
    nid.szTip = tooltip_text()[:127]
    if not shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid)):
        log("托盘注册失败")
        return 1
    HICON_CURRENT[0] = icon
    promote_tray_icon()
    rc = tray_rect(hwnd)
    log(f"托盘图标位置：{rc if rc else '不可见（在 ^ 折叠区）'}")
    show_first_run_tip(hwnd)

    if "--test-low" in sys.argv:
        idx = sys.argv.index("--test-low")
        demo = int(sys.argv[idx + 1]) if len(sys.argv) > idx + 1 else 15
        STATE.set(pct=demo, charging=False, stamp=time.time(), status="ok")
        update_tray()
        user32.PostMessageW(hwnd, WM_LOW, demo, 0)

    threading.Thread(target=reader_loop, name="hid-reader", daemon=True).start()
    user32.SetTimer(hwnd, ID_HOURLY, HOURLY_MS, None)
    if "--exit-after" in sys.argv:
        secs = float(sys.argv[sys.argv.index("--exit-after") + 1])
        user32.SetTimer(hwnd, 99, int(secs * 1000), None)
    if "--settings" in sys.argv:
        user32.SetTimer(hwnd, 98, 400, None)

    msg = MSG()
    while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
        user32.TranslateMessage(ctypes.byref(msg))
        user32.DispatchMessageW(ctypes.byref(msg))

    STOP.set()
    return 0


if __name__ == "__main__":
    sys.exit(main())
