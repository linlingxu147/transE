"""把 transE-portable/ 压成便于分发的 zip。

模型与二进制大多是已压缩格式，走 STORED 避免白耗 CPU；
脚本、配置、文档走 DEFLATED。zipfile 会自动启用 ZIP64。
"""
from __future__ import annotations

import os
import time
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED, ZIP_STORED

ROOT = Path(__file__).resolve().parents[1]
NAME = os.environ.get("TRANSE_OUT_NAME", "transE-portable")
SRC = ROOT / NAME
DST = ROOT / os.environ.get("TRANSE_ZIP_NAME", NAME + ".zip")
STORED_EXT = {
    ".gguf", ".onnx", ".bin", ".dll", ".pyd", ".exe", ".lib",
    ".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".ico",
    ".db", ".zip", ".so", ".dylib", ".model", ".wasm",
}


def main():
    if not SRC.is_dir():
        raise SystemExit(f"找不到 {SRC}，请先运行 build_portable.py")
    files = [f for f in SRC.rglob("*") if f.is_file()]
    total = sum(f.stat().st_size for f in files)
    print(f"压缩 {len(files)} 个文件，{total / 1048576:.0f} MB -> {DST}", flush=True)
    t0 = time.time()
    done = 0
    with ZipFile(DST, "w", compression=ZIP_DEFLATED, compresslevel=1, allowZip64=True) as z:
        for f in sorted(files):
            method = ZIP_STORED if f.suffix.lower() in STORED_EXT else ZIP_DEFLATED
            arc = NAME + "/" + f.relative_to(SRC).as_posix()
            z.write(f, arc, compress_type=method)
            done += f.stat().st_size
            if len(z.filelist) % 500 == 0:
                pct = done / total * 100
                print(f"  {pct:5.1f}%  {len(z.filelist)}/{len(files)}  {time.time() - t0:.0f}s",
                      flush=True)
    size = DST.stat().st_size
    print(f"完成：{DST}  {size / 1073741824:.2f} GB  用时 {time.time() - t0:.0f}s", flush=True)


if __name__ == "__main__":
    main()
