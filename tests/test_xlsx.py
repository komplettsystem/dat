import csv
import io
import json
import tempfile
import time
import unittest
import zipfile
from datetime import date, datetime
from pathlib import Path

from tests.fakes import RETAIL_GOOD, FakeLLM, queue, rule_review
from tests.fixtures import make_retail
from tests.test_engine import Base as EngineBase
from tests.test_engine import spec
from tests.test_retention import UploadBase
from tests.test_storage import mem, put
from transformer import sinks, xlsx
from transformer.config import Config
from transformer.plans import PlanLimit
from transformer.schemas import ConfigError, check_config
from transformer.sources import Source, read_rows
from transformer.storage import Storage

try:
    import openpyxl
except ImportError:
    openpyxl = None
try:
    import defusedxml  # noqa: F401
except ImportError:
    defusedxml = None


def save(wb, path) -> Path:
    wb.save(path)
    return Path(path)


def table_workbook(path, title_rows=2) -> Path:
    """A workbook as people make them: a cover sheet, a hidden sheet, a title above the table, a blank row, mixed cell types."""
    wb = openpyxl.Workbook()
    cover = wb.active
    cover.title = "Cover"
    cover["A1"] = "Quarterly export"
    hidden = wb.create_sheet("Lookup")
    hidden.sheet_state = "hidden"
    hidden.append(["code", "meaning"])
    hidden.append(["x", "y"])
    ws = wb.create_sheet("Data")
    ws["A1"] = "Q3 stock export, do not edit"
    ws.append([])
    ws.append(["sku", "name", "price", "added", "stamp", "in_stock", None, "name"])
    ws.append(["A-1", "  Red shoe ", 12, date(2026, 11, 1), datetime(2026, 11, 1, 10, 15), True, "ignored", "second"])
    ws.append([None, None, None, None, None, None])
    ws.append(["A-2", "Blue shirt", 12.5, date(2026, 11, 2), datetime(2026, 11, 2, 0, 0), False])
    return save(wb, path)


@unittest.skipUnless(openpyxl, "openpyxl is not installed")
class TestReading(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    def rows(self, path, **options):
        return list(read_rows(Source("s", str(path), Storage(), None, options)))

    def test_the_table_is_found_under_a_title_on_the_first_sheet_that_has_one(self):
        rows = self.rows(table_workbook(self.dir / "w.xlsx"))
        self.assertEqual(len(rows), 2)  # the blank row is skipped; the cover and the hidden sheet are not read
        self.assertEqual(list(rows[0]), ["sku", "name", "price", "added", "stamp", "in_stock", "column_7", "name_2"])  # a blank header cell and a repeated name are named
        self.assertEqual(rows[0], {"sku": "A-1", "name": "  Red shoe ", "price": 12, "added": "2026-11-01", "stamp": "2026-11-01 10:15:00",
                                   "in_stock": True, "column_7": "ignored", "name_2": "second"})
        self.assertEqual(rows[1]["price"], 12.5)
        self.assertEqual((rows[1]["stamp"], rows[1]["column_7"], rows[1]["name_2"]), ("2026-11-02", None, None))  # midnight is a date; a short row is padded
        self.assertIsInstance(rows[0]["price"], int)

    def test_the_customer_can_name_the_sheet_and_the_header_row(self):
        path = table_workbook(self.dir / "w.xlsx")
        self.assertEqual(self.rows(path, sheet="data")[0]["sku"], "A-1")  # case does not matter
        self.assertEqual(self.rows(path, sheet="Data", header_row=3)[0]["sku"], "A-1")
        self.assertEqual(list(self.rows(path, sheet="Lookup")[0]), ["code", "meaning"])  # a hidden sheet can be asked for by name
        with self.assertRaisesRegex(ValueError, r"no sheet 'Nope'; the sheets are \['Cover', 'Lookup', 'Data'\]"):
            self.rows(path, sheet="Nope")
        bad = self.rows(path, sheet="Data", header_row=1)  # row 1 is the title: it becomes a one-column header, and that is what was asked for
        self.assertEqual(list(bad[0]), ["Q3 stock export, do not edit"])

    def test_a_workbook_without_a_table_says_how_to_name_one(self):
        wb = openpyxl.Workbook()
        wb.active["A1"] = "only a title"
        with self.assertRaisesRegex(ValueError, "no sheet with a header row and data under it.*sources.<name>.sheet, header_row"):
            self.rows(save(wb, self.dir / "t.xlsx"))

    def test_header_detection(self):
        row = lambda *v: list(v)
        self.assertEqual(xlsx.find_header([row("Title"), row(), row("a", "b", "c"), row(1, 2, 3)]), 2)
        self.assertEqual(xlsx.find_header([row("Report:", "Q3"), row("a", "b", "c", "d", "e"), row(1, 2, 3, 4, 5)]), 1)  # a two-cell note is not wide enough
        self.assertEqual(xlsx.find_header([row("a", "b"), row(1, 2)]), 0)
        self.assertEqual(xlsx.find_header([row("a", "a", "b"), row("x", "y", "z")]), 1)  # repeated names: not a header, the next row is taken
        self.assertEqual(xlsx.find_header([row(2023, 2024, 2025), row(1, 2, 3)]), 0)  # numeric headers: the first wide row
        self.assertIsNone(xlsx.find_header([row(), row(None, " ")]))
        self.assertEqual(xlsx.headers_of(["a", None, " b ", "a", "", "z", None, None]), ["a", "column_2", "b", "a_2", "column_5", "z"])  # trailing blanks are dropped

    def test_dates_are_text_formulas_have_no_value_unless_excel_saved_one_and_percentages_are_raw(self):
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(["n", "f", "pct"])
        ws.append([1, "=A2*2", 0.25])
        ws["C2"].number_format = "0%"
        rows = self.rows(save(wb, self.dir / "f.xlsx"))
        self.assertEqual(rows, [{"n": 1, "f": None, "pct": 0.25}])  # nothing in the file computed the formula; the cell shows 25% in Excel and holds 0.25

    def test_files_that_are_not_workbooks_are_refused_in_plain_words(self):
        (self.dir / "a.xlsx").write_text("sku,name\n1,2\n")
        with self.assertRaisesRegex(ValueError, "not a valid .xlsx file"):
            self.rows(self.dir / "a.xlsx")
        with zipfile.ZipFile(self.dir / "b.xlsx", "w") as z:
            z.writestr("hello.txt", "x")
        with self.assertRaisesRegex(ValueError, "xl/workbook.xml is missing"):
            self.rows(self.dir / "b.xlsx")
        with self.assertRaisesRegex(ValueError, "wrap it in gzip"):
            list(read_rows(Source("s", put(mem("w.xlsx.gz"), b"x"))))

    def test_a_workbook_that_unpacks_to_too_much_is_refused_before_it_is_read(self):
        path = table_workbook(self.dir / "w.xlsx")
        old, xlsx.MAX_UNPACKED = xlsx.MAX_UNPACKED, 1000
        self.addCleanup(setattr, xlsx, "MAX_UNPACKED", old)
        with self.assertRaisesRegex(ValueError, "unpacks to"):
            self.rows(path)

    @unittest.skipUnless(defusedxml, "defusedxml is not installed")
    def test_an_xml_entity_bomb_inside_a_workbook_is_refused(self):
        path = table_workbook(self.dir / "w.xlsx")
        bomb = ('<?xml version="1.0"?><!DOCTYPE d [<!ENTITY a "aaaaaaaaaa"><!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;"><!ENTITY c "&b;&b;&b;&b;&b;&b;&b;&b;&b;&b;">]>'
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>&c;</t></is></c></row></sheetData></worksheet>')
        out = self.dir / "bomb.xlsx"
        with zipfile.ZipFile(path) as src, zipfile.ZipFile(out, "w") as dst:
            for item in src.infolist():
                dst.writestr(item.filename, bomb if item.filename == "xl/worksheets/sheet3.xml" else src.read(item.filename))
        started = time.time()
        with self.assertRaises(ValueError):
            self.rows(out, sheet="Data")
        self.assertLess(time.time() - started, 5)

    def test_a_workbook_in_cloud_storage_is_read_through_a_temporary_copy(self):
        data = (table_workbook(self.dir / "w.xlsx")).read_bytes()
        rows = list(read_rows(Source("s", put(mem("w.xlsx"), data))))
        self.assertEqual([r["sku"] for r in rows], ["A-1", "A-2"])

    def test_a_plans_row_cap_stops_a_workbook_too(self):
        path = table_workbook(self.dir / "w.xlsx")
        with self.assertRaises(PlanLimit) as cm:
            list(read_rows(Source("s", str(path), Storage(), 1)))
        self.assertEqual(cm.exception.limit, "row_count")


@unittest.skipUnless(openpyxl, "openpyxl is not installed")
class TestWriting(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.spec = spec("retail")

    def write(self, rows, columns=("id", "title", "price", "stock_quantity")):
        out = self.dir / "out.xlsx"
        sinks.write_output(Storage(), str(out), iter(rows), self.spec, list(columns), "xlsx", "none")
        return openpyxl.load_workbook(out)

    def test_cells_are_typed_the_header_is_bold_and_text_is_never_a_formula(self):
        wb = self.write([{"id": "A-1", "title": "=HYPERLINK(\"http://evil.example\",\"click\")", "price": 12.5, "stock_quantity": 3},
                         {"id": "A-2", "title": "@SUM(1+1)", "price": 7, "stock_quantity": None},
                         {"id": "A-3", "title": "a\x00b", "price": 1, "stock_quantity": 1}])
        ws = wb["test_retail"]
        self.assertEqual([c.value for c in ws[1]], ["id", "title", "price", "stock_quantity", "_extension"])
        self.assertTrue(ws["A1"].font.bold)
        self.assertEqual(ws.freeze_panes, "A2")
        self.assertEqual((ws["C2"].value, ws["D2"].value, ws["C2"].data_type, ws["D2"].data_type), (12.5, 3, "n", "n"))
        self.assertEqual(ws["B2"].data_type, "s")  # openpyxl would have written a string starting with = as a formula
        self.assertEqual(ws["B2"].value, '=HYPERLINK("http://evil.example","click")')
        self.assertEqual((ws["B3"].data_type, ws["B3"].value), ("s", "@SUM(1+1)"))
        self.assertIsNone(ws["D3"].value)
        self.assertEqual(ws["B4"].value, "ab")  # a control character Excel cannot hold is dropped

    def test_a_cell_longer_than_excel_allows_is_cut_and_the_cut_is_recorded(self):
        ws = self.write([{"id": "A-1", "title": "x" * 40_000, "price": 1, "stock_quantity": 1}])["test_retail"]
        self.assertEqual(len(ws["B2"].value), xlsx.MAX_CELL_CHARS)
        self.assertEqual(json.loads(ws["E2"].value), {"title": {"action": "truncated", "provided_length": 40_000}})

    def test_more_rows_than_a_sheet_holds_is_an_error_that_names_the_alternative(self):
        old, xlsx.MAX_DATA_ROWS = xlsx.MAX_DATA_ROWS, 3
        self.addCleanup(setattr, xlsx, "MAX_DATA_ROWS", old)
        with self.assertRaisesRegex(ValueError, "parquet or csv"):
            self.write([{"id": f"A-{i}", "title": "t", "price": 1, "stock_quantity": 1} for i in range(5)])
        self.write([{"id": f"A-{i}", "title": "t", "price": 1, "stock_quantity": 1} for i in range(3)])  # exactly the limit is fine

    def test_dates_and_times_are_written_as_dates_in_utc_without_a_zone(self):
        from transformer.schemas import Spec
        import dataclasses
        s = dataclasses.replace(self.spec, fields={**self.spec.fields, "added": {"type": "date"}, "stamp": {"type": "datetime"}})
        out = self.dir / "d.xlsx"
        sinks.write_output(Storage(), str(out), iter([{"added": "2026-11-01", "stamp": "2026-11-01T10:15:00+02:00"}]), s, ["added", "stamp"], "xlsx", "none")
        ws = openpyxl.load_workbook(out).active
        self.assertEqual((ws["A2"].value, ws["B2"].value), (datetime(2026, 11, 1), datetime(2026, 11, 1, 8, 15)))
        self.assertTrue("d" in ws["A2"].number_format.lower() and "h" in ws["B2"].number_format.lower())


@unittest.skipUnless(openpyxl, "openpyxl is not installed")
class TestEndToEnd(EngineBase):
    def feeds(self):
        """The retail catalog as a workbook with a title above the table, and the stock list as csv."""
        cat, stock = make_retail(self.tmp / "feeds")
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Catalog"
        ws["A1"] = "Shop export"
        ws.append([])
        with open(cat, newline="", encoding="utf-8") as f:
            for row in csv.reader(f, delimiter=";"):
                ws.append(row)
        path = save(wb, self.tmp / "feeds" / "catalog.xlsx")
        return path, stock

    def sources(self, path, stock):
        return {"catalog": Source("catalog", str(path)), "stock": Source("stock", str(stock))}

    def test_a_workbook_is_mapped_locked_and_reused_like_any_other_file(self):
        path, stock = self.feeds()
        llm = FakeLLM(propose_mapping=queue(RETAIL_GOOD), review_fields=rule_review)
        first = self.engine(llm).process(spec("retail"), self.sources(path, stock))
        self.assertEqual((first.status, first.rows_out), ("locked_new", 600))
        again = self.engine(llm).process(spec("retail"), self.sources(path, stock))
        self.assertEqual(again.status, "reused")
        self.assertEqual([t for t, _ in llm.payloads].count("propose_mapping"), 1)  # the second file cost no mapping call

    def test_the_output_can_be_a_workbook_that_reads_back(self):
        path, stock = self.feeds()
        llm = FakeLLM(propose_mapping=queue(RETAIL_GOOD), review_fields=rule_review)
        result = self.engine(llm, Config(sample_size=100, enrich_enabled=False, output_format="xlsx")).process(spec("retail"), self.sources(path, stock))
        self.assertEqual(result.status, "locked_new")
        self.assertTrue(result.output_path.endswith("/catalog.xlsx"))  # named after the first input
        book = openpyxl.load_workbook(result.output_path)
        self.assertEqual((book.properties.title, book.properties.subject), ("catalog.xlsx, stock.csv", "test_retail"))  # where it came from, and the layout
        ws = book.active
        self.assertEqual(ws.max_row, 601)
        self.assertEqual([c.value for c in ws[1]][:3], ["id", "title", "price"])
        self.assertEqual(ws["C2"].data_type, "n")

    def test_the_customers_rules_pick_the_sheet_and_the_header_row(self):
        path, stock = self.feeds()
        wb = openpyxl.load_workbook(path)
        wb.create_sheet("Notes", 0).append(["sku", "x"])  # a first sheet that looks like a table but is not the catalog
        save(wb, path)
        sources = {"catalog": Source("catalog", str(path), Storage(), None, {"sheet": "Catalog", "header_row": 3}), "stock": Source("stock", str(stock))}
        llm = FakeLLM(propose_mapping=queue(RETAIL_GOOD), review_fields=rule_review)
        self.assertEqual(self.engine(llm).process(spec("retail"), sources).rows_out, 600)


class TestRulesAndNames(unittest.TestCase):
    def test_sheet_and_header_row_are_checked_in_the_customer_rules(self):
        import shutil
        from tests.test_engine import TEST_CONFIG
        with tempfile.TemporaryDirectory() as t:
            cfg = Path(t) / "config"
            shutil.copytree(TEST_CONFIG, cfg)
            path = cfg / "customers" / "acme.json"
            data = json.loads(path.read_text())
            for bad in ({"catalog": {"sheet": 3}}, {"catalog": {"header_row": 0}}, {"catalog": {"header_row": "3"}}, {"catalog": {"header_row": True}}):
                path.write_text(json.dumps(dict(data, sources=bad)))
                self.assertTrue(any("sources.catalog" in e for e in check_config(cfg)), bad)
            path.write_text(json.dumps(dict(data, sources={"catalog": {"sheet": "Data", "header_row": 3, "notes": "x"}})))
            self.assertEqual(check_config(cfg), [])


@unittest.skipUnless(openpyxl, "openpyxl is not installed")
class TestWorkbooksThroughTheService(UploadBase):
    def test_a_workbook_is_uploaded_over_mcp_run_and_its_result_fetched_as_base64(self):
        import asyncio
        import base64
        try:
            from transformer.mcp_server import build_server
        except ImportError:
            self.skipTest("mcp is not installed")
        wb = openpyxl.Workbook()
        ws = wb.active
        ws["A1"] = "Shop export"
        ws.append([])
        with open(self.feeds / "catalog.csv", newline="", encoding="utf-8") as f:
            for row in csv.reader(f, delimiter=";"):
                ws.append(row)
        book = io.BytesIO()
        wb.save(book)
        self.job_file.write_text(json.dumps(dict(self.job, sources={"catalog": "upload://catalog.xlsx", "stock": "upload://stock.csv"})))
        server = build_server(self.svc, customer="acme")
        asyncio.run(server.call_tool("upload_base64", {"name": "catalog.xlsx", "data_base64": base64.b64encode(book.getvalue()).decode()}))
        asyncio.run(server.call_tool("upload_text", {"name": "stock.csv", "content": (self.feeds / "stock.csv").read_text()}))
        ran = asyncio.run(server.call_tool("run_job", {"job": "acme_catalog"}))
        self.assertIn("locked_new", str(ran))
        got = asyncio.run(server.call_tool("get_output_base64", {"name": "catalog.jsonl"}))
        text = base64.b64decode(json.loads(got.content[0].text)["data_base64"]).decode() if hasattr(got, "content") else ""
        self.assertEqual(len(text.splitlines()), 600)
        with self.assertRaises(Exception):
            asyncio.run(server.call_tool("get_output_base64", {"name": "catalog.jsonl", "max_bytes": 10}))
        with self.assertRaises(Exception):
            asyncio.run(server.call_tool("upload_base64", {"name": "x.xlsx", "data_base64": "AAAA!!!!"}))

    def test_an_old_excel_file_is_refused_at_upload_with_the_reason(self):
        with self.assertRaisesRegex(ValueError, "save the sheet as .xlsx"):
            self.svc.upload_path("acme", "old.xls")
        self.assertTrue(str(self.svc.upload_path("acme", "new.xlsx")).endswith("new.xlsx"))


if __name__ == "__main__":
    unittest.main()
