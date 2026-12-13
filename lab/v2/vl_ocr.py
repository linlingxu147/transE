"""E4 — PaddleOCR-VL-1.5 精读车道实测（第二轮重设计）。

主张：密车道不必是"det+rec 传统 OCR"。0.9B 的 OCR 专用 VLM（GGUF/llama.cpp/CUDA）
可以在小模型体积下同时拿到"全文召回 + 结构化表格"，补上 Windows OCR 丢小号粗体、
RapidOCR 慢且无结构的洞。本脚本对照三种引擎在同一批图上的召回与延迟。

图：1) lab/evidence/table_crop.png（6x6 营收表，Q2/Q3/Q4 是 Windows OCR 丢失案例）
    2) 生成的风格化游戏文字（渐变底+描边粗体，传统 OCR 的难例）
"""
from __future__ import annotations

import base64
import json
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
V2 = Path(__file__).resolve().parent
EV = V2 / "evidence"
EV.mkdir(parents=True, exist_ok=True)
sys.path.insert(0, str(ROOT / "lab"))

import numpy as np  # noqa: E402
from PIL import Image, ImageDraw, ImageFont  # noqa: E402

import labkit  # noqa: E402

PORT = 18083
BASE = f"http://127.0.0.1:{PORT}"
MODEL = V2 / "models" / "PaddleOCR-VL-1.5.gguf"
MMPROJ = V2 / "models" / "PaddleOCR-VL-1.5-mmproj.gguf"
TMPL = V2 / "models" / "chat_template.jinja"
EXE = ROOT / "tools" / "llama" / "bin-cuda" / "llama-server.exe"

TABLE_GT = ["Region", "Q1", "Q2", "Q3", "Q4", "FY total", "North America",
            "Europe", "Asia Pacific", "Latin America", "Total",
            "4.2M", "4.8M", "5.1M", "6.3M", "20.4M", "3.1M", "3.4M", "3.9M",
            "4.4M", "14.8M", "2.7M", "3.2M", "3.8M", "4.9M", "14.6M",
            "1.1M", "1.3M", "1.5M", "1.8M", "5.7M", "11.1M", "12.7M",
            "14.3M", "17.4M", "55.5M"]
GAME_GT = ["MASTER VOLUME", "GRAPHICS QUALITY", "PRESS ESC TO RESUME"]


def make_game_image():
    w, h = 900, 320
    img = Image.new("RGB", (w, h))
    d = ImageDraw.Draw(img)
    for y in range(h):
        t = y / h
        d.line([(0, y), (w, y)], fill=(int(20 + 40 * t), int(24 + 20 * t), int(60 + 60 * t)))
    try:
        font = ImageFont.truetype("C:/Windows/Fonts/segoeuib.ttf", 44)
    except Exception:
        font = ImageFont.load_default()
    for i, line in enumerate(GAME_GT):
        x, y = 60, 50 + i * 95
        for dx in (-2, -1, 0, 1, 2):
            for dy in (-2, -1, 0, 1, 2):
                d.text((x + dx, y + dy), line, font=font, fill=(10, 10, 14))
        d.text((x, y), line, font=font, fill=(240, 242, 248))
    p = EV / "game_text.png"
    img.save(p)
    return p


def healthy():
    try:
        with urllib.request.urlopen(BASE + "/health", timeout=0.5) as r:
            return r.status == 200
    except Exception:
        return False


def start_server():
    if healthy():
        return None, 0.0
    log = open(EV / "vl_server.log", "w", encoding="utf-8")
    t0 = time.perf_counter()
    proc = subprocess.Popen(
        [str(EXE), "-m", str(MODEL), "--mmproj", str(MMPROJ),
         "--chat-template-file", str(TMPL),
         "--host", "127.0.0.1", "--port", str(PORT),
         "-ngl", "99", "-c", "4096", "--no-webui"],
        cwd=str(ROOT), stdout=log, stderr=subprocess.STDOUT,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    deadline = time.time() + 90
    while time.time() < deadline:
        if healthy():
            return proc, (time.perf_counter() - t0) * 1000
        if proc.poll() is not None:
            raise RuntimeError("VLM server 启动失败，见 vl_server.log")
        time.sleep(0.2)
    raise RuntimeError("VLM server 启动超时")


def vl_ocr(img_path, prompt):
    b64 = base64.b64encode(Path(img_path).read_bytes()).decode()
    body = {"messages": [{"role": "user", "content": [
        {"type": "text", "text": prompt},
        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}}]}],
        "temperature": 0.0, "max_tokens": 1500}
    t0 = time.perf_counter()
    req = urllib.request.Request(BASE + "/v1/chat/completions",
                                 data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=180) as r:
        data = json.load(r)
    txt = data["choices"][0]["message"]["content"].strip()
    return txt, (time.perf_counter() - t0) * 1000


def recall(text, gt):
    low = text.lower().replace("|", " ").replace("\n", " ")
    hit = [t for t in gt if t.lower() in low]
    return round(len(hit) / len(gt), 3), [t for t in gt if t.lower() not in low]


def main():
    game = make_game_image()
    table = ROOT / "lab" / "evidence" / "table_crop.png"
    report = {}
    proc, boot = start_server()
    report["vlm_boot_ms"] = round(boot, 1)
    # 预热（小图）
    try:
        vl_ocr(game, "OCR:")
    except Exception as e:
        report["warmup_err"] = str(e)

    # RapidOCR 对照
    from rapidocr_onnxruntime import RapidOCR
    rapid = RapidOCR()
    def rapid_texts(p):
        t0 = time.perf_counter()
        res, _ = rapid(str(p))
        ms = (time.perf_counter() - t0) * 1000
        txt = " ".join(r[1] for r in (res or []))
        return txt, ms
    # Windows OCR 对照
    wocr = labkit.WindowsOcr("en-US")
    def win_texts(p):
        arr = np.asarray(Image.open(p).convert("RGB"))[:, :, ::-1].copy()
        arr = np.dstack([arr, np.full(arr.shape[:2], 255, np.uint8)])
        t0 = time.perf_counter()
        lines = wocr.recognize_bgra(arr)
        ms = (time.perf_counter() - t0) * 1000
        return " ".join(l.text for l in lines), ms

    for name, path, gt in (("table", table, TABLE_GT), ("game", game, GAME_GT)):
        entry = {}
        for prompt in ("OCR:", "Table:"):
            try:
                txt, ms = vl_ocr(path, prompt)
                rec, missing = recall(txt, gt)
                entry[f"vlm_{prompt.strip(':')}"] = {
                    "ms": round(ms, 1), "recall": rec, "missing": missing,
                    "output": txt[:1600]}
            except Exception as e:
                entry[f"vlm_{prompt.strip(':')}"] = {"error": str(e)}
        rt, rms = rapid_texts(path)
        rec, missing = recall(rt, gt)
        entry["rapidocr"] = {"ms": round(rms, 1), "recall": rec,
                             "missing": missing, "output": rt[:1200]}
        wt, wms = win_texts(path)
        rec, missing = recall(wt, gt)
        entry["windows_ocr"] = {"ms": round(wms, 1), "recall": rec,
                                "missing": missing, "output": wt[:1200]}
        report[name] = entry
        print(f"== {name} ==")
        for k, v in entry.items():
            if "recall" in v:
                print(f"  {k:14s} {v['ms']:8.1f} ms  recall={v['recall']}  missing={v['missing'][:8]}")
    wocr.close()
    if proc:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
    (EV / "vl_ocr.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), "utf-8")
    print(f"\n已写入 {EV / 'vl_ocr.json'}")


if __name__ == "__main__":
    main()