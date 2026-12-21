"""覆盖：CSV / TSV 语言表（Godot translation.csv、Unity Localization、自建表格）。"""
from __future__ import annotations

import csv
import io
from pathlib import Path
from typing import Any

from ..encoding import read_text as read_text_detected
from ..encoding import write_text as write_text_detected
from ..guard import is_translatable
from ..units import Unit
from .base import Adapter

SOURCE_HEADERS = ("en", "english", "source", "text", "原文", "english_text",
                  "orig", "original", "sourcetext")
KEY_HEADERS = ("key", "id", "keys", "row", "token", "name")


class CsvAdapter(Adapter):
    name = "csv"
    extensions = (".csv", ".tsv")

    def extract(self, path: Path, rel: str) -> tuple[list[Unit], Any]:
        tf = read_text_detected(path)
        raw = tf.text
        delim = "\t" if path.suffix.lower() == ".tsv" else _sniff(raw)
        rows = list(csv.reader(io.StringIO(raw), delimiter=delim))
        if not rows:
            return [], {"rows": [], "delim": delim, "col": -1}
        header = [h.strip().lower() for h in rows[0]]
        col = _find(header, SOURCE_HEADERS)
        has_header = col >= 0
        if not has_header:
            col = 1 if len(rows[0]) > 1 else 0
            data = rows
        else:
            data = rows[1:]
        key_col = _find(header, KEY_HEADERS) if has_header else 0
        units: list[Unit] = []
        for i, r in enumerate(data):
            if col >= len(r):
                continue
            s = r[col]
            if not is_translatable(s):
                continue
            key = r[key_col] if key_col >= 0 and key_col < len(r) else str(i)
            units.append(Unit(file=rel, path=f"r{i + (1 if has_header else 0)}",
                              source=s, context=f"key={key}", max_len=None))
        return units, {"rows": rows, "delim": delim, "col": col,
                       "has_header": has_header, "key_col": key_col, "tf": tf}

    def repack(self, doc: Any, tr: dict[str, str], out: Path) -> int:
        rows = doc["rows"]
        if not rows or doc["col"] < 0:
            return 0
        n = 0
        col = doc["col"]
        width = max((len(r) for r in rows), default=0)
        for expr, value in tr.items():
            idx = int(expr[1:])
            if idx >= len(rows):
                continue
            row = rows[idx]
            while len(row) < width:
                row.append("")
            row[col] = value
            n += 1
        buf = io.StringIO()
        csv.writer(buf, delimiter=doc["delim"], lineterminator="\n").writerows(rows)
        out.parent.mkdir(parents=True, exist_ok=True)
        tf = doc.get("tf")
        if tf is not None:
            write_text_detected(out, tf, buf.getvalue())
        else:
            out.write_text(buf.getvalue(), encoding="utf-8")
        return n


def _sniff(text: str) -> str:
    head = text.split("\n", 1)[0]
    return "\t" if head.count("\t") > head.count(",") else ","


def _find(header: list[str], names: tuple[str, ...]) -> int:
    for i, h in enumerate(header):
        if h in names:
            return i
    return -1