import csv
import io
import json
import tempfile
import unittest
from pathlib import Path

from tests.fakes import RETAIL_GOOD, FakeLLM, queue, rule_review
from tests.fixtures import make_retail
from tests.test_engine import Base as EngineBase
from tests.test_engine import spec
from transformer import sinks
from transformer.config import Config
from transformer.sinks import formula_like
from transformer.sources import Source
from transformer.storage import Storage

DANGEROUS = ['=1+1', '=HYPERLINK("http://evil.example","click")', ' =1+1', '\t=1', '\r=1', "+SUM(1+1)", "-2+3+cmd|' /C calc'!A0", "+cmd|' /C calc'!A0", '-HYPERLINK("x")',
             '@SUM(1+1)', "@IMPORTXML(1)", "=", "=cmd"]
HARMLESS = ["-5", "+49 170 1234567", "+49 (0) 170 1234567", "-12.5", "-1,299.00", "2026-11-01", "@alex", "a=b", "x+y", "-", "plain text", "Gift - wrapped (set)", "100%", 5, 5.5, None, ""]


class TestFormulaLike(unittest.TestCase):
    def test_text_a_spreadsheet_would_run_is_recognised(self):
        for v in DANGEROUS:
            self.assertTrue(formula_like(v), repr(v))

    def test_numbers_phone_numbers_handles_and_ordinary_text_are_not(self):
        for v in HARMLESS:
            self.assertFalse(formula_like(v), repr(v))


class TestCsvOutput(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.spec = spec("retail")
        self.rows = [{"id": "A-1", "title": '=HYPERLINK("http://evil.example","click")', "price": 12.5, "stock_quantity": 3},
                     {"id": "A-2", "title": "@alex's set (2 pcs)", "price": 7, "stock_quantity": None},
                     {"id": "A-3", "title": "+SUM(1+1)", "price": 1, "stock_quantity": 1}]

    def write(self, fmt, compression="none"):
        out = self.dir / f"out.{fmt}"
        stats = sinks.write_output(Storage(), str(out), iter([dict(r) for r in self.rows]), self.spec, ["id", "title", "price", "stock_quantity"], fmt, compression)
        return out, stats

    def test_csv_drops_the_values_and_records_them_in_the_extension(self):
        out, stats = self.write("csv")
        rows = list(csv.DictReader(io.StringIO(out.read_text())))
        self.assertEqual([r["title"] for r in rows], ["", "@alex's set (2 pcs)", ""])
        for r in rows:
            for cell in r.values():
                self.assertFalse(formula_like(cell), cell)  # nothing in the file would run, the extension included
        self.assertEqual(json.loads(rows[0]["_extension"]), {"title": {"action": "dropped_formula", "provided": '=HYPERLINK("http://evil.example","click")'}})
        self.assertEqual(rows[1]["_extension"], "")
        self.assertEqual(dict(stats.dropped_formula), {"title": 2})
        self.assertEqual(rows[0]["price"], "12.5")  # the rest of the row is untouched

    def test_other_formats_keep_the_text_because_they_do_not_run_it(self):
        out, stats = self.write("jsonl")
        first = json.loads(out.read_text().splitlines()[0])
        self.assertEqual(first["title"], '=HYPERLINK("http://evil.example","click")')
        self.assertEqual(sum(stats.dropped_formula.values()), 0)


class TestReportedInTheRun(EngineBase):
    def test_the_run_result_counts_dropped_values_per_field(self):
        cat, stock = make_retail(self.tmp / "feeds")
        titles = self.tmp / "feeds" / "c2.csv"  # the catalog with two titles that start like formulas
        lines = cat.read_text(encoding="utf-8").splitlines()
        header, body = lines[0], lines[1:]
        body[0] = body[0].replace(body[0].split(";")[1], "=cmd|' /C calc'!A0", 1)
        body[1] = body[1].replace(body[1].split(";")[1], "-2+3+HYPERLINK(1)", 1)
        titles.write_text("\n".join([header, *body]) + "\n", encoding="utf-8")
        llm = FakeLLM(propose_mapping=queue(RETAIL_GOOD), review_fields=rule_review)
        result = self.engine(llm, Config(sample_size=100, enrich_enabled=False, output_format="csv")).process(
            spec("retail"), {"catalog": Source("catalog", str(titles)), "stock": Source("stock", str(stock))})
        self.assertEqual(result.status, "locked_new")
        self.assertEqual(result.extension_counts.get("title:dropped_formula"), 2)
        out = Path(result.output_path).read_text()
        for row in csv.DictReader(io.StringIO(out)):
            for key, cell in row.items():
                self.assertFalse(formula_like(cell), (key, cell))


if __name__ == "__main__":
    unittest.main()
