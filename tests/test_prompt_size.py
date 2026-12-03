"""What the model is sent for the biggest shipped schema (Meta's catalog: ~300 fields) and the sample catalog.

A run on the real service once sent 264,000 characters (about 70,000 tokens) for one enrichment step because each sample row
listed every empty target field, and the repair report listed every unmapped one. These tests keep the prompts to what the model needs."""
import json
import tempfile
import unittest
from pathlib import Path

from tests.fakes import FakeLLM, col, queue
from transformer import sample, schemas
from transformer.config import Config
from transformer.engine import Engine
from transformer.sources import Source
from transformer.store import Store

ROOT = Path(__file__).resolve().parent.parent
GOOD = {"id": [col("catalog", "sku")], "title": [col("catalog", "produkt")], "description": [col("catalog", "beschreibung")],
        "link": [col("catalog", "shop_url")], "image_link": [col("catalog", "bild")], "brand": [col("catalog", "marke")],
        "availability": [{"op": "const", "value": "in stock"}], "condition": [{"op": "const", "value": "new"}],
        "price": [col("catalog", "preis_eur"), {"op": "number", "decimal": ","}, {"op": "money", "currency": "EUR"}]}
BAD_PRICE = dict(GOOD, price=[col("catalog", "preis_eur"), {"op": "number", "decimal": ","}])  # no currency: fails, so the engine asks for a repair


def size(payload):
    return len(json.dumps(payload, ensure_ascii=False, indent=1, default=str))


class TestPromptSize(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls.tmp.name)
        (tmp / "catalog.csv").write_bytes(sample.catalog_csv())
        spec = schemas.build_spec(ROOT / "config", "meta_commerce_product")
        cls.fields = len(spec.fields)
        llm = FakeLLM(propose_mapping=queue(BAD_PRICE), repair_mapping=queue(GOOD), review_fields=lambda p: {n: {"score": 1.0, "reason": "ok"} for n in p["fields"]},
                      propose_enrichment=lambda p: {"enrich": {}})
        result = Engine(llm, Config(enrich_enabled=True, output_format="jsonl"), Store(tmp / "store"), tmp / "out").process(spec, {"catalog": Source("catalog", tmp / "catalog.csv")})
        cls.status = result.status
        cls.payloads = {t: p for t, p in llm.payloads}

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_the_run_reached_every_step_this_test_measures(self):
        self.assertGreater(self.fields, 250)  # the point: a schema with hundreds of fields
        self.assertEqual(self.status, "locked_new")
        for task in ("propose_mapping", "repair_mapping", "propose_enrichment"):
            self.assertIn(task, self.payloads)

    def test_the_enrichment_prompt_lists_only_the_values_a_row_really_has(self):
        sample_rows = self.payloads["propose_enrichment"]["sample_rows"]
        self.assertTrue(sample_rows)
        for row in sample_rows:
            self.assertNotIn(None, row["provided"].values())
            self.assertNotIn("", row["provided"].values())
            self.assertLess(len(row["provided"]), 40)  # was one entry per field: ~290
        self.assertLess(size(self.payloads["propose_enrichment"]), 100_000)  # was 264,000 characters

    def test_the_repair_report_leaves_out_fields_nobody_mapped_and_nobody_requires(self):
        report = self.payloads["repair_mapping"]["validation"]["fields"]
        self.assertIn("price", report)  # the field that failed is there
        self.assertTrue(all(f["mapped"] or f["required"] for f in report.values()))
        self.assertLess(len(report), 30)  # was every field of the schema
        self.assertLess(size(self.payloads["repair_mapping"]), 130_000)  # was 161,000 characters, 53,000 of them the report


if __name__ == "__main__":
    unittest.main()
