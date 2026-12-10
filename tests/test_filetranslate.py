"""文件翻译页回归：类型路由、分批、Word / TXT / PDF 回写。

不依赖模型、网络或真实窗口。
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from app import filetranslate as ft  # noqa: E402


class _StubService:
    """只加前缀，便于断言段落数量与顺序。"""

    def __init__(self):
        self.calls: list[list[str]] = []

    def translate(self, texts, target="zh"):
        self.calls.append(list(texts))
        return [f"[{target}]{t}" for t in texts]


class TestRouting(unittest.TestCase):
    def test_kind_of(self):
        self.assertEqual(ft.kind_of("a.DOCX"), "doc")
        self.assertEqual(ft.kind_of("a.md"), "doc")
        self.assertEqual(ft.kind_of("a.txt"), "doc")
        self.assertEqual(ft.kind_of("a.PDF"), "pdf")
        self.assertEqual(ft.kind_of("a.png"), "image")
        self.assertEqual(ft.kind_of("a.JPEG"), "image")
        self.assertEqual(ft.kind_of("a.zip"), "")

    def test_output_path_keeps_name_and_lang(self):
        out = ft.output_path(Path("C:/docs/report.docx"), Path("/tmp/out"), "zh")
        self.assertEqual(out.name, "report_zh.docx")
        self.assertEqual(out.parent, Path("/tmp/out"))
        used = {out.name}
        again = ft.output_path(Path("C:/other/report.docx"), Path("/tmp/out"),
                               "zh", used)
        self.assertEqual(again.name, "report_2_zh.docx")

    def test_split_text_restores_original(self):
        text = ("First sentence. Second sentence! Third one? " * 12) + "末尾。"
        chunks = ft.split_text(text, limit=60)
        self.assertGreater(len(chunks), 1)
        self.assertEqual("".join(chunks), text)
        self.assertTrue(all(len(c) <= 60 for c in chunks))

    def test_translate_lines_respects_batch_and_cancel(self):
        svc = _StubService()
        seen = []
        result = ft.translate_lines(
            svc, [str(i) for i in range(10)], "zh",
            on_progress=lambda d, t: seen.append((d, t)), batch=4)
        self.assertEqual(len(result), 10)
        self.assertEqual([len(c) for c in svc.calls], [4, 4, 2])
        self.assertEqual(seen[-1], (10, 10))
        with self.assertRaises(ft.Cancelled):
            ft.translate_lines(svc, ["x"], "zh", cancelled=lambda: True)


class TestDocumentWriteBack(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.svc = _StubService()

    def tearDown(self):
        self.tmp.cleanup()

    def test_docx_paragraphs_and_table(self):
        from docx import Document
        src = self.dir / "sample.docx"
        doc = Document()
        doc.add_heading("Release Notes", 0)
        doc.add_paragraph("First line. Second line.")
        table = doc.add_table(rows=1, cols=2)
        table.cell(0, 0).text = "Master Volume"
        table.cell(0, 1).text = "Save and Exit"
        doc.save(str(src))

        out = self.dir / "out.docx"
        info = ft.translate_doc(src, out, self.svc, "zh")
        self.assertEqual(info["paragraphs"], 4)   # 标题 + 正文 + 两个单元格
        back = Document(str(out))
        texts = [p.text for p in back.paragraphs]
        self.assertTrue(any(t.startswith("[zh]Release Notes") for t in texts))
        self.assertTrue(any(t.startswith("[zh]First line") for t in texts))
        cells = [c.text for row in back.tables[0].rows for c in row.cells]
        self.assertIn("[zh]Master Volume", cells)
        self.assertIn("[zh]Save and Exit", cells)

    def test_txt_roundtrip_keeps_blank_lines(self):
        src = self.dir / "notes.txt"
        src.write_text("Hello world.\n\nSecond line.\n", encoding="utf-8")
        out = self.dir / "notes_zh.txt"
        ft.translate_doc(src, out, self.svc, "zh")
        self.assertEqual(
            out.read_text("utf-8"),
            "[zh]Hello world.\n\n[zh]Second line.\n",
        )

    def test_gbk_input(self):
        src = self.dir / "gbk.txt"
        src.write_bytes("中文原文".encode("gbk"))
        out = self.dir / "gbk_zh.txt"
        ft.translate_doc(src, out, self.svc, "zh")
        self.assertEqual(out.read_text("utf-8"), "[zh]中文原文")


class TestPdfWriteBack(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.svc = _StubService()

    def tearDown(self):
        self.tmp.cleanup()

    def test_pdf_lines_replaced(self):
        import pymupdf
        src = self.dir / "sample.pdf"
        doc = pymupdf.open()
        page = doc.new_page(width=300, height=200)
        page.insert_text((40, 60), "Hello PDF world", fontsize=14)
        page.insert_text((40, 100), "Second line here", fontsize=14)
        doc.save(str(src))
        doc.close()

        out = self.dir / "sample_zh.pdf"
        info = ft.translate_pdf(src, out, self.svc, "zh")
        self.assertEqual(info["paragraphs"], 2)
        text = pymupdf.open(str(out))[0].get_text()
        # 译文比原文长时 insert_textbox 会按行宽折行，拼掉换行再比对
        flat = text.replace("\n", "")
        self.assertIn("[zh]Hello PDF", flat)
        self.assertIn("world", flat)
        self.assertIn("[zh]Second line", flat)
        self.assertIn("here", flat)
        # 原文只应作为译文的一部分出现一次；出现两次说明遮盖后原文字还在
        self.assertEqual(flat.count("Hello PDF world"), 1)

    def test_pdf_table_cells_replaced(self):
        import pymupdf

        src = self.dir / "table.pdf"
        doc = pymupdf.open()
        page = doc.new_page(width=420, height=260)
        xs, ys = [40, 200, 380], [40, 120, 200]
        for x in xs:
            page.draw_line((x, ys[0]), (x, ys[-1]), width=0.8)
        for y in ys:
            page.draw_line((xs[0], y), (xs[-1], y), width=0.8)
        for r, row in enumerate([["Name", "Qty"], ["Apple", "2"]]):
            for c, txt in enumerate(row):
                page.insert_text((xs[c] + 8, ys[r] + 26), txt, fontsize=11)
        doc.save(str(src))
        doc.close()

        out = self.dir / "table_zh.pdf"
        info = ft.translate_pdf(src, out, self.svc, "zh")
        self.assertEqual(info["tables"], 1)
        self.assertGreaterEqual(info["segments"], 3)   # 3 个文本格 + 数字格不译

        back = pymupdf.open(str(out))
        try:
            text = back[0].get_text()
            self.assertIn("[zh]Name", text)
            self.assertIn("[zh]Qty", text)
            self.assertIn("[zh]Apple", text)
            # 框线必须还在：3 竖 + 3 横
            lines = [it for d in back[0].get_drawings()
                     for it in d["items"] if it[0] == "l"]
            self.assertGreaterEqual(len(lines), 6)
        finally:
            back.close()

    def test_image_table_cells_grouped(self):
        import cv2
        import numpy as np

        from app.docparse import paragraphs, parse_image

        img = np.full((260, 620, 3), 255, np.uint8)
        xs, ys = [40, 300, 600], [40, 150, 240]
        for x in xs:
            cv2.line(img, (x, ys[0]), (x, ys[-1]), (0, 0, 0), 2)
        for y in ys:
            cv2.line(img, (xs[0], y), (xs[-1], y), (0, 0, 0), 2)
        for r, row in enumerate([["Name", "Qty"], ["Apple", "2"]]):
            for c, txt in enumerate(row):
                cv2.putText(img, txt, (xs[c] + 12, ys[r] + 60),
                            cv2.FONT_HERSHEY_SIMPLEX, 1.0, (0, 0, 0), 2, cv2.LINE_AA)
        png = self.dir / "table.png"
        cv2.imwrite(str(png), img)

        parsed = parse_image(png)
        page = parsed.pages[0]
        self.assertEqual(len(page.tables), 1)
        table = page.tables[0]
        self.assertEqual((table.rows, table.cols), (2, 2))
        texts = [c.text for c in table.cells]
        self.assertIn("Name", texts)
        self.assertIn("Apple", texts)
        # 表格里的文字不能再出现在段落层，否则会重复翻译
        self.assertNotIn("Name", [p.text for p in paragraphs(parsed)])

    def test_pdf_without_text_layer_reports(self):
        import pymupdf
        src = self.dir / "blank.pdf"
        doc = pymupdf.open()
        doc.new_page(width=200, height=200)
        doc.save(str(src))
        doc.close()
        out = self.dir / "blank_zh.pdf"
        with self.assertRaises(ValueError) as ctx:
            ft.translate_pdf(src, out, self.svc, "zh")
        # 空白页会走 OCR，仍然识别不到字时才报错
        self.assertIn("没有可翻译的文字", str(ctx.exception))

    def test_scanned_pdf_falls_back_to_ocr(self):
        import cv2
        import numpy as np
        import pymupdf

        img = np.full((240, 720, 3), 255, np.uint8)
        cv2.putText(img, "Scanned Page", (30, 100), cv2.FONT_HERSHEY_SIMPLEX,
                    1.4, (10, 10, 10), 3, cv2.LINE_AA)
        png = self.dir / "scan.png"
        cv2.imwrite(str(png), img)

        src = self.dir / "scan.pdf"
        doc = pymupdf.open()
        page = doc.new_page(width=720, height=240)
        page.insert_image(pymupdf.Rect(0, 0, 720, 240), filename=str(png))
        doc.save(str(src))
        doc.close()

        out = self.dir / "scan_zh.pdf"
        info = ft.translate_pdf(src, out, self.svc, "zh")
        self.assertEqual(info["scanned_pages"], 1)
        self.assertGreater(info["paragraphs"], 0)
        back = pymupdf.open(str(out))
        try:
            self.assertIn("[zh]", back[0].get_text())
            self.assertEqual(len(back[0].get_images()), 1)   # 原图仍在
        finally:
            back.close()

    def test_image_roundtrip(self):
        import cv2
        import numpy as np

        img = np.full((220, 760, 3), 250, np.uint8)
        cv2.putText(img, "Open Settings", (30, 90), cv2.FONT_HERSHEY_SIMPLEX,
                    1.3, (20, 20, 20), 3, cv2.LINE_AA)
        src = self.dir / "shot.png"
        cv2.imwrite(str(src), img)

        out = self.dir / "shot_zh.png"
        info = ft.translate_image(src, out, self.svc, "zh")
        self.assertEqual(info["paragraphs"], 1)
        back = cv2.imdecode(np.fromfile(str(out), dtype=np.uint8), cv2.IMREAD_COLOR)
        self.assertIsNotNone(back)
        self.assertEqual(back.shape[:2], img.shape[:2])


class TestFilePage(unittest.TestCase):
    """界面层：拖放 / 点选 / 队列 / 完成后可打开。"""

    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        from PySide6.QtCore import QUrl, QMimeData
        from PySide6.QtGui import QDropEvent
        from PySide6.QtCore import QPointF, Qt
        from app.ui_files import FilesPage

        self.QUrl = QUrl
        self.QDropEvent = QDropEvent
        self.QMimeData = QMimeData
        self.QPointF = QPointF
        self.Qt = Qt
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.service = _StubService()
        self.cfg = {"file_output_dir": str(self.dir / "out")}
        self.page = FilesPage(
            self.service, None, lambda: "zh", self.cfg)

    def tearDown(self):
        self.page.shutdown()
        self.tmp.cleanup()

    def _files(self):
        docx = self.dir / "a.docx"
        docx.write_bytes(b"")
        pdf = self.dir / "b.pdf"
        pdf.write_bytes(b"")
        bad = self.dir / "c.zip"
        bad.write_bytes(b"")
        return docx, pdf, bad

    def _drop(self, panel, paths):
        mime = self.QMimeData()
        mime.setUrls([self.QUrl.fromLocalFile(str(p)) for p in paths])
        event = self.QDropEvent(
            self.QPointF(1, 1), self.Qt.CopyAction, mime,
            self.Qt.LeftButton, self.Qt.NoModifier)
        panel.drop.dropEvent(event)

    def test_drag_and_pick_filter_by_type(self):
        docx, pdf, bad = self._files()
        panel = self.page.panel
        self.assertIs(panel.stack.currentWidget(), panel.empty)
        self._drop(panel, [docx, pdf, bad])       # 同一窗口自动分流
        self.assertIs(panel.stack.currentWidget(), panel.list)
        self.assertEqual(len(panel.paths()), 2)
        self._drop(panel, [docx])                 # 重复不收
        self.assertEqual(len(panel.paths()), 2)

        with mock.patch("app.ui_files.QFileDialog.getOpenFileNames",
                        return_value=([str(docx), str(pdf)], "")):
            self.page._choose()
        self.assertEqual(len(panel.paths()), 2)

    def test_image_joins_queue(self):
        img = self.dir / "shot.png"
        img.write_bytes(b"")
        self._drop(self.page.panel, [img])
        self.assertEqual(len(self.page.panel.paths()), 1)

    def test_queue_runs_to_completion(self):
        import pymupdf
        from docx import Document

        docx = self.dir / "a.docx"
        Document().save(str(docx))
        pdf = self.dir / "b.pdf"
        d = pymupdf.open()
        p = d.new_page(width=300, height=200)
        p.insert_text((40, 60), "Hello world", fontsize=14)
        d.save(str(pdf))
        d.close()

        self._drop(self.page.panel, [docx, pdf])
        self.page._start()
        deadline = time.time() + 15
        while self.page._thread is not None and time.time() < deadline:
            self.app.processEvents()
            time.sleep(0.02)
        self.app.processEvents()
        self.assertIsNone(self.page._thread)
        self.assertTrue((self.dir / "out" / "a_zh.docx").exists())
        self.assertTrue((self.dir / "out" / "b_zh.pdf").exists())
        self.assertTrue(self.page.go_btn.isEnabled())
        self.assertEqual(self.page._all_files(), [])   # 完成的不再重复跑

        # 同一文件再拖一次 = 重译，不新增条目
        self._drop(self.page.panel, [docx])
        self.assertEqual(len(self.page.panel.items), 2)
        self.assertEqual(self.page._all_files(), [str(docx.resolve())])


if __name__ == "__main__":
    unittest.main()
