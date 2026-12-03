import bz2
import gzip
import io
import json
import lzma
import tempfile
import unittest
import uuid
import zipfile
from pathlib import Path
from unittest import mock

import fsspec

from tests.fakes import RETAIL_GOOD, FakeLLM, queue, rule_review
from tests.fixtures import make_retail
from tests.test_engine import TEST_CONFIG, spec
from transformer import sinks
from transformer.config import Config
from transformer.engine import Engine
from transformer.schemas import build_spec
from transformer.sources import Source, read_rows
from transformer.storage import Storage, describe
from transformer.store import Store

try:
    import pyarrow.parquet as pq
except ImportError:
    pq = None
try:
    import zstandard
except ImportError:
    zstandard = None

CSV = b"sku;name;price\nA-1;Lamp;10,50\nB-2;Chair;99,00\n"


def mem(path: str) -> str:
    return f"memory://{uuid.uuid4().hex}/{path}"


def put(uri: str, data: bytes) -> str:
    with fsspec.open(uri, "wb") as f:
        f.write(data)
    return uri


class TestReadingSources(unittest.TestCase):
    def rows(self, uri):
        return list(read_rows(Source("s", uri)))

    def test_every_supported_compression_is_unpacked_from_its_file_name(self):
        zipped = io.BytesIO()
        with zipfile.ZipFile(zipped, "w") as z:
            z.writestr("catalog.csv", CSV)
        cases = {"a.csv.gz": gzip.compress(CSV), "a.csv.bz2": bz2.compress(CSV), "a.csv.xz": lzma.compress(CSV),
                 "a.csv.zip": zipped.getvalue(), "a.csv": CSV}
        if zstandard:
            cases["a.csv.zst"] = zstandard.ZstdCompressor().compress(CSV)
        for name, data in cases.items():
            with self.subTest(name=name):
                rows = self.rows(put(mem(name), data))
                self.assertEqual(rows[1], {"sku": "B-2", "name": "Chair", "price": "99,00"})

    def test_jsonl_and_json_with_nested_values_and_compression(self):
        lines = b'{"a": {"b": 1}, "c": [1, 2]}\n{"a": {"b": 2}, "c": []}\n'
        self.assertEqual(self.rows(put(mem("e.jsonl.gz"), gzip.compress(lines)))[0], {"a.b": 1, "c": "[1, 2]"})
        self.assertEqual(self.rows(put(mem("e.json"), b'[{"x": 1}]')), [{"x": 1}])

    def test_a_folder_a_glob_and_part_files_are_read_as_one_source(self):
        root = mem("export")
        for i, body in enumerate([CSV, CSV.replace(b"A-1", b"C-3")]):
            put(f"{root}/part-{i}.csv.gz", gzip.compress(body))
        put(f"{root}/_SUCCESS", b"")  # marker files are skipped
        self.assertEqual(len(self.rows(root)), 4)
        self.assertEqual(len(self.rows(f"{root}/part-*.csv.gz")), 4)
        self.assertEqual(self.rows(f"{root}/part-1.csv.gz")[0]["sku"], "C-3")

    def test_a_missing_source_and_an_unknown_format_fail_with_a_clear_message(self):
        with self.assertRaises(FileNotFoundError):
            self.rows(mem("nothing/*.csv"))
        with self.assertRaisesRegex(ValueError, "cannot tell the format"):
            describe("data.docx")
        for old_format in ("data.xls", "data.xlsm", "data.ods"):
            with self.assertRaisesRegex(ValueError, "save the sheet as .xlsx"):
                describe(old_format)
        self.assertEqual(describe("export.xlsx"), (None, "xlsx"))
        with self.assertRaisesRegex(ValueError, "parquet compresses inside"):
            list(read_rows(Source("s", put(mem("x.parquet.gz"), b"x"))))

    def test_cloud_storage_without_its_library_says_which_extra_to_install(self):
        with mock.patch("transformer.storage.url_to_fs", side_effect=ImportError("No module named 's3fs'")):
            with self.assertRaisesRegex(ImportError, r"data-transformer\[s3\]"):
                Storage().filesystem("s3://bucket/key.csv")
            with self.assertRaisesRegex(ImportError, r"data-transformer\[gcs\]"):
                Storage().filesystem("gs://bucket/key.csv")
            with self.assertRaisesRegex(ImportError, r"data-transformer\[azure\]"):
                Storage().filesystem("abfs://container/key.csv")

    def test_storage_options_are_passed_by_protocol_for_s3_compatible_endpoints(self):
        storage = Storage({"s3": {"endpoint_url": "https://r2.example"}})
        with mock.patch("transformer.storage.url_to_fs", return_value=("fs", "path")) as m:
            storage.filesystem("s3://bucket/k.csv")
            m.assert_called_once_with("s3://bucket/k.csv", endpoint_url="https://r2.example")
            m.reset_mock()
            storage.filesystem("gs://bucket/k.csv")
            m.assert_called_once_with("gs://bucket/k.csv")  # options of another protocol do not leak


@unittest.skipUnless(pq, "pyarrow is not installed")
class TestWritingOutput(unittest.TestCase):
    def setUp(self):
        self.spec = spec("retail")
        self.columns = ["id", "price", "availability", "color", "stock_quantity"]
        self.rows = [
            {"id": "A-1", "price": 10.5, "availability": "in_stock", "color": "red", "stock_quantity": 3.0},
            {"id": "B-2", "price": "red", "availability": "someday", "color": "", "stock_quantity": None,  # two values the schema rejects
             "_extension": {"color": {"action": "suggested", "suggested": "black"}}},
        ]

    def written(self, fmt, compression="auto"):
        comp = sinks.resolve_compression(fmt, compression)
        uri = sinks.output_uri(mem("out"), "acme", "test_retail", fmt, comp)
        stats = sinks.write_output(Storage(), uri, iter(self.rows), self.spec, self.columns, fmt, comp)
        return uri, stats

    def test_parquet_has_typed_columns_and_rejected_values_move_to_the_extension(self):
        uri, stats = self.written("parquet")
        self.assertTrue(uri.endswith("/acme/test_retail.parquet"))
        self.assertEqual(dict(stats.rejected), {"price": 1, "availability": 1})
        with fsspec.open(uri, "rb") as f:
            t = pq.ParquetFile(f).read()
        self.assertEqual(str(t.schema.field("price").type), "double")
        self.assertEqual(str(t.schema.field("stock_quantity").type), "int64")
        rows = t.to_pylist()
        self.assertEqual((rows[0]["price"], rows[0]["stock_quantity"], rows[0]["_extension"]), (10.5, 3, None))
        self.assertIsNone(rows[1]["price"])
        self.assertIsNone(rows[1]["availability"])
        ext = json.loads(rows[1]["_extension"])
        self.assertEqual(ext["price"], {"action": "rejected", "provided": "red"})
        self.assertEqual(ext["availability"], {"action": "rejected", "provided": "someday"})
        self.assertEqual(ext["color"]["action"], "suggested")  # what enrichment already said is kept

    def test_parquet_codecs_and_dates_and_timestamps(self):
        for codec in ("snappy", "gzip", "zstd", "none"):
            with self.subTest(codec=codec):
                uri, _ = self.written("parquet", codec)
                with fsspec.open(uri, "rb") as f:
                    got = pq.ParquetFile(f).metadata.row_group(0).column(0).compression
                self.assertEqual(got.lower(), "uncompressed" if codec == "none" else codec)
        ev = spec("events") if False else build_spec(TEST_CONFIG, "test_events")
        uri = mem("e.parquet")
        sinks.write_output(Storage(), uri, iter([{"event_type": "view", "timestamp": "2026-11-30T10:00:00", "user_id": "u1"}]),
                           ev, ["event_type", "timestamp", "user_id"], "parquet", "snappy")
        with fsspec.open(uri, "rb") as f:
            t = pq.ParquetFile(f).read()
        self.assertEqual(str(t.schema.field("timestamp").type), "timestamp[us, tz=UTC]")
        self.assertEqual(t.to_pylist()[0]["timestamp"].isoformat(), "2026-11-30T10:00:00+00:00")  # no zone: taken as UTC

    def test_jsonl_and_csv_are_compressed_on_the_way_out_and_readable_back(self):
        for fmt, comp, opener in [("jsonl", "gzip", gzip.open), ("jsonl", "bz2", bz2.open), ("csv", "xz", lzma.open), ("jsonl", "none", open)]:
            with self.subTest(fmt=fmt, comp=comp):
                uri, _ = self.written(fmt, comp)
                self.assertTrue(uri.endswith(f".{fmt}" + {"gzip": ".gz", "bz2": ".bz2", "xz": ".xz", "none": ""}[comp]))
                with fsspec.open(uri, "rb") as f:
                    raw = f.read()
                text = (opener(io.BytesIO(raw), "rt") if opener is not open else io.StringIO(raw.decode())).read()
                self.assertIn("A-1", text)
                back = list(read_rows(Source("o", uri)))  # our own reader reads our own output
                self.assertEqual(len(back), 2)
        if zstandard:
            uri, _ = self.written("jsonl", "zstd")
            self.assertEqual(len(list(read_rows(Source("o", uri)))), 2)

    def test_a_local_write_is_complete_or_absent_and_leaves_no_part_file(self):
        with tempfile.TemporaryDirectory() as d:
            uri = sinks.output_uri(d, "acme", "test_retail", "jsonl", "none")
            sinks.write_output(Storage(), uri, iter(self.rows), self.spec, self.columns, "jsonl", "none")
            self.assertEqual(sorted(p.name for p in Path(uri).parent.iterdir()), ["test_retail.jsonl"])

    def test_the_default_output_is_csv_because_it_opens_in_any_spreadsheet(self):
        self.assertEqual(Config().output_format, "csv")
        self.assertEqual(sinks.resolve_compression("csv", "auto"), "none")

    def test_bad_format_or_compression_choices_are_refused(self):
        with self.assertRaises(ValueError):
            sinks.resolve_compression("parquet", "bz2")
        with self.assertRaises(ValueError):
            sinks.resolve_compression("csv", "snappy")
        with self.assertRaises(ValueError):
            Config(output_format="xml")
        with self.assertRaises(ValueError):
            sinks.resolve_compression("xlsx", "gzip")
        self.assertEqual(sinks.resolve_compression("xlsx", "auto"), "none")
        with self.assertRaisesRegex(ValueError, "unknown output format"):
            sinks.write_output(Storage(), mem("x"), iter([]), self.spec, [], "xml", "none")


@unittest.skipUnless(pq, "pyarrow is not installed")
class TestWritingCategoryIds(unittest.TestCase):
    def test_the_ids_of_google_product_categories_come_from_the_vocabulary(self):
        ids = sinks.category_ids(build_spec(TEST_CONFIG.parent.parent / "config", "google_merchant_product").vocabularies["google_product_category"])
        self.assertEqual(len(ids), 5595)
        self.assertTrue(all(v.isdigit() for v in ids.values()))  # an id, never another spelling of the path
        self.assertEqual(ids["Apparel & Accessories > Clothing"], "1604")  # an id Google's own page names
        self.assertEqual(ids["Electronics > Communications > Telephony > Mobile Phones"], "267")

    def test_only_a_numeric_spelling_is_taken_as_the_id_whatever_the_order(self):
        from transformer.schemas import Vocabulary
        vocab = Vocabulary(name="x", kind="reference", canonical=["A > B"], synonyms={"1604": "A > B", "a > b": "A > B"})  # the readable spelling comes after the id
        self.assertEqual(sinks.category_ids(vocab), {"A > B": "1604"})

    def test_a_field_can_be_rewritten_after_it_was_checked(self):
        spec_, columns = spec("retail"), ["id", "availability"]
        rows = [{"id": "A-1", "availability": "in_stock"}, {"id": "B-2", "availability": "someday"}]  # the second is not valid: it must still be rejected, not rewritten
        uri = sinks.output_uri(mem("out"), "acme", "ids", "jsonl", "none")
        stats = sinks.write_output(Storage(), uri, iter(rows), spec_, columns, "jsonl", "none", None, {"availability": {"in_stock": "1", "someday": "9"}})
        with fsspec.open(uri, "rb") as f:
            written = [json.loads(line) for line in f.read().decode().splitlines()]
        self.assertEqual([r["availability"] for r in written], ["1", None])
        self.assertEqual(stats.rejected["availability"], 1)


class TestNamingAResult(unittest.TestCase):
    def test_a_result_takes_the_name_of_its_input_file(self):
        for uri, stem in [("catalog.csv", "catalog"), ("upload://acme_catalog.csv.gz", "acme_catalog"), ("s3://b/in/Stock.v2.parquet", "Stock_v2"),
                          ("/data/in/feed one.jsonl.zst", "feed_one"), ("memory://x/catalog.csv.bz2", "catalog"), ("data.xlsx", "data")]:
            with self.subTest(uri=uri):
                self.assertEqual(sinks.stem_of(uri), stem)
        for uri in ("s3://b/in/*.csv", "s3://b/in/", "gs://b/p/file?.csv", "", ".csv", "s3://b/"):
            with self.subTest(uri=uri):
                self.assertIsNone(sinks.stem_of(uri))  # not one file: the caller falls back to the job's name or the layout
        with tempfile.TemporaryDirectory() as folder:
            self.assertIsNone(sinks.stem_of(folder))

    def test_a_result_never_lands_on_the_file_it_was_made_from(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cat, stock = make_retail(Path(tmp.name) / "acme")
        before = cat.read_bytes()
        out = Path(tmp.name)  # <out>/<customer>/catalog.csv is the input itself
        llm = FakeLLM(propose_mapping=queue(RETAIL_GOOD), review_fields=rule_review)
        result = Engine(llm, Config(sample_size=100, enrich_enabled=False, output_format="csv"), Store(Path(tmp.name) / "store"), out).process(
            build_spec(TEST_CONFIG, "test_retail", "acme"), {"catalog": Source("catalog", str(cat)), "stock": Source("stock", str(stock))})
        self.assertEqual(result.status, "locked_new")
        self.assertEqual(cat.read_bytes(), before)  # untouched
        self.assertTrue(result.output_path.endswith("/acme/catalog_out.csv"))


class TestEndToEndInTheCloudShape(unittest.TestCase):
    def test_compressed_sources_in_one_place_become_parquet_in_another(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cat, stock = make_retail(Path(tmp.name) / "retail")
        base = mem("landing")
        put(f"{base}/catalog.csv.gz", gzip.compress(cat.read_bytes()))
        put(f"{base}/stock.csv.bz2", bz2.compress(stock.read_bytes()))
        out = mem("warehouse")
        sources = {"catalog": Source("catalog", f"{base}/catalog.csv.gz"), "stock": Source("stock", f"{base}/stock.csv.bz2")}
        cfg = Config(sample_size=100, enrich_enabled=False, output_format="parquet")
        llm = FakeLLM(propose_mapping=queue(RETAIL_GOOD), review_fields=rule_review)
        result = Engine(llm, cfg, Store(Path(tmp.name) / "store"), out).process(spec("retail"), sources)
        self.assertEqual(result.status, "locked_new")
        self.assertTrue(result.output_path.startswith(out) and result.output_path.endswith("/default/catalog.parquet"))  # named after the first input
        with fsspec.open(result.output_path, "rb") as f:
            meta = pq.ParquetFile(f).schema_arrow.metadata
            self.assertEqual(meta[b"layout"], b"test_retail")  # the file says where it came from and which layout it is in
            self.assertEqual(meta[b"source"].decode(), f"{base}/catalog.csv.gz, {base}/stock.csv.bz2")
        with fsspec.open(result.output_path, "rb") as f:
            t = pq.ParquetFile(f).read()
        self.assertEqual(t.num_rows, 600)
        self.assertEqual(t.column("id")[0].as_py(), "A-1000")
        self.assertEqual(str(t.schema.field("price").type), "double")
        # a parquet file is also a valid source for the next stage
        self.assertEqual(len(list(read_rows(Source("again", result.output_path)))), 600)


if __name__ == "__main__":
    unittest.main()
