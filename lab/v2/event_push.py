"""E1 — UIA 事件推送通道实测（第二轮重设计）。

主张：桌面标准控件的文本变化可以"事件推送"获知，不需要轮询抓帧，
也不需要光标停留 250ms 再拉取。本脚本测量：
  1) 文本变化(WM_SETTEXT / 真实键入) → TextChanged 事件到达延迟
  2) 菜单打开 / 窗口打开 / 焦点切换 事件延迟
  3) 事件订阅空闲 CPU（4s 静默）
  4) 对照：UIA 拉取整窗文本耗时（pull 基线）
全部在 lab/v2 内，不改动 app/。
"""
from __future__ import annotations

import ctypes
import json
import subprocess
import sys
import threading
import time
from ctypes import wintypes
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
V2 = Path(__file__).resolve().parent
EV = V2 / "evidence"
EV.mkdir(parents=True, exist_ok=True)

sys.coinit_flags = 0  # MTA，必须在 import comtypes 之前
sys.path.insert(0, str(ROOT / "app" / "vendor"))

import comtypes  # noqa: E402
import comtypes.client  # noqa: E402
from comtypes.gen import UIAutomationClient as UIA  # noqa: E402

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

EVENT_NAMES = {
    20002: "StructureChanged", 20003: "MenuOpened", 20004: "PropertyChanged",
    20005: "FocusChanged", 20009: "Invoked", 20015: "TextChanged",
    20016: "WindowOpened", 20017: "WindowClosed",
}
TREE_SUBTREE = 7
TREE_DESCENDANTS = 4

sink: list[dict] = []
lock = threading.Lock()


def rec(eid, sender=None, extra=""):
    t = time.perf_counter()
    name = ""
    try:
        el = sender.contents if hasattr(sender, "contents") else sender
        if el is not None:
            name = (el.CurrentName or "")[:60]
    except Exception:
        pass
    with lock:
        sink.append({"t": t, "event": EVENT_NAMES.get(int(eid), str(eid)),
                     "eid": int(eid), "name": name, "extra": extra})


class EvHandler(comtypes.COMObject):
    _com_interfaces_ = [UIA.IUIAutomationEventHandler]

    def HandleAutomationEvent(self, sender, eventId):
        rec(eventId, sender)
        return 0


class StructHandler(comtypes.COMObject):
    _com_interfaces_ = [UIA.IUIAutomationStructureChangedEventHandler]

    def HandleStructureChangedEvent(self, sender, changeType, runtimeId):
        rec(20002, sender, f"changeType={changeType}")
        return 0


class FocusHandler(comtypes.COMObject):
    _com_interfaces_ = [UIA.IUIAutomationFocusChangedEventHandler]

    def HandleFocusChangedEvent(self, sender):
        rec(20005, sender)
        return 0


# ---------------------------------------------------------------- win32 helpers
def enum_windows():
    out = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def cb(hwnd, lp):
        if user32.IsWindowVisible(hwnd):
            n = user32.GetWindowTextLengthW(hwnd)
            buf = ctypes.create_unicode_buffer(n + 2)
            user32.GetWindowTextW(hwnd, buf, n + 2)
            out.append((int(hwnd), buf.value))
        return True

    user32.EnumWindows(cb, 0)
    return out


def find_notepad(timeout=12.0, prefer="notepad_sample", exclude=0):
    t0 = time.time()
    fallback = (0, "")
    while time.time() - t0 < timeout:
        for hwnd, title in enum_windows():
            if hwnd == exclude:
                continue
            low = title.lower()
            if prefer and prefer in low:
                return hwnd, title
            if not fallback[0] and ("notepad" in low or "记事本" in title):
                fallback = (hwnd, title)
        time.sleep(0.15)
    return fallback


def child_edit(hwnd):
    found = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def cb(ch, lp):
        buf = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(ch, buf, 256)
        found.append((int(ch), buf.value))
        return True

    user32.EnumChildWindows(hwnd, cb, 0)
    for ch, cls in found:
        if "edit" in cls.lower() or "richedit" in cls.lower():
            return ch, cls
    return 0, ""


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong))]


class INPUT(ctypes.Structure):
    class _U(ctypes.Union):
        _fields_ = [("ki", KEYBDINPUT)]
    _fields_ = [("type", wintypes.DWORD), ("u", _U)]


def send_unicode(text):
    for ch in text:
        for flags in (0x0004, 0x0004 | 0x0002):  # UNICODE down/up
            inp = INPUT(type=1)
            inp.u.ki = KEYBDINPUT(0, ord(ch), flags, 0, None)
            user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))
        time.sleep(0.012)


def send_key(vk, up=False):
    user32.keybd_event(vk, 0, 0x0002 if up else 0, 0)


def cpu_seconds():
    class FT(ctypes.Structure):
        _fields_ = [("lo", wintypes.DWORD), ("hi", wintypes.DWORD)]
    c, e, k, u = FT(), FT(), FT(), FT()
    kernel32.GetProcessTimes(kernel32.GetCurrentProcess(),
                             ctypes.byref(c), ctypes.byref(e),
                             ctypes.byref(k), ctypes.byref(u))
    def v(ft):
        return ((ft.hi << 32) | ft.lo) / 1e7
    return v(k) + v(u)


def events_since(t0, eid=None):
    with lock:
        return [e for e in sink if e["t"] >= t0 and (eid is None or e["eid"] == eid)]


def first_delta(t0, eid):
    evs = events_since(t0, eid)
    return round((evs[0]["t"] - t0) * 1000, 2) if evs else None


# ---------------------------------------------------------------- main
def main():
    report = {"machine": "Win11 x64 / RTX5060 Laptop / DPR1.5", "steps": {}}
    uia = comtypes.client.CreateObject(
        "{FF48DBA4-60EF-4201-AA87-54103EEF594E}", interface=UIA.IUIAutomation)
    root = uia.GetRootElement()

    ev_h, st_h, fo_h = EvHandler(), StructHandler(), FocusHandler()

    sample = ROOT / "lab" / "notepad_sample.txt"
    p1 = subprocess.Popen(["notepad.exe", str(sample)])
    hwnd, title = find_notepad()
    if not hwnd:
        print("FAIL: 找不到记事本窗口")
        return
    edit, cls = child_edit(hwnd)
    print(f"notepad hwnd={hwnd} title={title!r} edit={edit} class={cls!r}")

    el = uia.ElementFromHandle(hwnd)
    uia.AddAutomationEventHandler(UIA.UIA_Text_TextChangedEventId, el,
                                  TREE_SUBTREE, None, ev_h)
    uia.AddStructureChangedEventHandler(el, TREE_SUBTREE, None, st_h)
    uia.AddFocusChangedEventHandler(None, fo_h)
    uia.AddAutomationEventHandler(UIA.UIA_Window_WindowOpenedEventId, root,
                                  TREE_SUBTREE, None, ev_h)
    uia.AddAutomationEventHandler(UIA.UIA_MenuOpenedEventId, root,
                                  TREE_SUBTREE, None, ev_h)
    time.sleep(0.6)
    sink.clear()

    # 1) WM_SETTEXT 一次性改写
    new_text = ("Open settings\nSave changes\nApply filters\n"
                "Master volume\nGraphics quality\nPress ESC to resume\n")
    if edit:
        t0 = time.perf_counter()
        user32.SendMessageW(edit, 0x000C, 0, new_text)  # WM_SETTEXT
        time.sleep(0.5)
        d = first_delta(t0, 20015)
        report["steps"]["wm_settext"] = {
            "text_changed_ms": d,
            "events": [e["event"] for e in events_since(t0)][:12],
        }
        print(f"[1] WM_SETTEXT → TextChanged: {d} ms")
    sink.clear()

    # 2) 逐字输入（WM_CHAR 直达编辑控件，不依赖前台焦点）
    typed = "Hello world"
    gaps = []
    t_first = None
    if edit:
        for ch in typed:
            t0 = time.perf_counter()
            user32.PostMessageW(edit, 0x0102, ord(ch), 0)  # WM_CHAR
            time.sleep(0.05)
            tc = events_since(t0, 20015)
            if tc:
                if t_first is None:
                    t_first = round((tc[0]["t"] - t0) * 1000, 2)
                gaps.append(round((tc[0]["t"] - t0) * 1000, 2))
        time.sleep(0.3)
    report["steps"]["typing"] = {
        "method": "WM_CHAR",
        "chars": len(typed),
        "text_changed_events": len(gaps),
        "first_ms": t_first,
        "median_ms": round(sorted(gaps)[len(gaps) // 2], 2) if gaps else None,
        "max_ms": max(gaps) if gaps else None,
    }
    print(f"[2] WM_CHAR 键入 {len(typed)} 字符 → {len(gaps)} 个 TextChanged，"
          f"中位 {report['steps']['typing']['median_ms']} ms")
    sink.clear()

    # 3) 菜单打开（Alt+F）
    user32.SetForegroundWindow(hwnd)
    time.sleep(0.25)
    t0 = time.perf_counter()
    send_key(0x12); send_key(0x46); send_key(0x46, True); send_key(0x12, True)
    time.sleep(0.7)
    d = first_delta(t0, 20003)
    report["steps"]["menu_open"] = {"menu_opened_ms": d,
                                    "events": [e["event"] for e in events_since(t0)][:10]}
    print(f"[3] Alt+F → MenuOpened: {d} ms")
    send_key(0x1B); send_key(0x1B, True)
    time.sleep(0.3)
    sink.clear()

    # 4) 新窗口打开通知
    t0 = time.perf_counter()
    p2 = subprocess.Popen(["notepad.exe"])
    hwnd2, title2 = find_notepad(timeout=10, prefer="", exclude=hwnd)
    time.sleep(0.6)
    d = first_delta(t0, 20016)
    report["steps"]["window_open"] = {"window_opened_ms": d, "title": title2}
    print(f"[4] 新记事本 → WindowOpened: {d} ms（含进程启动）")
    sink.clear()

    # 5) 焦点切换
    if hwnd2:
        t0 = time.perf_counter()
        user32.SetForegroundWindow(hwnd2)
        time.sleep(0.4)
        d = first_delta(t0, 20005)
        report["steps"]["focus_switch"] = {"focus_changed_ms": d}
        print(f"[5] 切窗口 → FocusChanged: {d} ms")
    sink.clear()

    # 6) 空闲 CPU（4s 静默，无输入）
    c0 = cpu_seconds()
    time.sleep(4.0)
    c1 = cpu_seconds()
    idle_pct = (c1 - c0) / 4.0 * 100
    report["steps"]["idle"] = {"seconds": 4.0, "cpu_seconds": round(c1 - c0, 5),
                               "cpu_pct": round(idle_pct, 3),
                               "stray_events": len(sink)}
    print(f"[6] 空闲 4s：CPU {idle_pct:.3f}%，杂散事件 {len(sink)}")
    sink.clear()

    # 7) 对照：UIA 拉取整窗文本（pull 基线）
    t0 = time.perf_counter()
    cond = uia.CreateTrueCondition()
    all_el = el.FindAll(TREE_DESCENDANTS, cond)
    find_ms = (time.perf_counter() - t0) * 1000
    t0 = time.perf_counter()
    txt = ""
    try:
        pat = el.GetCurrentPattern(UIA.UIA_TextPatternId)
        if pat:
            tp = pat.QueryInterface(UIA.IUIAutomationTextPattern)
            txt = tp.DocumentRange.GetText(4000)
    except Exception as exc:
        txt = f"<err {exc}>"
    pull_ms = (time.perf_counter() - t0) * 1000
    report["steps"]["pull_baseline"] = {
        "findall_elements": all_el.Length if all_el else 0,
        "findall_ms": round(find_ms, 2),
        "textrange_get_ms": round(pull_ms, 2),
        "text_len": len(txt),
    }
    print(f"[7] pull 基线：FindAll {find_ms:.1f} ms（{all_el.Length if all_el else 0} 元素），"
          f"TextRange {pull_ms:.1f} ms")

    report["total_events_observed"] = len(sink)
    uia.RemoveAllEventHandlers()
    for h in (hwnd, hwnd2):
        if h:
            user32.PostMessageW(h, 0x0010, 0, 0)  # WM_CLOSE
    time.sleep(0.5)
    for p in (p1, p2):
        try:
            p.terminate()
        except Exception:
            pass

    out = EV / "events.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), "utf-8")
    print(f"\n已写入 {out}")


if __name__ == "__main__":
    main()