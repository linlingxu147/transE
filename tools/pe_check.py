"""解析 PE 导入表，定位 Qt6Core.dll 到底缺哪个 DLL 的哪个导出。"""
import struct
import sys
from pathlib import Path


def parse_pe(path):
    data = Path(path).read_bytes()
    e_lfanew = struct.unpack_from("<I", data, 0x3C)[0]
    assert data[e_lfanew:e_lfanew + 4] == b"PE\0\0"
    coff = e_lfanew + 4
    nsec, = struct.unpack_from("<H", data, coff + 2)
    opt_size, = struct.unpack_from("<H", data, coff + 16)
    opt = coff + 20
    magic, = struct.unpack_from("<H", data, opt)
    pe32plus = magic == 0x20B
    dd = opt + (112 if pe32plus else 96)
    exp_rva, exp_sz = struct.unpack_from("<II", data, dd)
    imp_rva, imp_sz = struct.unpack_from("<II", data, dd + 8)
    sections = []
    so = opt + opt_size
    for i in range(nsec):
        b = so + i * 40
        va, = struct.unpack_from("<I", data, b + 12)
        vsz, = struct.unpack_from("<I", data, b + 8)
        raw, = struct.unpack_from("<I", data, b + 20)
        rsz, = struct.unpack_from("<I", data, b + 16)
        sections.append((va, vsz, raw, rsz))

    def r2o(rva):
        for va, vsz, raw, rsz in sections:
            if va <= rva < va + max(vsz, rsz):
                return raw + (rva - va)
        return None

    def cstr(off):
        end = data.index(b"\0", off)
        return data[off:end].decode("ascii", "replace")

    exports = set()
    if exp_rva:
        eo = r2o(exp_rva)
        nnames, = struct.unpack_from("<I", data, eo + 24)
        names_rva, = struct.unpack_from("<I", data, eo + 32)
        no = r2o(names_rva)
        for i in range(nnames):
            frva, = struct.unpack_from("<I", data, no + i * 4)
            exports.add(cstr(r2o(frva)))

    imports = {}
    if imp_rva:
        off = r2o(imp_rva)
        while True:
            ilt, ts, fc, name_rva, iat = struct.unpack_from("<IIIII", data, off)
            if name_rva == 0:
                break
            dll = cstr(r2o(name_rva))
            funcs = []
            t = r2o(ilt or iat)
            while True:
                v, = struct.unpack_from("<Q" if pe32plus else "<I", data, t)
                if v == 0:
                    break
                ordinal_flag = 1 << (63 if pe32plus else 31)
                if not (v & ordinal_flag):
                    fo = r2o(v & 0x7FFFFFFF)
                    funcs.append(cstr(fo + 2))
                t += 8 if pe32plus else 4
            imports[dll] = funcs
            off += 20
    return exports, imports


def find_dll(name, search):
    for d in search:
        p = Path(d) / name
        if p.is_file():
            return p
    return None


if __name__ == "__main__":
    target = Path(sys.argv[1])
    search = [target.parent, Path(sys.executable).parent,
              Path("C:/Windows/System32")]
    exports, imports = parse_pe(target)
    print(f"目标 {target.name}  依赖 {len(imports)} 个 DLL")
    problems = 0
    for dll, funcs in imports.items():
        p = find_dll(dll, search)
        if p is None:
            print(f"  [缺失 DLL] {dll}")
            problems += 1
            continue
        try:
            ex, _ = parse_pe(p)
        except Exception as exc:
            print(f"  [解析失败] {dll}: {exc}")
            continue
        missing = [f for f in funcs if f not in ex]
        if missing:
            problems += 1
            print(f"  [导出缺失] {dll}  <- {p}")
            print(f"      版本 {len(missing)} 个，例如：")
            for f in missing[:6]:
                print(f"        {f}")
    if problems == 0:
        print("  静态检查未发现问题（可能是转发导出或延迟加载）")
