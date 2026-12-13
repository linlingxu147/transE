"""为已安装的模型算 sha256，生成可粘进 registry.py 的 FileSpec 片段。

背景：`FileSpec.sha256` 目前**一个都没填**，所以 download 收尾那段哈希校验
一直是死代码，线上实际只有「读满 + 0.9 体积比」两道门槛——"体积对、内容坏"
的文件会被当成已安装，而且永不重下。这个脚本把补哈希这件事变成可执行的：

    python tools/hash_models.py            # 列出缺少 sha256 的已安装文件
    python tools/hash_models.py --check    # 校验已声明的哈希与磁盘是否一致

提醒：哈希只能说明"文件没变过"，不能说明"文件是好的"。填之前先确认该模型
在本机能正常加载出译文，否则等于把坏文件固化成标准答案。
"""
from __future__ import annotations

import argparse
import hashlib
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.models.registry import CATALOG, models_root  # noqa: E402

CHUNK = 1 << 20


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="补 / 校验模型文件哈希")
    ap.add_argument("--check", action="store_true",
                    help="校验已声明的哈希（不打印可粘贴片段）")
    args = ap.parse_args(argv)

    root = models_root()
    print(f"模型目录：{root}")
    missing = mismatch = ok = absent = 0
    for spec in CATALOG:
        for f in spec.files:
            path = spec.dir / f.local
            if not path.is_file():
                absent += 1
                continue
            if args.check:
                if not f.sha256:
                    missing += 1
                    print(f"  [未声明] {spec.id}/{f.local}")
                    continue
                got = sha256_of(path)
                if got.lower() == f.sha256.lower():
                    ok += 1
                else:
                    mismatch += 1
                    print(f"  [不一致] {spec.id}/{f.local}\n"
                          f"           声明 {f.sha256}\n"
                          f"           实际 {got}")
                continue
            got = sha256_of(path)
            if f.sha256:
                if got.lower() == f.sha256.lower():
                    ok += 1
                else:
                    mismatch += 1
                    print(f"  [不一致] {spec.id}/{f.local} 声明 {f.sha256[:12]}… "
                          f"实际 {got[:12]}…")
                continue
            missing += 1
            # 直接给可粘贴的片段：remote/local/size/weight 原样保留，
            # 只补 sha256。注意 registry 里不少 spec 由 _marian/_whisper 之类
            # 的工厂函数生成，同一个文件在多份 spec 里共享——哈希一致时改
            # 工厂里那一处即可；不一致说明远端文件确实不同，要按 spec 分开写。
            print(f'# {spec.id} · {spec.name}')
            print(f'    FileSpec("{f.remote}", "{f.local}", {f.size}, '
                  f'weight={f.weight}, sha256="{got}"),')

    print()
    print(f"已安装 {ok + missing + mismatch} 个文件 · 已校验通过 {ok} · "
          f"缺声明 {missing} · 不一致 {mismatch} · 未下载 {absent}")
    if args.check and (missing or mismatch):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
