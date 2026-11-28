from __future__ import annotations

import tempfile
import unittest
import zipfile
import os
from pathlib import Path

import fitz
from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from lxml import etree
from openpyxl import Workbook
from PIL import Image, ImageDraw
from pptx import Presentation

import docs_tool


class DocsToolTests(unittest.TestCase):
    def test_fill_preserves_table_header_and_split_placeholder(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            template = root / "template.docx"
            output = root / "filled.docx"
            doc = Document()
            paragraph = doc.add_paragraph()
            paragraph.add_run("{{na")
            paragraph.add_run("me}}")
            table = doc.add_table(rows=1, cols=1)
            table.cell(0, 0).text = "ID: {{id}}"
            doc.sections[0].header.paragraphs[0].text = "Header {{name}}"
            doc.save(template)

            result = docs_tool.fill_docx(str(template), str(output), {"name": "Alice", "id": "42"})
            self.assertEqual(result["unresolved"], [])
            self.assertEqual(result["unusedKeys"], [])
            filled = Document(output)
            self.assertEqual(filled.paragraphs[0].text, "Alice")
            self.assertEqual(filled.tables[0].cell(0, 0).text, "ID: 42")
            self.assertEqual(filled.sections[0].header.paragraphs[0].text, "Header Alice")

    def test_fill_replaces_only_placeholder_span_and_preserves_run_formatting(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            template = root / "template.docx"
            output = root / "filled.docx"
            doc = Document()
            paragraph = doc.add_paragraph()
            before = paragraph.add_run("Before ")
            before.underline = True
            start = paragraph.add_run("B{{na")
            start.bold = True
            end = paragraph.add_run("me}}I")
            end.italic = True
            after = paragraph.add_run(" after")
            after.underline = True
            doc.save(template)

            docs_tool.fill_docx(str(template), str(output), {"name": "Alice"})

            filled = Document(output)
            runs = filled.paragraphs[0].runs
            self.assertEqual([run.text for run in runs], ["Before ", "BAlice", "I", " after"])
            self.assertTrue(runs[0].underline)
            self.assertTrue(runs[1].bold)
            self.assertTrue(runs[2].italic)
            self.assertTrue(runs[3].underline)

    def test_fill_supports_unicode_placeholder_keys_split_across_runs(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            template = root / "template.docx"
            output = root / "filled.docx"
            doc = Document()
            paragraph = doc.add_paragraph("申请人：")
            start = paragraph.add_run("{{姓")
            start.bold = True
            end = paragraph.add_run("名}}，城市：{{城市}}，未填：{{部门}}")
            end.italic = True
            doc.save(template)

            result = docs_tool.fill_docx(
                str(template),
                str(output),
                {"姓名": "张三", "城市": "上海"},
            )

            self.assertEqual(result["usedKeys"], ["城市", "姓名"])
            self.assertEqual(result["unresolved"], ["部门"])
            filled = Document(output)
            self.assertEqual(filled.paragraphs[0].text, "申请人：张三，城市：上海，未填：{{部门}}")
            self.assertTrue(filled.paragraphs[0].runs[1].bold)
            self.assertTrue(filled.paragraphs[0].runs[2].italic)

    def test_fill_preserves_hyperlink_and_unaffected_text_across_hyperlink_boundary(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            template = root / "template.docx"
            output = root / "filled.docx"
            doc = Document()
            paragraph = doc.add_paragraph("Open ")
            relationship = paragraph.part.relate_to(
                "https://example.com",
                "http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink",
                is_external=True,
            )
            hyperlink = OxmlElement("w:hyperlink")
            hyperlink.set(qn("r:id"), relationship)
            hyperlink_run = OxmlElement("w:r")
            hyperlink_properties = OxmlElement("w:rPr")
            hyperlink_properties.append(OxmlElement("w:b"))
            hyperlink_text = OxmlElement("w:t")
            hyperlink_text.text = "{{li"
            hyperlink_run.append(hyperlink_properties)
            hyperlink_run.append(hyperlink_text)
            hyperlink.append(hyperlink_run)
            paragraph._p.append(hyperlink)
            suffix = paragraph.add_run("nk}} tail")
            suffix.italic = True
            doc.save(template)

            docs_tool.fill_docx(str(template), str(output), {"link": "Example"})

            with zipfile.ZipFile(output) as archive:
                document = etree.fromstring(archive.read("word/document.xml"))
                hyperlinks = document.xpath(".//w:hyperlink", namespaces=docs_tool.NS)
                self.assertEqual(len(hyperlinks), 1)
                self.assertEqual("".join(hyperlinks[0].xpath(".//w:t/text()", namespaces=docs_tool.NS)), "Example")
                hyperlink_run_properties = hyperlinks[0].xpath(".//w:rPr/w:b", namespaces=docs_tool.NS)
                self.assertEqual(len(hyperlink_run_properties), 1)
                paragraph_texts = document.xpath(".//w:body/w:p[1]//w:t/text()", namespaces=docs_tool.NS)
                self.assertEqual("".join(paragraph_texts), "Open Example tail")
                italic_suffix = document.xpath(".//w:body/w:p[1]/w:r[w:rPr/w:i]/w:t/text()", namespaces=docs_tool.NS)
                self.assertEqual(italic_suffix, [" tail"])

    def test_fill_refuses_existing_output_without_modifying_it(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            template = root / "template.docx"
            output = root / "filled.docx"
            Document().save(template)
            output.write_bytes(b"keep-me")

            with self.assertRaises(FileExistsError):
                docs_tool.fill_docx(str(template), str(output), {})

            self.assertEqual(output.read_bytes(), b"keep-me")

    @unittest.skipUnless(os.name == "nt", "Windows dangling-symlink behavior")
    def test_fill_refuses_dangling_output_symlink(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            template = root / "template.docx"
            output = root / "filled.docx"
            Document().save(template)
            try:
                output.symlink_to(root / "missing-target.docx")
            except OSError as error:
                self.skipTest(f"symlink creation unavailable: {error}")

            with self.assertRaises(FileExistsError):
                docs_tool.fill_docx(str(template), str(output), {})

            self.assertTrue(output.is_symlink())

    def test_fill_failure_removes_same_directory_temporary_file(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            template = root / "broken.docx"
            output = root / "filled.docx"
            template.write_bytes(b"not-a-zip")

            with self.assertRaises(zipfile.BadZipFile):
                docs_tool.fill_docx(str(template), str(output), {})

            self.assertFalse(output.exists())
            self.assertEqual(list(root.glob(f".{output.name}.*.tmp")), [])

    def test_fill_failure_removes_nested_directories_created_for_output(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            template = root / "broken.docx"
            output_parent = root / "new" / "nested"
            output = output_parent / "filled.docx"
            template.write_bytes(b"not-a-zip")

            with self.assertRaises(zipfile.BadZipFile):
                docs_tool.fill_docx(str(template), str(output), {})

            self.assertFalse(output.exists())
            self.assertFalse(output_parent.exists())
            self.assertFalse((root / "new").exists())

    def test_scanned_pdf_uses_local_ocr(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            image_path = root / "scan.png"
            pdf_path = root / "scan.pdf"
            image = Image.new("RGB", (1000, 300), "white")
            ImageDraw.Draw(image).text((80, 100), "SCANNED DOCUMENT 12345", fill="black")
            image.save(image_path)
            pdf = fitz.open()
            page = pdf.new_page(width=1000, height=300)
            page.insert_image(page.rect, filename=str(image_path))
            pdf.save(pdf_path)
            pdf.close()

            result = docs_tool.read_pdf(pdf_path, True, None)
            self.assertEqual(result["pages"][0]["method"], "rapidocr")
            self.assertIn("12345", result["pages"][0]["text"])

            with self.assertRaisesRegex(ValueError, "max_pages"):
                docs_tool.read_pdf(pdf_path, False, 0)

    def test_read_file_keeps_all_supported_office_formats_and_pptx_read_only(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)

            docx_path = root / "sample.docx"
            document = Document()
            document.add_paragraph("DOCX text")
            document.save(docx_path)

            workbook = Workbook()
            workbook.active["A1"] = "sheet value"
            xlsx_path = root / "sample.xlsx"
            xlsm_path = root / "sample.xlsm"
            workbook.save(xlsx_path)
            workbook.save(xlsm_path)
            workbook.close()

            pptx_path = root / "sample.pptx"
            presentation = Presentation()
            slide = presentation.slides.add_slide(presentation.slide_layouts[5])
            slide.shapes.title.text = "Slide title"
            presentation.save(pptx_path)

            self.assertEqual(docs_tool.read_file({"path": str(docx_path)})["kind"], "docx")
            self.assertEqual(docs_tool.read_file({"path": str(xlsx_path)})["kind"], "workbook")
            self.assertEqual(docs_tool.read_file({"path": str(xlsm_path)})["kind"], "workbook")
            pptx = docs_tool.read_file({"path": str(pptx_path)})
            self.assertEqual(pptx["kind"], "pptx-read-only")
            self.assertIn("Slide title", pptx["slides"][0]["text"])

    def test_workbook_read_is_bounded_and_can_select_one_sheet(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            workbook_path = root / "bounded.xlsx"
            workbook = Workbook()
            first = workbook.active
            first.title = "Summary"
            for row in range(1, 1003):
                first.cell(row=row, column=1, value=f"row-{row}")
            first.cell(row=1, column=102, value="far-column")
            detail = workbook.create_sheet("明细")
            detail.append(["a", "b", "c"])
            detail.append([1, 2, 3])
            detail.append([4, 5, 6])
            workbook.save(workbook_path)
            workbook.close()

            default = docs_tool.read_file({"path": str(workbook_path)})
            summary = default["sheets"][0]
            self.assertEqual(default["availableSheets"], ["Summary", "明细"])
            self.assertEqual(default["limits"], {"maxRows": 1000, "maxColumns": 100})
            self.assertEqual(summary["maxRow"], 1002)
            self.assertEqual(summary["maxColumn"], 102)
            self.assertEqual(summary["rowsRead"], 1000)
            self.assertEqual(summary["columnsRead"], 100)
            self.assertTrue(summary["truncatedRows"])
            self.assertTrue(summary["truncatedColumns"])

            selected = docs_tool.read_file({
                "path": str(workbook_path),
                "sheet": "明细",
                "max_rows": 2,
                "max_columns": 2,
            })
            self.assertEqual(selected["selectedSheet"], "明细")
            self.assertEqual(len(selected["sheets"]), 1)
            self.assertEqual(selected["sheets"][0]["rows"], [["a", "b"], [1, 2]])
            self.assertTrue(selected["sheets"][0]["truncatedRows"])
            self.assertTrue(selected["sheets"][0]["truncatedColumns"])

            with self.assertRaisesRegex(ValueError, "worksheet not found"):
                docs_tool.read_file({"path": str(workbook_path), "sheet": "不存在"})


if __name__ == "__main__":
    unittest.main()
