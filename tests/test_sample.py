"""The sample catalog every customer can download for a first try: it must be the same on every call, fit the free plan, look like a shop's own export
(not like the Google or Meta layout), and be mappable to the real Google and Meta layouts with the engine's fixed operations."""
import csv
import io
import json
import re
import unittest
from pathlib import Path

from tests.fakes import FakeLLM, col, queue
from tests.test_engine import Base as EngineBase
from transformer import sample
from transformer.config import Config
from transformer.schemas import build_spec

ROOT = Path(__file__).resolve().parent.parent
PLANS = json.loads((ROOT / "config" / "plans.json").read_text())["plans"]

# What a person (or the model) would write for the Google layout: every step uses a fixed operation, nothing is invented.
GOOGLE = {
    "id": [col("catalog", "sku"), {"op": "strip"}],
    "item_group_id": [col("catalog", "parent_sku")],
    "mpn": [col("catalog", "sku")],
    "title": [col("catalog", "produkt"), {"op": "strip"}],
    "description": [col("catalog", "beschreibung"), {"op": "strip"}],
    "link": [col("catalog", "shop_url")],
    "image_link": [col("catalog", "bild")],
    "price": [col("catalog", "uvp_eur"), {"op": "number", "decimal": ","}, {"op": "money", "currency": "EUR"}],
    "sale_price": [col("catalog", "preis_eur"), {"op": "number", "decimal": ","}, {"op": "money", "currency": "EUR"}],
    "availability": [col("catalog", "lieferbar"), {"op": "map", "values": {"ja": "in_stock", "nein": "out_of_stock"}}],
    "condition": [col("catalog", "zustand"), {"op": "vocab", "name": "google_condition"}],
    "brand": [col("catalog", "marke")],
    "gtin": [col("catalog", "ean")],
    "color": [col("catalog", "farbe"), {"op": "vocab", "name": "color_names"}],
    "size": [col("catalog", "groesse")],
    "gender": [col("catalog", "geschlecht"), {"op": "vocab", "name": "google_gender"}],
    "product_type": [col("catalog", "kategorie")],
    "shipping_weight": [col("catalog", "gewicht_g"), {"op": "suffix", "value": " g"}],
}


def parsed():
    text = sample.catalog_csv().decode("utf-8-sig")
    return list(csv.DictReader(io.StringIO(text), delimiter=";"))


class TestTheFile(unittest.TestCase):
    def test_it_is_the_same_on_every_call_and_in_a_fresh_build(self):
        self.assertEqual(sample.catalog_csv(), sample.catalog_csv())
        self.assertEqual(sample.rows(), sample.rows())

    def test_it_fits_the_free_plan(self):
        free = PLANS["free"]
        self.assertLessEqual(len(sample.catalog_csv()), free["max_file_mb"] * 1_000_000 * 0.8)  # room to spare
        self.assertLessEqual(len(parsed()), free["max_rows"])

    def test_it_has_ten_thousand_variants_of_a_few_thousand_parent_products_in_one_flat_table(self):
        rows = parsed()
        self.assertEqual(len(rows), 10_000)
        self.assertEqual(len({r["sku"] for r in rows}), 10_000)  # every variant has its own id
        parents = {r["parent_sku"] for r in rows}
        self.assertTrue(1_000 <= len(parents) <= 3_000, len(parents))
        for r in rows:
            self.assertTrue(r["sku"].startswith(r["parent_sku"] + "-"))
        # a parent's rows agree on what belongs to the parent
        by_parent = {}
        for r in rows:
            by_parent.setdefault(r["parent_sku"], set()).add((r["produkt"], r["marke"], r["kategorie"], r["geschlecht"], r["beschreibung"] or "(none)"))
        for rows_of_parent in by_parent.values():
            self.assertEqual(len({v[:4] for v in rows_of_parent}), 1)
            self.assertLessEqual(len({v[4] for v in rows_of_parent} - {"(none)"}), 1)  # the text is the parent's, except where a row has none

    def test_it_is_not_in_the_google_or_meta_layout(self):
        names = set(sample.COLUMNS)
        for layout in ("google_merchant_product", "meta_commerce_product"):
            fields = set(json.loads((ROOT / "config" / "schemas" / f"{layout}.json").read_text())["fields"])
            self.assertEqual(names & fields, set(), layout)  # no column already has a target name: every field needs a step
        rows = parsed()
        self.assertTrue(all(re.fullmatch(r"\d{1,3}(\.\d{3})*,\d\d", r["preis_eur"]) for r in rows))  # prices the German way, never 89.90
        self.assertEqual({r["lieferbar"] for r in rows}, {"ja", "nein"})
        self.assertIn("generalüberholt", {r["zustand"] for r in rows})

    def test_it_has_a_few_gaps_for_the_check_to_report_but_not_many(self):
        rows = parsed()
        no_ean = sum(1 for r in rows if not r["ean"])
        no_text = sum(1 for r in rows if not r["beschreibung"])
        self.assertTrue(50 <= no_ean <= 300, no_ean)
        self.assertTrue(10 <= no_text <= 150, no_text)
        for r in rows:
            if r["ean"]:
                digits = [int(c) for c in r["ean"]]
                self.assertEqual(len(digits), 13)
                self.assertEqual(sum(d * (3 if i % 2 else 1) for i, d in enumerate(digits)) % 10, 0, r["ean"])  # a valid EAN-13 check digit


COLOR_WORDS = ["schwarz", "weiß", "blau", "rot", "grün", "grau"]


class TestTextOnlyFacts(unittest.TestCase):
    """Facts that sit only in the title or description, for the enrichment step to find: each one is really there, and there are enough of them to notice."""

    def test_an_empty_color_column_is_answered_by_the_title(self):
        rows = parsed()
        blank = [r for r in rows if not r["farbe"]]
        self.assertTrue(200 <= len(blank) <= 900, len(blank))
        for r in blank:
            self.assertTrue(any(r["produkt"].endswith(f" in {c}") for c in COLOR_WORDS), r["produkt"])  # the color is in the title, nowhere else
        self.assertTrue(all(" in " not in r["produkt"] for r in rows if r["farbe"]))  # a row with a color column has a plain title

    def test_an_empty_gender_column_is_answered_by_the_title(self):
        rows = parsed()
        blank = [r for r in rows if not r["geschlecht"]]
        self.assertTrue(300 <= len(blank) <= 1200, len(blank))
        for r in blank:
            self.assertRegex(r["produkt"], r"\b(Herren|Damen)\b")
        self.assertEqual({r["geschlecht"] for r in rows} - {""}, {"Herren", "Damen", "Unisex"})

    def test_the_jackets_for_children_say_so_in_the_title_and_have_children_sizes(self):
        kids = [r for r in parsed() if r["kategorie"] == "Bekleidung > Kinderjacken"]
        self.assertTrue(500 <= len(kids) <= 2000, len(kids))
        for r in kids:
            self.assertIn(" Kinder", r["produkt"])
            self.assertIn(r["groesse"], {"104", "116", "128", "140", "152"})
        self.assertEqual([r for r in parsed() if " Kinder" in r["produkt"] and r["kategorie"] != "Bekleidung > Kinderjacken"], [])

    def test_some_clothing_names_its_pattern_in_the_description_and_nothing_else_does(self):
        rows = parsed()
        pattern = [r for r in rows if "Optik:" in r["beschreibung"]]
        self.assertTrue(500 <= len(pattern) <= 2500, len(pattern))
        self.assertTrue(all(r["kategorie"].startswith("Bekleidung") for r in pattern))
        self.assertEqual({re.search(r"Optik: (\w+)", r["beschreibung"]).group(1) for r in pattern}, {"gestreift", "kariert", "Tarnmuster"})

    def test_the_words_are_ones_the_shipped_vocabularies_know(self):
        vocab = lambda name: {x.lower() for k, s in json.loads((ROOT / "config" / "vocabularies" / f"{name}.json").read_text())["values"].items() for x in [k, *s]}
        self.assertTrue({"gestreift", "kariert", "tarnmuster"} <= vocab("pattern_names"))
        self.assertTrue(set(COLOR_WORDS) <= vocab("color_names"))
        self.assertTrue({"kinder", "kids"} <= vocab("meta_age_group"))
        self.assertTrue({"herren", "damen"} <= vocab("meta_gender"))

    def test_the_changed_version_renames_drops_and_adds_columns_and_keeps_the_rows(self):
        text = sample.changed_catalog_csv().decode("utf-8-sig")
        changed = list(csv.DictReader(io.StringIO(text), delimiter=";"))
        base = parsed()
        self.assertEqual(list(changed[0]), sample.CHANGED_COLUMNS)
        self.assertNotIn("preis_eur", changed[0])
        self.assertNotIn("uvp_eur", changed[0])
        self.assertEqual({"preis", "material", "lieferzeit_tage"} - set(base[0]), {"preis", "material", "lieferzeit_tage"})  # all three are new names
        self.assertEqual(len(changed), len(base))
        self.assertEqual([r["sku"] for r in changed], [r["sku"] for r in base])
        self.assertEqual([r["preis"] for r in changed], [r["preis_eur"] for r in base])  # the same prices under the new name
        self.assertTrue(all(r["material"] and 1 <= int(r["lieferzeit_tage"]) <= 5 for r in changed))
        self.assertLessEqual(len(sample.changed_catalog_csv()), PLANS["free"]["max_file_mb"] * 1_000_000 * 0.8)
        self.assertEqual(sample.changed_catalog_csv(), sample.changed_catalog_csv())

    def test_the_download_is_named_for_this_content(self):
        self.assertEqual(sample.FILE_NAME, "sample-catalog-v2.csv")  # new content, new name: a mapping made for the old file is not reused for it


META = dict(GOOGLE, condition=[col("catalog", "zustand"), {"op": "vocab", "name": "meta_condition"}],
            availability=[col("catalog", "lieferbar"), {"op": "map", "values": {"ja": "in stock", "nein": "out of stock"}}],
            gender=[col("catalog", "geschlecht"), {"op": "vocab", "name": "meta_gender"}],
            quantity_to_sell_on_facebook=[col("catalog", "bestand"), {"op": "number"}])


class TestMappingTheSample(EngineBase):
    """The proof that the sample is not a trap: with the right steps the whole file reaches the real layouts, and the check stays quiet except for the
    planted gaps."""

    def run_layout(self, layout, fields):
        from transformer.sources import Source
        path = self.tmp / "sample-catalog.csv"
        path.write_bytes(sample.catalog_csv())
        llm = FakeLLM(propose_mapping=queue(fields), repair_mapping=queue(fields), review_fields=lambda p: {n: {"score": 1.0, "reason": "ok"} for n in p["fields"]})
        cfg = Config(sample_size=200, enrich_enabled=False, output_format="jsonl")
        spec = build_spec(ROOT / "config", layout)
        result = self.engine(llm, cfg).process(spec, {"catalog": Source("catalog", str(path))})
        return result, llm

    def check(self, layout, fields):
        result, llm = self.run_layout(layout, fields)
        self.assertEqual(result.status, "locked_new", result.error or (result.report.problems if result.report else None))
        lines = Path(result.output_path).read_text().splitlines()
        self.assertEqual(len(lines), 10_000)
        first = json.loads(lines[0])
        self.assertTrue(first["price"].endswith(" EUR"))
        self.assertRegex(first["price"], r"^\d+\.\d\d EUR$")  # 1.249,00 became 1249.00
        self.assertTrue(first["id"].startswith(first["item_group_id"] + "-"))  # the parent id is carried to every variant (a size such as "0,5 L" has a dash of its own, so no counting dashes)
        return result, lines

    def test_every_row_reaches_the_google_layout(self):
        result, lines = self.check("google_merchant_product", GOOGLE)
        by_availability = {json.loads(l)["availability"] for l in lines}
        self.assertEqual(by_availability, {"in_stock", "out_of_stock"})
        self.assertIn("white", {json.loads(l)["color"] for l in lines})  # weiß became the canonical color name
        self.assertTrue({json.loads(l)["gender"] for l in lines} <= {"male", "female", "unisex", None})  # None: the column was empty, the title has the answer (enrichment's job)
        self.assertIn(None, {json.loads(l)["gender"] for l in lines})
        self.assertIn("refurbished", {json.loads(l)["condition"] for l in lines})

    def test_every_row_reaches_the_meta_layout(self):
        result, lines = self.check("meta_commerce_product", META)
        self.assertEqual({json.loads(l)["availability"] for l in lines}, {"in stock", "out of stock"})
        self.assertTrue(all(isinstance(json.loads(l)["quantity_to_sell_on_facebook"], int) for l in lines))


class TestTheDownload(unittest.TestCase):
    def test_the_page_offers_it_and_the_instructions_name_it(self):
        from transformer.instructions import AGENT_INSTRUCTIONS
        page = (ROOT / "transformer" / "web" / "index.html").read_text()
        self.assertIn('href="/sample-catalog.csv"', page)
        self.assertIn("GET /sample-catalog.csv", AGENT_INSTRUCTIONS)
        self.assertIn("google_merchant_product", page)
        self.assertIn('href="/sample-catalog-changed.csv"', page)


from tests.test_service import ApiBase  # noqa: E402


class TestTheDownloadOverHttp(ApiBase):
    def test_it_is_public_a_csv_attachment_and_the_same_file(self):
        import urllib.request
        with urllib.request.urlopen(f"{self.base}/sample-catalog.csv") as r:  # no token
            body = r.read()
            self.assertEqual(r.status, 200)
            self.assertEqual(r.headers["Content-Type"], "text/csv; charset=utf-8")
            self.assertIn("attachment", r.headers["Content-Disposition"])
            self.assertEqual(r.headers["X-Content-Type-Options"], "nosniff")
            self.assertEqual(int(r.headers["Content-Length"]), len(body))
        self.assertEqual(body, sample.catalog_csv())
        with urllib.request.urlopen(f"{self.base}/sample-catalog-changed.csv") as r:  # also without a token
            changed = r.read()
            self.assertEqual((r.status, r.headers["Content-Type"]), (200, "text/csv; charset=utf-8"))
            self.assertIn(sample.CHANGED_FILE_NAME, r.headers["Content-Disposition"])
        self.assertEqual(changed, sample.changed_catalog_csv())


if __name__ == "__main__":
    unittest.main()
