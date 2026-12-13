# -*- coding: utf-8 -*-
r"""Reproducible measurement pass for the transE lab prototypes.

Measures, on this machine and without any cloud call:
  * UI Automation text read (Notepad via TextPattern.RangeFromPoint)
  * Windows.Media.Ocr on a 1480x515 table crop (fast lane)
  * RapidOCR on the same crop (dense lane)
  * deterministic grid reconstruction accuracy of both OCR engines
  * Hy-MT3 local translation latency (llama-server CUDA)
  * local Qwen2.5-1.5B answer latency (llama-server, port 18083)
  * process RSS and GPU memory

Run:
    set PYTHONPATH=lab\vendor
    .venv\Scripts\python.exe lab\bench.py
"""
from __future__ import annotations

import json
import statistics
import subprocess
import sys
import time
from pathlib import Path

LAB = Path(__file__).resolve().parent
ROOT = LAB.parent
VENDOR = LAB / "vendor"
for p in (str(VENDOR), str(ROOT), str(LAB)):
    if p not in sys.path:
        sys.path.insert(0, p)

import numpy as np  # noqa: E402
from PIL import Image  # noqa: E402

import labkit  # noqa: E402
from app.win32 import set_dpi_awareness  # noqa: E402

set_dpi_awareness()

EVID = LAB / "evidence"
OUT = EVID / "bench.json"

GOLDEN = [
    ["Region", "Q1", "Q2", "Q3", "Q4", "FY total"],
    ["North America", "4.2M", "4.8M", "5.1M", "6.3M", "20.4M"],
    ["Europe", "3.1M", "3.4M", "3.9M", "4.4M", "14.8M"],
    ["Asia Pacific", "2.7M", "3.2M", "3.8M", "4.9M", "14.6M"],
    ["Latin America", "1.1M", "1.3M", "1.5M", "1.8M", "5.7M"],
    ["Total", "11.1M", "12.7M", "14.3M", "17.4M", "55.5M"],
]


def parse_md(md: str) -> list[list[str]]:
    rows = []
    for line in md.splitlines():
        line = line.strip()
        if not line.startswith("|") or "---" in line:
            continue
        rows.append([c.strip() for c in line.strip("|").split("|")])
    return rows


def cell_accuracy(rows: list[list[str]]) -> tuple[float, list[str]]:
    total = sum(len(r) for r in GOLDEN)
    hit = 0
    misses = []
    for gy, g in enumerate(GOLDEN):
        got = rows[gy] if gy < len(rows) else []
        for gx, want in enumerate(g):
            val = got[gx] if gx < len(got) else ""
            if val.strip() == want:
                hit += 1
            else:
                misses.append(f"r{gy}c{gx} want={want!r} got={val!r}")
    return hit / total, misses


def uia_read_sample() -> dict:
    """UI Automation: open Notepad, read a paragraph from a point, 5 runs."""
    import uiautomation as auto
    sample = LAB / "notepad_sample.txt"
    proc = subprocess.Popen(["notepad.exe", str(sample)])
    try:
        deadline = time.time() + 8
        hwnd = None
        while time.time() < deadline:
            hwnd = labkit.find_window("notepad_sample") if hasattr(labkit, "find_window") else None
            if hwnd:
                break
            time.sleep(0.25)
        if not hwnd:
            import ctypes
            from ctypes import wintypes
            u = ctypes.windll.user32

            def cb(h, lp):
                n = u.GetWindowTextLengthW(h)
                buf = ctypes.create_unicode_buffer(n + 1)
                u.GetWindowTextW(h, buf, n + 1)
                if "notepad_sample" in buf.value:
                    hs.append(h)
                return True
            hs: list[int] = []
            u.EnumWindows(ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND,
                                             wintypes.LPARAM)(cb), 0)
            hwnd = hs[0] if hs else None
        if not hwnd:
            return {"ok": False, "error": "notepad window not found"}
        win = auto.ControlFromHandle(hwnd)
        doc = win.DocumentControl()
        if not doc.Exists(0.5):
            doc = win.EditControl()
        if not doc.Exists(0.5):
            return {"ok": False, "error": "no document/edit control"}
        rect = doc.BoundingRectangle
        x = rect.left + 60
        y = rect.top + 40
        times = []
        text = ""
        for _ in range(5):
            t0 = time.perf_counter()
            pat = doc.GetPattern(auto.PatternId.TextPattern)
            rng = pat.RangeFromPoint(x, y)
            rng.ExpandToEnclosingUnit(auto.TextUnit.Paragraph, 0)
            text = rng.GetText(2000)
            times.append((time.perf_counter() - t0) * 1000)
        return {"ok": True, "median_ms": round(statistics.median(times), 2),
                "runs_ms": [round(t, 2) for t in times],
                "text": text.strip()[:120]}
    finally:
        try:
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/F"],
                           capture_output=True)
        except Exception:
            pass


def windows_ocr_table(arr) -> dict:
    ocr = labkit.WindowsOcr("en-US")
    try:
        times = []
        lines = []
        for _ in range(3):
            t0 = time.perf_counter()
            lines = ocr.recognize_bgra(arr, origin=(0, 0))
            times.append((time.perf_counter() - t0) * 1000)
        words = sum(len(l.words) for l in lines)
        return {"ok": True, "median_ms": round(statistics.median(times), 1),
                "runs_ms": [round(t, 1) for t in times],
                "lines": len(lines), "words": words}
    finally:
        ocr.close()


def rapid_table(bgr) -> dict:
    from rapidocr_onnxruntime import RapidOCR
    engine = RapidOCR()
    t0 = time.perf_counter()
    engine(bgr)
    cold = (time.perf_counter() - t0) * 1000
    times = []
    out = []
    for _ in range(3):
        t0 = time.perf_counter()
        out, _ = engine(bgr)
        times.append((time.perf_counter() - t0) * 1000)
    boxes = []
    for item in out or []:
        box, text, _score = item
        xs = [float(p[0]) for p in box]
        ys = [float(p[1]) for p in box]
        boxes.append((str(text), int(min(xs)), int(min(ys)),
                      int(max(xs) - min(xs)), int(max(ys) - min(ys))))
    sys.path.insert(0, str(LAB))
    from lens import _md_table_from_boxes
    md = _md_table_from_boxes(boxes)
    acc, misses = cell_accuracy(parse_md(md))
    return {"ok": True, "cold_ms": round(cold, 1),
            "median_ms": round(statistics.median(times), 1),
            "runs_ms": [round(t, 1) for t in times],
            "boxes": len(boxes), "cell_accuracy": round(acc, 3),
            "misses": misses[:6], "markdown": md}


def windows_grid_accuracy(lines) -> dict:
    boxes = [(w, b[0], b[1], b[2], b[3])
             for line in lines for w, b in line.words]
    sys.path.insert(0, str(LAB))
    from lens import _md_table_from_boxes
    md = _md_table_from_boxes(boxes)
    acc, misses = cell_accuracy(parse_md(md))
    return {"cell_accuracy": round(acc, 3), "misses": misses[:6],
            "markdown": md}


def gpu_mem() -> str | None:
    try:
        r = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.used,memory.total,name",
             "--format=csv,noheader"], capture_output=True, text=True,
            timeout=10)
        return r.stdout.strip() or None
    except Exception:
        return None


def main() -> int:
    result: dict = {"when": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "screen": None, "uia": None, "win_ocr": None,
                    "rapid": None, "win_grid": None, "mt": None,
                    "qwen": None, "gpu": gpu_mem()}

    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication(sys.argv)
    scr = app.primaryScreen()
    g = scr.geometry()
    result["screen"] = {"logical": [g.width(), g.height()],
                        "dpr": scr.devicePixelRatio()}

    img = Image.open(EVID / "table_crop.png").convert("RGBA")
    npimg = np.array(img, dtype=np.uint8)
    w, h = img.size
    bgr = np.ascontiguousarray(npimg[:, :, :3][:, :, ::-1])
    print(f"table crop {w}x{h}")

    print("uia ...", flush=True)
    result["uia"] = uia_read_sample()
    print("windows ocr ...", flush=True)
    result["win_ocr"] = windows_ocr_table(npimg)
    print("rapidocr ...", flush=True)
    result["rapid"] = rapid_table(bgr)

    ocr = labkit.WindowsOcr("en-US")
    try:
        win_lines = ocr.recognize_bgra(npimg, origin=(0, 0))
    finally:
        ocr.close()
    result["win_grid"] = windows_grid_accuracy(win_lines)

    print("hy-mt3 ...", flush=True)
    mt = labkit.LocalMt()
    try:
        t0 = time.perf_counter()
        mt.load()
        load_ms = (time.perf_counter() - t0) * 1000
        text = ("This sentence is painted into a canvas. There is no text "
                "node, no UI Automation range, and no DOM for the reader to borrow.")
        t0 = time.perf_counter()
        out, name, ms = mt.translate(text, "zh")
        wall = (time.perf_counter() - t0) * 1000
        result["mt"] = {"ok": True, "model": name, "load_ms": round(load_ms),
                        "engine_ms": round(ms), "wall_ms": round(wall),
                        "output": out[:160]}
    except Exception as exc:
        result["mt"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    finally:
        try:
            mt.close()
        except Exception:
            pass

    print("qwen ...", flush=True)
    q = labkit.QwenServer(port=18083)
    try:
        t0 = time.perf_counter()
        q.ensure()
        ensure_ms = (time.perf_counter() - t0) * 1000
        out, ms = q.chat(
            "你是屏幕理解助手。用简体中文回答。",
            "这张表有 5 个地区、4 个季度和一列合计。用一句话说明合计列的用途。",
            max_tokens=120)
        result["qwen"] = {"ok": True, "ensure_ms": round(ensure_ms),
                          "answer_ms": round(ms), "output": out[:160]}
    except Exception as exc:
        result["qwen"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    result["rss_mb"] = labkit.rss_mb()
    OUT.write_text(json.dumps(result, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    print("saved", OUT)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
