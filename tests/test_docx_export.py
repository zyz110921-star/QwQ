"""Validate the browser-side .docx exporter with a real ZIP/OOXML parser."""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

NODE = shutil.which("node")

NODE_SCRIPT = r"""
const fs = require("fs");
const path = require("path");
const root = process.argv[1];
const out = process.argv[2];
const api = require(path.join(root, "src/web/static/docx_export.js"));
function text(value) { return { nodeType: 3, textContent: value }; }
function el(tag, children) { return { nodeType: 1, tagName: tag, childNodes: children || [] }; }
const body = el("DIV", [
  el("H3", [text("语文教案：春")]),
  el("P", [text("教学目标："), el("STRONG", [text("掌握"), text("生字")])]),
  el("UL", [el("LI", [text("朗读课文")]), el("LI", [text("理解"), el("STRONG", [text("诗意")])])]),
  el("OL", [el("LI", [text("导入")]), el("LI", [text("讲授")])]),
  el("TABLE", [
    el("TR", [el("TH", [text("环节")]), el("TH", [text("时间")])]),
    el("TR", [el("TD", [text("导入")]), el("TD", [text("5 分钟")])]),
  ]),
  el("P", [text("第一行"), el("BR", []), text("第二行")]),
]);
fs.writeFileSync(out, Buffer.from(api.buildDocx(body)));
"""


@unittest.skipUnless(NODE, "node is required for the docx export test")
class DocxExportTest(unittest.TestCase):
    def test_builds_valid_docx_that_opens_as_ooxml(self) -> None:
        with tempfile.TemporaryDirectory(prefix="qwq-docx-test-") as tmp:
            out = Path(tmp) / "lesson.docx"
            subprocess.run(
                [NODE, "-e", NODE_SCRIPT, str(PROJECT_ROOT), str(out)],
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertTrue(out.is_file())
            self.assertGreater(out.stat().st_size, 500)
            with zipfile.ZipFile(out) as archive:
                self.assertIsNone(archive.testzip())
                names = set(archive.namelist())
                self.assertIn("[Content_Types].xml", names)
                self.assertIn("_rels/.rels", names)
                self.assertIn("word/document.xml", names)
                ET.fromstring(archive.read("[Content_Types].xml"))
                ET.fromstring(archive.read("_rels/.rels"))
                document = archive.read("word/document.xml").decode("utf-8")
                tree = ET.fromstring(document)

        ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
        texts = "".join(node.text or "" for node in tree.findall(".//w:t", ns))
        for expected in (
            "语文教案：春",
            "教学目标：掌握生字",
            "朗读课文",
            "理解诗意",
            "导入",
            "讲授",
            "环节",
            "时间",
            "5 分钟",
            "第一行",
            "第二行",
        ):
            self.assertIn(expected, texts)
        self.assertIn("• 朗读课文", texts)
        self.assertIn("1. 导入", texts)
        self.assertTrue(tree.findall(".//w:tbl", ns))
        self.assertTrue(tree.findall(".//w:b", ns))
        self.assertTrue(tree.findall(".//w:br", ns))
        self.assertGreater(len(tree.findall(".//w:p", ns)), 8)
        self.assertNotIn("http://", "".join(archive.namelist()))  # no external parts


if __name__ == "__main__":
    unittest.main()
