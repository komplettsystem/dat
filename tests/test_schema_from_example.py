import csv
import gzip
import json
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path

from tests.test_engine import TEST_CONFIG
from transformer.schema_from_example import SAMPLE_ROWS, draft_schema, field_name, guess_type, read_example
from transformer.schemas import ConfigError, check_own_schema
from transformer.storage import Storage

try:
    import openpyxl
except ImportError:
    openpyxl = None


class Files(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    def draft(self, path, name="mine", kind="leads"):
        columns, rows = read_example(Storage(), str(path))
        out = draft_schema(columns, rows, name, kind)
        check_own_schema(TEST_CONFIG, out["schema"])  # a draft is always something the service accepts
        return out

    def types(self, out):
        return {c["from"]: c["type"] for c in out["columns"]}


class TestTypes(unittest.TestCase):
    def test_a_column_gets_the_type_every_filled_value_looks_like(self):
        for values, expected in ((["1", "22", "-3"], "integer"), (["1", "2.5"], "number"), (["1,5", "2,25"], "number"), (["1.234,56"], "number"),
                                 (["15.00 USD", "9 EUR"], "money"), (["true", "False"], "boolean"), (["2026-12-01"], "date"),
                                 (["2026-12-01T10:15:00Z", "2026-12-01 10:15"], "datetime"), (["https://a.example/x", "http://b.example"], "url"),
                                 (['["a","b"]', '{"k": 1}'], "json"), ([1, 2, 3], "integer"), ([1.0, 2.0], "integer"), ([1, 2.5], "number"),
                                 ([True, False], "boolean"), ([datetime(2026, 1, 1, 10, 0)], "datetime"), ([date(2026, 1, 1)], "date"),
                                 (["a", "b"], "string"), (["1", "a"], "string"), (["", None], "string"), ([], "string")):
            with self.subTest(values=values):
                self.assertEqual(guess_type(values), expected)

    def test_identifiers_and_lookalikes_stay_text(self):
        for values in (["00123", "00456"], ["12345678901234567890"], ["[not json"], ["2026-13"], ["ftp://x"], ["yes", "no"], ["1e5"]):
            with self.subTest(values=values):
                self.assertEqual(guess_type(values), "string")

    def test_a_few_different_values_are_not_turned_into_a_fixed_list(self):
        self.assertEqual(guess_type(["new", "won", "new", "lost"]), "string")  # a list from a few rows would later reject a valid value


class TestNames(unittest.TestCase):
    def test_a_valid_name_is_kept_and_others_are_made_valid_and_unique(self):
        taken = set()
        self.assertEqual([field_name(c, taken) for c in ("email", "Product Name", "price (EUR)", "1st", "", "a b", "a_b", "A_B", "Größe", "x" * 100)],
                         ["email", "Product_Name", "price_EUR", "f_1st", "column", "a_b", "a_b_2", "A_B_3", "Gr_e", "x" * 64])
        self.assertEqual(field_name("price.amount", set()), "price.amount")  # a nested key keeps its dots


class TestReading(Files):
    def test_a_csv_with_rows_gives_names_in_file_order_and_guessed_types_and_samples(self):
        path = self.dir / "leads.csv"
        with open(path, "w", newline="", encoding="utf-8-sig") as f:  # with a byte order mark, as Excel writes it
            w = csv.writer(f, delimiter=";")
            w.writerow(["Lead ID", "Email", "Created", "Born", "Amount", "Site", "Paid", "ZIP", "Tags", "Status", "Empty"])
            for i in range(5):
                w.writerow([i, f"p{i}@example.com", f"2026-11-0{i + 1} 10:00:00", f"1990-01-0{i + 1}", f"{i}.50", f"https://x.example/{i}", ["true", "false"][i % 2],
                            f"0{i}123", json.dumps([i]), ["new", "won"][i % 2], ""])
        out = self.draft(path, "my_leads")
        self.assertEqual([c["from"] for c in out["columns"]], ["Lead ID", "Email", "Created", "Born", "Amount", "Site", "Paid", "ZIP", "Tags", "Status", "Empty"])
        self.assertEqual([c["field"] for c in out["columns"]][:2], ["Lead_ID", "Email"])
        self.assertEqual(self.types(out), {"Lead ID": "integer", "Email": "string", "Created": "datetime", "Born": "date", "Amount": "number", "Site": "url",
                                           "Paid": "boolean", "ZIP": "string", "Tags": "json", "Status": "string", "Empty": "string"})
        self.assertTrue(next(c for c in out["columns"] if c["from"] == "Email")["personal"])
        self.assertEqual(next(c for c in out["columns"] if c["from"] == "Lead ID")["samples"], ["0", "1", "2"])
        doc = out["schema"]
        self.assertEqual((doc["schema"], doc["kind"], out["rows_read"]), ("my_leads", "leads", 5))
        self.assertTrue(all("required" not in f for f in doc["fields"].values()))  # an example cannot say what is required
        self.assertTrue(doc["fields"]["Email"]["personal"])

    def test_a_file_with_only_a_header_still_gives_the_columns(self):
        path = self.dir / "empty.csv"
        path.write_text("sku,title,price\n")
        out = self.draft(path)
        self.assertEqual((out["rows_read"], self.types(out)), (0, {"sku": "string", "title": "string", "price": "string"}))

    def test_a_file_with_one_column_is_read_although_its_delimiter_cannot_be_guessed(self):
        (self.dir / "one.csv").write_text("email\na@example.com\nb@example.com\n")
        out = self.draft(self.dir / "one.csv")
        self.assertEqual((self.types(out), out["rows_read"]), ({"email": "string"}, 2))
        (self.dir / "ragged.csv").write_text("a,b\n1,2,3\n4\n")  # a row with too many or too few cells does not break the draft
        self.assertEqual(self.types(self.draft(self.dir / "ragged.csv")), {"a": "integer", "b": "integer"})

    def test_other_separators_and_compression_are_read_like_any_source(self):
        (self.dir / "t.tsv").write_text("a\tb\n1\t2.5\n")
        self.assertEqual(self.types(self.draft(self.dir / "t.tsv")), {"a": "integer", "b": "number"})
        with gzip.open(self.dir / "z.csv.gz", "wt", encoding="utf-8") as f:
            f.write("a,b\n1,x\n")
        self.assertEqual(self.types(self.draft(self.dir / "z.csv.gz")), {"a": "integer", "b": "string"})

    def test_json_and_jsonl_give_dotted_names_for_nested_keys(self):
        record = {"id": 7, "price": {"amount": 9.5, "currency": "EUR"}, "tags": ["a"], "ok": True, "when": "2026-12-01T10:00:00Z"}
        (self.dir / "e.jsonl").write_text(json.dumps(record) + "\n" + json.dumps(dict(record, id=8)) + "\n")
        (self.dir / "e.json").write_text(json.dumps([record]))
        for name in ("e.jsonl", "e.json"):
            with self.subTest(name=name):
                out = self.draft(self.dir / name)
                self.assertEqual(self.types(out), {"id": "integer", "price.amount": "number", "price.currency": "string", "tags": "json", "ok": "boolean", "when": "datetime"})
        (self.dir / "bad.json").write_text(json.dumps({"not": "a list"}))
        with self.assertRaises(ValueError):
            read_example(Storage(), str(self.dir / "bad.json"))

    @unittest.skipUnless(openpyxl, "openpyxl is not installed")
    def test_an_excel_workbook_is_read_by_the_existing_reader(self):
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(["Title", "Qty", "Price", "Shipped"])
        ws.append(["Lamp", 3, 9.5, datetime(2026, 12, 1, 10, 0)])
        ws.append(["Desk", 1, 120.0, datetime(2026, 12, 2, 11, 30)])
        wb.save(self.dir / "w.xlsx")
        self.assertEqual(self.types(self.draft(self.dir / "w.xlsx")), {"Title": "string", "Qty": "integer", "Price": "number", "Shipped": "datetime"})

    def test_only_the_first_rows_are_read_and_the_same_file_always_gives_the_same_draft(self):
        path = self.dir / "long.csv"
        path.write_text("n\n" + "\n".join(str(i) for i in range(SAMPLE_ROWS * 5)) + "\n")
        a, b = self.draft(path), self.draft(path)
        self.assertEqual((a["rows_read"], a), (SAMPLE_ROWS, b))

    def test_what_cannot_be_a_schema_is_refused_in_plain_words(self):
        with self.assertRaises(ConfigError):
            draft_schema([], [], "x")
        with self.assertRaises(ConfigError):
            draft_schema([f"c{i}" for i in range(201)], [], "x")
        with self.assertRaises(ConfigError):
            draft_schema(["a"], [], "x", kind="toys")
        with self.assertRaises(ConfigError):
            draft_schema(["a"], [], "../x")


if __name__ == "__main__":
    unittest.main()
