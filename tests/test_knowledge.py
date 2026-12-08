import json
import tempfile
import unittest
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch

from guanwei.agent.answer_generator import validated, generate
from guanwei.ingestion.documents import sections, chunks
from guanwei.retrieval.hybrid_search import fuse


class KnowledgeTests(unittest.TestCase):
    def test_overlap(self):
        pieces = list(chunks("abcdefghij", 6, 2))
        self.assertEqual(pieces, ["abcdef", "efghij"])

    def test_contextual_chunking_preserves_heading(self):
        body = "第一段排查连接池超时与慢查询。" * 10
        pieces = list(chunks("# 连接池排障\n" + body, 80, 16))
        self.assertGreaterEqual(len(pieces), 2)
        for piece in pieces:
            self.assertTrue(piece.startswith("# 连接池排障\n"))

    def test_compound_term_tokenization(self):
        from guanwei.storage.knowledge_index import terms
        decoded = [bytes.fromhex(t).decode() for t in terms("systemd-analyze upstream_response_time")]
        self.assertIn("systemd-analyze", decoded)
        self.assertIn("systemd", decoded)
        self.assertIn("analyze", decoded)
        self.assertIn("upstream_response_time", decoded)
        self.assertIn("upstream", decoded)

    def test_fusion(self):
        self.assertEqual(fuse(["a","a","b"], ["b","c"]), ["b","a","c"])

    def test_citations(self):
        for invalid in ("no reference", "wrong [2]", "[0] [1]"):
            with self.assertRaises(ValueError):
                validated(invalid, 1)
        self.assertIn("delta", validated("ok [1]", 1))

    def test_no_hit(self):
        with patch("guanwei.agent.answer_generator.create_client") as client:
            events = list(generate("q", {"sources":[]}))
            self.assertEqual(json.loads(events[1][6:])["type"], "refusal")
            client.assert_not_called()

    @unittest.skipUnless(find_spec("docx"), "optional parser")
    def test_word(self):
        from docx import Document
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "test.docx"
            doc = Document()
            doc.sections[0].header.paragraphs[0].text = "skip"
            doc.add_heading("连接池", 1)
            t = doc.add_table(rows=1, cols=2)
            t.cell(0,0).text = "等待"
            t.cell(0,1).text = "耗时"
            doc.save(path)
            self.assertEqual(list(sections(path)), [("第1节", "# 连接池\n等待 | 耗时")])

    @unittest.skipUnless(find_spec("pdfplumber") and find_spec("reportlab"), "optional PDF fixture")
    def test_pdf(self):
        from reportlab.pdfgen.canvas import Canvas
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "test.pdf"
            c = Canvas(str(path), pagesize=(400,600))
            for n in range(2):
                c.drawString(20,575,"Header")
                c.drawString(20,20,f"Page {n+1}")
                c.rect(50,300,200,40)
                c.line(150,300,150,340)
                c.drawString(60,310,"DNS")
                c.drawString(160,310,"lookup")
                c.showPage()
            c.save()
            self.assertEqual(list(sections(path)), [("第1页","DNS | lookup"),("第2页","DNS | lookup")])
