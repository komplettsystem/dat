import dataclasses
from collections import Counter
import json
import tempfile
import unittest
from pathlib import Path

from tests.fakes import RETAIL_GOOD, RETAIL_SWAPPED, FakeLLM, col, queue, rule_review
from tests.fixtures import make_events, make_leads, make_retail
from transformer import drift
from transformer.brain import Brain
from transformer.classify import candidates as category_candidates
from transformer.schemas import TermScanner
import shutil
from unittest import mock

from transformer.config import Config
from transformer.engine import Engine
from transformer.llm import BudgetExceeded, ClaudeCliLLM, ModelAnswerError, OpenRouterLLM, make_llm
from transformer.schemas import ConfigError, build_spec, check_config
from transformer.keys import candidates
from transformer.sampling import draw_sample
from transformer.sources import Source, profile_source
from transformer.store import Store
from transformer.transform import MappingError, OPS, RunStats, run, validate_mapping
from transformer.validate import validate

ROOT = Path(__file__).resolve().parent.parent
TEST_CONFIG = ROOT / "tests" / "config"

_NAMES = {"retail": "test_retail", "events": "test_events", "leads": "test_leads"}


def spec(name, customer=None, config_dir=TEST_CONFIG):
    return build_spec(config_dir, _NAMES[name], customer)


CFG = Config(sample_size=100, enrich_enabled=False, output_format="jsonl")


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def engine(self, llm, cfg=CFG):
        return Engine(llm, cfg, Store(self.tmp / "store"), self.tmp / "out")

    def fp_dir(self, customer="default"):
        return self.tmp / "store" / customer / "test_retail"

    def fp(self, customer="default"):
        (d,) = self.fp_dir(customer).iterdir()
        return d.name

    def tied_sources(self):
        cat, stock = make_retail(self.tmp / "retail")
        lines = cat.read_text().splitlines()
        lines[0] += ";sku_copy"
        lines[1:] = [f"{line};{line.split(';')[0]}" for line in lines[1:]]
        cat.write_text("\n".join(lines) + "\n")
        return {"catalog": Source("catalog", cat), "stock": Source("stock", stock)}

    def retail_sources(self, **kw):
        cat, stock = make_retail(self.tmp / "retail", **kw)
        return {"catalog": Source("catalog", cat), "stock": Source("stock", stock)}


class TestOps(unittest.TestCase):
    def test_number_handles_german_format_and_leaves_wrong_labels_visible(self):
        n = lambda v, **k: OPS["number"](v, k)
        self.assertEqual(n("1.299,00 €", decimal=","), 1299)
        self.assertEqual(n("49,90", decimal=","), 49.9)
        self.assertEqual(n("$12.50"), 12.5)
        self.assertEqual(n("red"), "red")
        self.assertEqual(n("Size 42"), "Size 42")  # digits are not pulled out of a wrong label

    def test_epoch_can_output_integer_unix_time_from_ms_or_iso(self):
        e = lambda v, **k: OPS["epoch"](v, k)
        self.assertEqual(e(1_760_000_000_000, unit="ms", to="unix_s"), 1_760_000_000)
        self.assertEqual(e("2025-10-09T08:53:20+00:00", to="unix_s"), 1_760_000_000)
        self.assertEqual(e(1_760_000_000, to="unix_ms"), 1_760_000_000_000)
        self.assertEqual(e("not a time", to="unix_s"), "not a time")

    def test_money_formats_a_number_with_its_currency(self):
        from transformer.transform import _money
        self.assertEqual(_money(15, {"currency": "EUR"}, {}, {}), "15.00 EUR")
        self.assertEqual(_money(9.5, {"currency_from": {"source": "a", "name": "c"}}, {"a": {"c": " usd "}}, {}), "9.50 USD")
        self.assertEqual(_money("red", {"currency": "EUR"}, {}, {}), "red")

    def test_epoch_bool_map_regex(self):
        self.assertEqual(OPS["epoch"](1_760_000_000_000, {"unit": "ms"}), "2025-10-09T08:53:20+00:00")
        self.assertIs(OPS["bool"]("ja", {}), True)
        self.assertEqual(OPS["map"]("x", {"values": {"a": "b"}}), "x")
        self.assertEqual(OPS["regex"]("size M / red", {"pattern": r"/ (\w+)$"}), "red")

    def test_invalid_mapping_is_rejected_before_running(self):
        bad = {"vertical": "v", "sources": ["a"], "fields": {"x": [{"op": "col", "name": "c"}, {"op": "exec"}]}}
        with self.assertRaises(MappingError):
            validate_mapping(bad)
        with self.assertRaises(MappingError):
            validate_mapping({"vertical": "v", "sources": ["a", "b"], "fields": {}})


class TestRetailEndToEnd(Base):
    def test_a_messy_catalog_is_merged_repaired_and_locked(self):
        llm = FakeLLM(propose_mapping=queue(RETAIL_SWAPPED), repair_mapping=queue(RETAIL_GOOD), review_fields=rule_review)
        eng = self.engine(llm)
        result = eng.process(spec("retail"), self.retail_sources())
        self.assertEqual(result.status, "locked_new")
        self.assertEqual(result.version, 1)
        self.assertGreaterEqual(len(result.iterations), 2)
        self.assertFalse(result.iterations[0]["good"])
        self.assertTrue(result.iterations[-1]["good"])
        rows = [json.loads(line) for line in Path(result.output_path).read_text().splitlines()]
        self.assertEqual(len(rows), 600)
        self.assertEqual(rows[0]["id"], "A-1000")
        self.assertEqual(rows[0]["title"], "Classic Jacket 0")
        self.assertIsInstance(rows[0]["price"], (int, float))
        self.assertIn(rows[0]["availability"], ("in_stock", "out_of_stock"))
        self.assertIsInstance(rows[0]["stock_quantity"], int)  # merged from the stock file, keys differ in case

    def test_merge_key_is_scored_from_data_without_the_model(self):
        llm = FakeLLM(propose_mapping=queue(RETAIL_GOOD), review_fields=rule_review)
        self.engine(llm).process(spec("retail"), self.retail_sources())
        self.assertNotIn("choose_merge_key", [t for t, _ in llm.payloads])

    def test_tied_merge_keys_go_to_the_model(self):
        sources = self.tied_sources()
        cat, stock = sources["catalog"].path, sources["stock"].path
        llm = FakeLLM(propose_mapping=queue(RETAIL_GOOD), review_fields=rule_review, choose_merge_key=queue({"choice": 0}))
        eng = self.engine(llm)
        eng.process(spec("retail"), {"catalog": Source("catalog", cat), "stock": Source("stock", stock)})
        self.assertEqual([t for t, _ in llm.payloads].count("choose_merge_key"), 1)
        _, mapping, _ = eng.store.locked("default/test_retail", self.fp())
        self.assertEqual(mapping["merge"]["key"]["stock"], "item_id")

    def test_a_new_file_with_the_same_structure_costs_zero_model_calls(self):
        sources = self.retail_sources()
        self.engine(FakeLLM(propose_mapping=queue(RETAIL_GOOD), review_fields=rule_review)).process(spec("retail"), sources)
        later = self.engine(FakeLLM())  # any model call fails the test
        new_sources = self.retail_sources(n=300, seed=2)
        result = later.process(spec("retail"), new_sources)
        self.assertEqual(result.status, "reused")
        self.assertEqual(result.llm_calls, 0)
        self.assertEqual(result.rows_out, 300)


class TestValidation(Base):
    def validated(self, fields, **kw):
        sources = self.retail_sources()
        mapping = validate_mapping({"vertical": "retail", "sources": ["catalog", "stock"],
                                    "merge": {"primary": "catalog", "key": {"catalog": "sku", "stock": "item_id"}, "how": "left"},
                                    "fields": fields}, spec("retail"))
        sample = draw_sample(lambda: run(mapping, sources, spec=spec("retail")), 100, 1, 2.0, 0.02, 3)
        return validate(sample.rows, spec("retail"), mapping, CFG, Brain(FakeLLM(review_fields=rule_review)))

    def test_wrong_labels_missing_fields_and_confidence_are_reported_per_field(self):
        partial = {k: v for k, v in RETAIL_SWAPPED.items() if k != "link"}
        report = self.validated(partial)
        self.assertFalse(report.good)
        self.assertLess(report.fields["price"].score, 0.2)  # a colour name in the price field
        self.assertTrue(set(report.fields["price"].bad_examples) & {"red", "navy blue", "black", "white", "forest green", "grey"})
        self.assertLess(report.fields["color"].semantic_score, 0.5)  # prices in the colour field: valid string, wrong meaning
        self.assertEqual(report.fields["color"].structural_score, 1.0)
        self.assertTrue(any("'link' is not mapped" in p for p in report.problems))
        self.assertEqual(report.fields["id"].score, 1.0)

    def test_a_correct_mapping_is_good(self):
        report = self.validated(RETAIL_GOOD)
        self.assertTrue(report.good, report.problems)


class TestImproveLoop(Base):
    def partial(self, k):
        return {name: ops for name, ops in list(RETAIL_GOOD.items())[:k]}

    def test_stops_at_the_retry_cap_and_locks_nothing(self):
        cfg = Config(sample_size=100, max_iterations=3, enrich_enabled=False, output_format="jsonl")
        llm = FakeLLM(propose_mapping=queue(self.partial(1)), repair_mapping=queue(self.partial(2), self.partial(3), self.partial(4)),
                      review_fields=rule_review)
        result = self.engine(llm, cfg).process(spec("retail"), self.retail_sources())
        self.assertEqual(result.status, "needs_review")
        self.assertEqual(result.stopped, "retry cap reached")
        self.assertEqual([t for t, _ in llm.payloads].count("repair_mapping"), 3)
        self.assertEqual(len(result.iterations), 4)
        self.assertIsNone(Store(self.tmp / "store").locked("default/test_retail", self.fp()))
        self.assertTrue(result.review_path.exists())

    def test_stops_when_a_repair_brings_no_improvement(self):
        llm = FakeLLM(propose_mapping=queue(self.partial(3)), repair_mapping=queue(self.partial(3), self.partial(8)),
                      review_fields=rule_review)
        result = self.engine(llm).process(spec("retail"), self.retail_sources())
        self.assertEqual(result.stopped, "no improvement")
        self.assertEqual(result.status, "needs_review")
        self.assertEqual([t for t, _ in llm.payloads].count("repair_mapping"), 1)  # the good fix was never asked for

    def test_a_drifted_feed_keeps_the_locked_version_and_writes_a_review(self):
        self.engine(FakeLLM(propose_mapping=queue(RETAIL_GOOD), review_fields=rule_review)).process(spec("retail"), self.retail_sources())
        llm = FakeLLM(repair_mapping=queue(RETAIL_GOOD), review_fields=rule_review)
        drifted = self.retail_sources(n=300, seed=2, broken_links=True)
        eng = self.engine(llm)
        result = eng.process(spec("retail"), drifted)
        self.assertEqual(result.status, "kept_current")
        self.assertEqual(result.version, 1)
        self.assertIn("link", result.review_path.read_text())
        self.assertEqual(eng.store.locked("default/test_retail", self.fp())[0], 1)
        self.assertEqual(result.rows_out, 300)

    def test_a_better_mapping_replaces_the_locked_one_only_when_good(self):
        self.engine(FakeLLM(propose_mapping=queue(self.partial(8)), review_fields=rule_review)).process(spec("retail"), self.retail_sources())
        # a feed whose price text changes ("49,90 EUR pro Stück"): the locked mapping now fails, the repair fixes it
        cat, stock = make_retail(self.tmp / "retail2", n=300, seed=3)
        cat.write_text(cat.read_text().replace("€", "EUR pro Stück"))
        fixed = dict(RETAIL_GOOD, price=[col("catalog", "price_eur"), {"op": "regex", "pattern": r"^([\d.,]+)"}, {"op": "number", "decimal": ","}])
        llm = FakeLLM(repair_mapping=queue(fixed), review_fields=rule_review)
        eng = self.engine(llm)
        result = eng.process(spec("retail"), {"catalog": Source("catalog", cat), "stock": Source("stock", stock)})
        self.assertEqual(result.status, "locked_new")
        self.assertEqual(result.version, 2)


class TestOtherVerticals(Base):
    def test_events_with_nested_json_and_epoch_times(self):
        path = make_events(self.tmp)
        mapping = {
            "event_type": [col("events", "evt"), {"op": "map", "values": {"pv": "view", "atc": "add_to_cart", "buy": "purchase"}}],
            "timestamp": [col("events", "ts"), {"op": "epoch", "unit": "ms"}],
            "user_id": [col("events", "user.id")],
            "product_id": [col("events", "item")],
            "value": [col("events", "amount"), {"op": "number"}],
        }
        result = self.engine(FakeLLM(propose_mapping=queue(mapping), review_fields=lambda p: {n: {"score": 1, "reason": ""} for n in p["fields"]})
                             ).process(spec("events"), {"events": Source("events", path)})
        self.assertEqual(result.status, "locked_new")
        self.assertEqual(result.rows_out, 500)

    LEADS = {
        "lead_id": [col("leads", "ref")],
        "email": [col("leads", "mail"), {"op": "strip"}, {"op": "lower"}],
        "product_type": [col("leads", "product"), {"op": "lower"},
                         {"op": "map", "values": {"auto": "car", "gesundheit": "health", "leben": "life", "haus": "home"}}],
        "requested_at": [col("leads", "created")],
        "country": [col("leads", "cc"), {"op": "upper"}],
        "consent": [col("leads", "gdpr_ok"), {"op": "bool"}],
    }

    def leads_engine(self, bad):
        path = make_leads(self.tmp / f"l{bad}", bad_email_share=bad)
        llm = FakeLLM(propose_mapping=queue(self.LEADS), repair_mapping=queue(self.LEADS),
                      review_fields=lambda p: {n: {"score": 1, "reason": ""} for n in p["fields"]})
        return self.engine(llm).process(spec("leads"), {"leads": Source("leads", path)})

    def test_clean_leads_are_signed_off(self):
        self.assertEqual(self.leads_engine(0.0).status, "locked_new")

    def test_leads_with_many_invalid_emails_go_to_a_human(self):
        result = self.leads_engine(0.2)
        self.assertEqual(result.status, "needs_review")
        self.assertTrue(any("'email'" in p for p in result.report.problems))


class TestSampling(unittest.TestCase):
    @staticmethod
    def stream(n, shares):
        cats = [c for c, s in shares.items() for _ in range(int(n * s))]
        return lambda: (({}, {"cat": c, "i": i}) for i, c in enumerate(cats))

    def test_a_random_sample_is_not_flagged_at_default_thresholds(self):
        s = draw_sample(self.stream(5000, {"a": 0.5, "b": 0.3, "c": 0.2}), 200, 7, 2.0, 0.02, 3)
        self.assertEqual(s.method, "reservoir")
        self.assertEqual(len(s.rows), 200)
        self.assertEqual(s.population, 5000)

    def test_a_skewed_draw_is_redrawn_then_stratified_so_rare_rows_appear(self):
        s = draw_sample(self.stream(1000, {"common": 0.98, "rare": 0.02}), 20, 7, 0.0, 0.0, 2)
        self.assertEqual(s.method, "stratified")
        self.assertEqual(s.resamples, 2)
        self.assertGreaterEqual(sum(1 for _, o in s.rows if o["cat"] == "rare"), 3)
        self.assertEqual(s.skewed_fields, ["cat"])


class TestBatch(Base):
    def test_one_failing_feed_does_not_fail_the_batch(self):
        bad = self.tmp / "feed.xyz"
        bad.write_text("whatever")
        llm = FakeLLM(propose_mapping=queue(RETAIL_GOOD), review_fields=rule_review)
        results = self.engine(llm).process_batch([
            (spec("retail"), {"catalog": Source("catalog", bad)}),
            (spec("retail"), self.retail_sources()),
        ])
        self.assertEqual([r.status for r in results], ["error", "locked_new"])
        self.assertIn("cannot tell the format", results[0].error)


TEXT = [{"op": "text", "sources": [{"source": "catalog", "name": "long_text"}]}]
ENRICH = {"enrich": {
    "color": [*TEXT, {"op": "find_vocab", "name": "test_colors"}],
    "material": [*TEXT, {"op": "find_vocab", "name": "test_materials"}]}}
ALL_RIGHT = lambda p: {"results": {str(c["id"]): True for c in p["cases"]}}


class TestEnrichment(Base):
    CFG = Config(sample_size=100, enrich_enabled=True, enrich_review_cases=100, output_format="jsonl")

    def run_with(self, customer=None, enrich=ENRICH, review=ALL_RIGHT, **responders):
        llm = FakeLLM(propose_mapping=queue(RETAIL_GOOD), review_fields=rule_review, propose_enrichment=queue(enrich),
                      review_extractions=review, **responders)
        result = Engine(llm, self.CFG, Store(self.tmp / "store"), self.tmp / "out").process(spec("retail", customer), self.retail_sources())
        rows = [json.loads(line) for line in Path(result.output_path).read_text().splitlines()]
        return result, rows, llm

    def test_empty_fields_are_filled_and_provided_values_are_kept_with_the_suggestion_beside_them(self):
        result, rows, _ = self.run_with()
        self.assertEqual(result.status, "locked_new")
        self.assertEqual(result.extension_counts["material:filled"], 600)
        self.assertEqual(result.extension_counts["color:filled"], 120)       # rows 0, 5, 10 ...: no colour column value
        self.assertEqual(result.extension_counts["color:kept_provided"], 60)  # rows 3, 13 ...: provided colour differs from the text
        self.assertNotIn("color:replaced", result.extension_counts)
        row0, row3, row1 = rows[0], rows[3], rows[1]
        self.assertEqual(row0["color"], "red")  # filled from "classic jacket in red"
        self.assertEqual(row0["_extension"]["color"], {"action": "filled", "suggested": "red"})
        self.assertEqual(row3["color"], "forest green")  # the provided value stays
        self.assertEqual(row3["_extension"]["color"], {"action": "kept_provided", "provided": "forest green", "suggested": "white"})
        self.assertNotIn("color", row1.get("_extension", {}))  # provided and found agree: nothing to report
        self.assertEqual(row1["material"], "leather")

    def test_suggest_only_never_fills(self):
        result, rows, _ = self.run_with("so")
        self.assertIsNone(rows[0].get("material"))
        self.assertEqual(rows[0]["_extension"]["material"], {"action": "suggested", "suggested": "cotton"})
        self.assertEqual(result.extension_counts["material:suggested"], 600)
        self.assertEqual(rows[0]["color"], "red")  # the default policy still applies to the other field

    def reconcile(self, verdict):
        return self.run_with("rc", reconcile_conflicts=lambda p: {"results": {str(c["id"]): verdict(c) for c in p["cases"]}})

    def test_reconcile_replaces_a_provided_value_only_when_the_sample_says_the_suggestion_wins(self):
        result, rows, _ = self.reconcile(lambda c: "suggested")
        self.assertEqual(result.enrichment["color"]["reconcile"]["winner"], "suggested")
        self.assertEqual(rows[3]["color"], "white")
        self.assertEqual(rows[3]["_extension"]["color"], {"action": "replaced", "provided": "forest green", "suggested": "white"})  # the old value is not lost

    def test_reconcile_keeps_the_provided_value_when_it_wins_or_the_sample_is_split(self):
        for verdict, winner in [(lambda c: "provided", "provided"), (lambda c: "suggested" if c["id"] % 2 else "provided", "undecided")]:
            with self.subTest(winner=winner):
                shutil.rmtree(self.tmp / "store", ignore_errors=True)
                result, rows, _ = self.reconcile(verdict)
                self.assertEqual(result.enrichment["color"]["reconcile"]["winner"], winner)
                self.assertEqual(rows[3]["color"], "forest green")
                self.assertEqual(rows[3]["_extension"]["color"]["action"], "kept_provided")

    def test_a_field_whose_extractions_are_judged_wrong_is_dropped(self):
        review = lambda p: {"results": {str(c["id"]): c["field"] != "color" for c in p["cases"]}}
        result, rows, _ = self.run_with(review=review)
        self.assertIn("precision 0.00", result.enrichment["color"]["dropped"])
        self.assertNotIn("color:filled", result.extension_counts)
        self.assertIn("material:filled", result.extension_counts)
        self.assertIsNone(rows[0]["color"])  # the provided value was empty

    def test_a_field_with_nothing_found_in_the_sample_is_dropped(self):
        enrich = {"enrich": {"material": [*TEXT, {"op": "find_terms", "terms": {"titanium": "steel"}}]}}
        result, _, _ = self.run_with(enrich=enrich)
        self.assertIn("no extractions", result.enrichment["material"]["dropped"])

    def test_a_pure_copy_of_an_already_mapped_column_is_sent_back_to_the_model(self):
        copy = {"enrich": {"material": [{"op": "col", "source": "catalog", "name": "product_name"}, {"op": "strip"}]}}  # title already reads product_name
        llm = FakeLLM(propose_mapping=queue(RETAIL_GOOD), review_fields=rule_review, propose_enrichment=queue(copy, ENRICH), review_extractions=ALL_RIGHT)
        result = Engine(llm, self.CFG, Store(self.tmp / "store"), self.tmp / "out").process(spec("retail"), self.retail_sources())
        self.assertEqual([t for t, _ in llm.payloads].count("propose_enrichment"), 2)
        retry = next(p for t, p in llm.payloads if t == "propose_enrichment" and "previous_error" in p)
        self.assertIn("only copies column", retry["previous_error"])
        self.assertIn("material", result.enrichment)

    def test_a_model_that_gives_no_usable_enrichment_proposal_does_not_fail_a_signed_off_mapping(self):
        copy = {"enrich": {"material": [{"op": "col", "source": "catalog", "name": "product_name"}, {"op": "strip"}]}}  # refused each time: a pure copy of a mapped column
        llm = FakeLLM(propose_mapping=queue(RETAIL_GOOD), review_fields=rule_review, propose_enrichment=queue(copy, copy, copy), review_extractions=ALL_RIGHT)
        result = Engine(llm, self.CFG, Store(self.tmp / "store"), self.tmp / "out").process(spec("retail"), self.retail_sources())
        self.assertEqual(result.status, "locked_new")  # it was "error" with 0 rows, and the customer saw "0 results"
        self.assertGreater(result.rows_out, 0)
        self.assertIn("enrichment skipped", result.enrichment["(all fields)"]["dropped"])
        self.assertIn("only copies column", result.enrichment["(all fields)"]["dropped"])

    def test_a_suggestion_the_schema_does_not_accept_is_dropped_and_counted(self):
        enrich = {"category": {"pipeline": [*TEXT, {"op": "find_terms", "terms": {"jacket": "Apparel > Coats"}}], "mode": "fill_empty", "winner": None}}
        mapping = validate_mapping({"vertical": "retail", "sources": ["catalog", "stock"], "enrich": enrich,
                                    "merge": {"primary": "catalog", "key": {"catalog": "sku", "stock": "item_id"}, "how": "left"},
                                    "fields": {"id": RETAIL_GOOD["id"]}}, spec("retail"))
        stats = RunStats()
        rows = [out for _, out in run(mapping, self.retail_sources(), stats, spec("retail"))]
        self.assertGreater(stats.invalid_suggestions, 0)  # "Apparel > Coats" is not in the taxonomy
        self.assertTrue(all("_extension" not in r and "category" not in r for r in rows))

    def test_the_locked_mapping_runs_enrichment_with_no_model_calls(self):
        self.run_with()
        later = self.engine(FakeLLM(), self.CFG)
        result = later.process(spec("retail"), self.retail_sources(n=300, seed=2))
        self.assertEqual((result.status, result.llm_calls), ("reused", 0))
        self.assertEqual(result.extension_counts["material:filled"], 300)

    def category_run(self, german=False, review=lambda p: {i["label"]: True for i in p["items"]}, no_terms=False, choose=None, cfg=None):
        terms = {"Jackets & Coats": ["jacket", "coat"], "Bags & Backpacks": ["backpack", "bag"], "Kitchen Appliances": ["kitchen", "appliance"],
                 "Lighting": ["lamp", "lighting"], "Shoes": ["sneakers", "shoe"], "Audio": ["headphones", "audio"], "Wallets & Accessories": ["wallet"],
                 "Jacken & Mäntel": ["jacket", "coat"], "Taschen & Rucksäcke": ["backpack", "bag"], "Küchengeräte": ["kitchen", "appliance"],
                 "Beleuchtung": ["lamp", "lighting"], "Schuhe": ["sneakers", "shoe"], "Portemonnaies": ["wallet"]}
        enrich = {"enrich": {"category": [{"op": "col", "source": "catalog", "name": "category"}, {"op": "classify", "vocabulary": "test_categories"}]}}
        llm = FakeLLM(propose_mapping=queue(RETAIL_GOOD), review_fields=rule_review, propose_enrichment=queue(enrich), review_extractions=ALL_RIGHT,
                      classify_terms=lambda p: {label: ([] if no_terms else terms[label]) for label in p["labels"]},
                      classify_choose=choose or (lambda p: {i["label"]: 0 for i in p["items"]}), classify_review=review)  # the top candidate unless told otherwise, and the judge agrees
        cat, stock = make_retail(self.tmp / "retail", german_categories=german)
        eng = Engine(llm, cfg or self.CFG, Store(self.tmp / "store"), self.tmp / "out")
        result = eng.process(spec("retail"), {"catalog": Source("catalog", cat), "stock": Source("stock", stock)})
        return result, [json.loads(line) for line in Path(result.output_path).read_text().splitlines()], llm

    def test_a_customer_category_is_classified_once_per_label_into_the_taxonomy(self):
        for german in (False, True):
            with self.subTest(german=german):
                shutil.rmtree(self.tmp / "store", ignore_errors=True)
                result, rows, llm = self.category_run(german)
                self.assertEqual(rows[0]["category"], "Apparel > Jackets & Coats")  # row 0 is a jacket
                self.assertEqual({r["category"] for r in rows if r["title"].strip().split()[1] == "Desk"}, {"Home > Lighting"})
                self.assertEqual([t for t, _ in llm.payloads].count("classify_terms"), 1)  # one batch for the 7 distinct labels, not 600 rows
                self.assertEqual([t for t, _ in llm.payloads].count("classify_choose"), 1)
                self.assertEqual([t for t, _ in llm.payloads].count("classify_review"), 1)  # every choice is judged once, in one batch
                mapping = Store(self.tmp / "store").locked("default/test_retail", self.fp())[1]
                table = next(op for op in mapping["enrich"]["category"]["pipeline"] if op["op"] == "map")["values"]
                self.assertEqual(len(table), 7)

    def test_the_model_sees_example_products_for_each_label_in_every_step(self):
        result, rows, llm = self.category_run()
        steps = {t: p for t, p in llm.payloads if t in ("classify_terms", "classify_choose", "classify_review")}
        examples = steps["classify_terms"]["examples"]
        self.assertEqual(set(examples), set(steps["classify_terms"]["labels"]))  # every label has examples
        for titles in examples.values():
            self.assertTrue(1 <= len(titles) <= self.CFG.classify_examples and len(set(titles)) == len(titles) and all(len(t) <= 80 for t in titles))
        for t in ("classify_choose", "classify_review"):
            for item in steps[t]["items"]:
                self.assertEqual(item["examples"], examples[item["label"]])
        self.assertTrue(any("Jacket" in title for title in examples["Jackets & Coats"]))  # the products of that label, not another's
        self.assertIn("candidates", steps["classify_review"]["items"][0])  # the judge sees the alternatives, so it can say another fits better
        self.assertIn("chosen", steps["classify_review"]["items"][0])

    def test_the_example_products_widen_the_shortlist_when_the_label_alone_names_nothing(self):
        result, rows, llm = self.category_run(german=True, no_terms=True)  # the model gave no words for the labels
        choose = next(p for t, p in llm.payloads if t == "classify_choose")
        bags = next(i for i in choose["items"] if i["label"] == "Taschen & Rucksäcke")
        self.assertIn("Bags > Backpacks", bags["candidates"])  # found through "Premium Backpack" and the like

    def test_a_classification_the_model_cannot_answer_costs_that_field_not_the_run(self):
        enrich = {"enrich": {"category": [{"op": "col", "source": "catalog", "name": "category"}, {"op": "classify", "vocabulary": "test_categories"}], **ENRICH["enrich"]}}
        llm = FakeLLM(propose_mapping=queue(RETAIL_GOOD), review_fields=rule_review, propose_enrichment=queue(enrich), review_extractions=ALL_RIGHT,
                      classify_terms=lambda p: "I cannot answer this", classify_choose=lambda p: {})
        cat, stock = make_retail(self.tmp / "retail2")
        result = Engine(llm, self.CFG, Store(self.tmp / "store"), self.tmp / "out").process(spec("retail"), {"catalog": Source("catalog", cat), "stock": Source("stock", stock)})
        self.assertEqual(result.status, "locked_new")  # the run goes on
        self.assertTrue(result.enrichment["category"]["dropped"].startswith("classification failed"))
        self.assertEqual(result.extension_counts["material:filled"], 600)  # and the other text searches stand

    def test_a_choice_the_judge_rejects_is_left_empty_and_reported(self):
        result, rows, llm = self.category_run(review=lambda p: {i["label"]: i["label"] != "Audio" for i in p["items"]})
        headphones = [r for r in rows if r["title"].strip().split()[1] == "Headphones"]
        self.assertTrue(headphones and all(not r["category"] for r in headphones))  # no doubtful category
        self.assertEqual(rows[0]["category"], "Apparel > Jackets & Coats")  # the others are untouched
        summary = result.enrichment["category"]
        self.assertEqual((summary["labels_judged"], list(summary["labels_rejected"])), (7, ["Audio"]))
        self.assertTrue(any("1 of 7 category labels" in n for n in result.notes))
        self.assertEqual(summary["labels_recovered"], 0)
        from transformer import report
        built = report.build(job="j", customer="default", schema="test_retail", result=result, inputs=[], seconds=1.0, model_seconds=1.0, at="2026-12-03T00:00:00+00:00")
        entry = next(e for e in built["enrichment"] if e["field"] == "category")
        self.assertEqual((entry["labels_judged"], list(entry["labels_rejected"])), (7, ["Audio"]))  # the customer's report names the labels that were left empty

    def retry_run(self, again, review):
        """The judge rejects 'Audio' the first time; `again` answers the second choice for it, `review` the second judgment."""
        calls = {"review": 0}

        def judge(p):
            calls["review"] += 1
            if calls["review"] == 1:
                return {i["label"]: i["label"] != "Audio" for i in p["items"]}
            return review(p)
        result, rows, llm = self.category_run(review=judge, choose=lambda p: {i["label"]: (again(i) if "not" in i else 0) for i in p["items"]})
        return result, rows, llm

    def test_a_label_the_judge_rejects_gets_one_more_choice_and_a_better_one_is_kept(self):
        result, rows, llm = self.retry_run(again=lambda i: 1, review=lambda p: {i["label"]: True for i in p["items"]})
        chooses = [p for t, p in llm.payloads if t == "classify_choose"]
        self.assertEqual(len(chooses), 2)
        asked = chooses[1]["items"]
        self.assertEqual([i["label"] for i in asked], ["Audio"])  # only the rejected label
        self.assertEqual(asked[0]["not"], [0])  # and the model is told which candidate was judged wrong
        headphones = [r for r in rows if r["title"].strip().split()[1] == "Headphones"]
        self.assertTrue(headphones)
        self.assertEqual({r["category"] for r in headphones}, {asked[0]["candidates"][1]})
        summary = result.enrichment["category"]
        self.assertEqual((summary["labels_recovered"], summary["labels_rejected"]), (1, {}))
        self.assertFalse(any("category labels no choice held up" in n for n in result.notes))

    def test_a_second_choice_is_judged_too_and_a_repeat_of_the_rejected_one_counts_for_nothing(self):
        for name, again, review in (("rejected again", lambda i: 1, lambda p: {i["label"]: False for i in p["items"]}),
                                    ("the same entry again", lambda i: 0, lambda p: {i["label"]: True for i in p["items"]}),
                                    ("no choice", lambda i: None, lambda p: {i["label"]: True for i in p["items"]})):
            with self.subTest(name):
                shutil.rmtree(self.tmp / "store", ignore_errors=True)
                result, rows, llm = self.retry_run(again, review)
                self.assertTrue(all(not r["category"] for r in rows if r["title"].strip().split()[1] == "Headphones"))
                summary = result.enrichment["category"]
                self.assertEqual((summary["labels_recovered"], list(summary["labels_rejected"])), (0, ["Audio"]))
                self.assertTrue(any("1 of 7 category labels" in n for n in result.notes))

    def test_a_retry_the_model_cannot_answer_leaves_the_first_judgment_standing(self):
        shutil.rmtree(self.tmp / "store", ignore_errors=True)
        result, rows, llm = self.category_run(review=lambda p: {i["label"]: i["label"] != "Audio" for i in p["items"]}, choose=lambda p: "not json" if "not" in p["items"][0] else {i["label"]: 0 for i in p["items"]})
        self.assertEqual(rows[0]["category"], "Apparel > Jackets & Coats")  # the field is kept
        self.assertEqual(list(result.enrichment["category"]["labels_rejected"]), ["Audio"])
        self.assertNotIn("dropped", result.enrichment["category"])

    def test_a_category_lookup_the_model_writes_into_the_mapping_goes_to_the_text_search_step_as_it_is(self):
        mapping = dict(RETAIL_GOOD, category=[col("catalog", "category"), {"op": "classify", "vocabulary": "test_categories"}])
        llm = FakeLLM(propose_mapping=queue(mapping), review_fields=rule_review, propose_enrichment=queue(ENRICH), review_extractions=ALL_RIGHT,
                      classify_terms=lambda p: {label: ["jacket", "coat"] for label in p["labels"]}, classify_choose=lambda p: {i["label"]: 0 for i in p["items"]},
                      classify_review=lambda p: {i["label"]: True for i in p["items"]})
        cat, stock = make_retail(self.tmp / "retail3")
        result = Engine(llm, self.CFG, Store(self.tmp / "store"), self.tmp / "out").process(spec("retail"), {"catalog": Source("catalog", cat), "stock": Source("stock", stock)})
        self.assertEqual(result.status, "locked_new")
        self.assertEqual([t for t, _ in llm.payloads].count("propose_mapping"), 1)  # no repair round for it
        self.assertEqual([t for t, _ in llm.payloads].count("repair_mapping"), 0)
        asked = next(p for t, p in llm.payloads if t == "propose_enrichment")
        self.assertNotIn("category", asked["target_fields"])  # the model has said how already
        self.assertIn("labels_judged", result.enrichment["category"])  # and the lookup was made and judged like any other
        self.assertNotIn("category", Store(self.tmp / "store").locked("default/test_retail", self.fp())[1]["fields"])

    def test_a_category_lookup_left_over_from_an_earlier_version_is_not_applied_when_a_later_one_maps_the_field_plainly(self):
        lookup = [col("catalog", "category"), {"op": "classify", "vocabulary": "test_categories"}]
        first = dict(RETAIL_SWAPPED, material=lookup)  # fails the review, so the engine asks for a repair
        fixed = dict(RETAIL_GOOD, material=[col("catalog", "category")])  # and the repair maps the field plainly
        llm = FakeLLM(propose_mapping=queue(first), repair_mapping=queue(fixed), review_fields=rule_review, propose_enrichment=queue({"enrich": {"color": ENRICH["enrich"]["color"]}}), review_extractions=ALL_RIGHT)
        result = self.engine(llm, self.CFG).process(spec("retail"), self.retail_sources())  # classify_terms is not set up: asking for it would fail the test
        self.assertEqual(result.status, "locked_new")
        self.assertNotIn("labels_judged", result.enrichment.get("material", {}))

    def test_the_cases_the_model_judges_for_a_field_are_spread_over_the_customers_categories(self):
        cfg = dataclasses.replace(self.CFG, enrich_review_cases=14)
        result, rows, llm = self.category_run(cfg=cfg)
        judged = next(p for t, p in llm.payloads if t == "review_extractions")["cases"]
        by_label = Counter(x["text"] for x in judged if x["field"] == "category")
        self.assertEqual((len(by_label), sum(by_label.values()), max(by_label.values())), (7, 14, 2))  # two of each of the 7 categories, not the first 14 rows

    def test_cases_to_judge_are_taken_one_category_after_another(self):
        groups = {"a": [f"a{i}" for i in range(50)], "b": ["b0", "b1"], "c": ["c0"]}
        self.assertEqual(Engine._spread(groups, 6), ["a0", "b0", "c0", "a1", "b1", "a2"])
        self.assertEqual(len(Engine._spread(groups, 100)), 53)  # fewer than asked for: all of them
        self.assertEqual(Engine._spread({}, 5), [])

    def test_the_customers_own_category_column_is_found_from_a_classified_field_or_a_mapped_category(self):
        classified = {"category": {"pipeline": [{"op": "col", "source": "catalog", "name": "kategorie"}, {"op": "map", "values": {}, "default": None}]}}
        self.assertEqual(Engine._category_column({"fields": {}}, classified), ("catalog", "kategorie"))
        self.assertEqual(Engine._category_column({"fields": {"product_type": [col("catalog", "typ")]}}, {}), ("catalog", "typ"))
        self.assertIsNone(Engine._category_column({"fields": {"title": [col("catalog", "t")]}}, {}))

    def test_found_values_are_judged_in_batches_and_a_case_the_model_skips_is_not_counted(self):
        sizes = []

        def review(p):
            sizes.append(len(p["cases"]))
            return {"results": {str(c["id"]): True for c in p["cases"][::2]}}  # answers every second case only
        cfg = dataclasses.replace(self.CFG, enrich_review_cases=30, enrich_review_batch=25)
        llm = FakeLLM(propose_mapping=queue(RETAIL_GOOD), review_fields=rule_review, propose_enrichment=queue(ENRICH), review_extractions=review)
        result = Engine(llm, cfg, Store(self.tmp / "store"), self.tmp / "out").process(spec("retail"), self.retail_sources())
        self.assertTrue(len(sizes) >= 2 and max(sizes) <= 25)  # two fields of up to 30 cases, never more than 25 in one call
        for f in ("color", "material"):
            s = result.enrichment[f]
            self.assertTrue(0 < s["cases_reviewed"] < 30, s)  # the skipped ones are left out of the count
            self.assertEqual(s["precision"], 1.0)

    def test_a_category_lookup_judged_label_by_label_is_not_dropped_by_the_case_review_but_other_fields_still_are(self):
        enrich = {"enrich": {"category": [{"op": "col", "source": "catalog", "name": "category"}, {"op": "classify", "vocabulary": "test_categories"}], **ENRICH["enrich"]}}
        none_right = lambda p: {"results": {str(c["id"]): False for c in p["cases"]}}
        llm = FakeLLM(propose_mapping=queue(RETAIL_GOOD), review_fields=rule_review, propose_enrichment=queue(enrich), review_extractions=none_right,
                      classify_terms=lambda p: {label: ["jacket", "coat"] for label in p["labels"]}, classify_choose=lambda p: {i["label"]: 0 for i in p["items"]},
                      classify_review=lambda p: {i["label"]: True for i in p["items"]})
        cat, stock = make_retail(self.tmp / "retail4")
        result = Engine(llm, self.CFG, Store(self.tmp / "store"), self.tmp / "out").process(spec("retail"), {"catalog": Source("catalog", cat), "stock": Source("stock", stock)})
        self.assertNotIn("dropped", result.enrichment["category"])  # kept, although the case review said no to every case
        self.assertEqual(result.enrichment["category"]["precision"], 0.0)  # and the number is still reported
        self.assertTrue(result.enrichment["color"]["dropped"].startswith("precision"))  # a text search is judged by its cases alone

    def test_a_judge_that_does_not_answer_for_a_label_does_not_remove_its_choice(self):
        result, rows, _ = self.category_run(review=lambda p: {})
        self.assertEqual(rows[0]["category"], "Apparel > Jackets & Coats")
        self.assertEqual(result.enrichment["category"]["labels_rejected"], {})

    def test_a_label_with_no_candidate_stays_empty_instead_of_guessing(self):
        shortlist = category_candidates(["gadget"], spec("retail").vocabularies["test_categories"])
        self.assertEqual(shortlist, [])
        self.assertEqual(category_candidates(["jacket", "coat"], spec("retail").vocabularies["test_categories"])[0], "Apparel > Jackets & Coats")

    def test_a_reused_mapping_whose_values_moved_is_rechecked_even_though_it_is_structurally_valid(self):
        self.engine(FakeLLM(propose_mapping=queue(RETAIL_GOOD), review_fields=rule_review)).process(spec("retail"), self.retail_sources())
        cheap = self.retail_sources(n=300, seed=2, price_scale=0.001)  # prices 1000 times smaller, still valid numbers
        llm = FakeLLM(review_fields=rule_review)
        result = self.engine(llm).process(spec("retail"), cheap)
        self.assertEqual(result.iterations[0]["iteration"], "drift")
        self.assertTrue(any("price" in p for p in result.iterations[0]["problems"]))
        self.assertEqual((result.status, result.version), ("locked_new", 2))  # the model re-checked it and the new profile is locked
        self.assertGreater(result.llm_calls, 0)


class TestUnits(unittest.TestCase):
    def test_term_scanner_matches_whole_words_longest_first(self):
        sc = TermScanner({"navy blue": "navy blue", "navy": "navy blue", "red": "red", "reduced": "sale"})
        self.assertEqual(sc.find("a navy blue bag"), "navy blue")
        self.assertEqual(sc.find("reduced price"), "sale")  # not "red" inside "reduced"
        self.assertIsNone(sc.find("red and navy blue"))  # two different values: unique mode gives nothing
        self.assertEqual(sc.find("red and navy blue", "first"), "red")
        self.assertIsNone(sc.find("nothing here"))
        self.assertIsNone(sc.find(None))
        self.assertIsNone(TermScanner({"978": "EUR"}).find("code 978"))  # digit-only spellings are not scanned

    def test_drift_compare_flags_moved_values_and_ignores_noise(self):
        base = {"price": {"fill": 1.0, "median": 700.0}, "color": {"fill": 0.8, "shares": {"red": 0.5, "blue": 0.5}}}
        same = {"price": {"fill": 1.0, "median": 650.0}, "color": {"fill": 0.78, "shares": {"red": 0.45, "blue": 0.55}}}
        self.assertEqual(drift.compare(base, same, 100), [])
        moved = {"price": {"fill": 1.0, "median": 0.7}, "color": {"fill": 0.3, "shares": {"red": 1.0}}}
        problems = " | ".join(drift.compare(base, moved, 100))
        self.assertIn("price: median value is 0.7", problems)
        self.assertIn("color: filled in 30%", problems)
        self.assertIn("color: value shares moved", problems)
        self.assertEqual(drift.compare(None, moved, 100), [])  # a mapping locked before profiles existed is not blocked


if __name__ == "__main__":
    unittest.main()


class TestVocabulariesAndRules(Base):
    def test_vocab_op_normalises_known_spellings_and_passes_unknown_ones_on(self):
        sp = spec("retail")
        v = sp.vocabularies["test_availability"]
        self.assertEqual(v.normalize(" In  STOCK "), "in_stock")
        self.assertIsNone(v.normalize("verfügbar"))
        self.assertTrue(v.contains("in_stock"))
        self.assertFalse(v.contains("in stock"))  # the output must hold the canonical value exactly

    def test_customer_synonyms_fix_unknown_spellings_without_the_model_changing_anything(self):
        german = self.retail_sources(german_stock=True)
        llm = lambda: FakeLLM(propose_mapping=queue(RETAIL_GOOD), repair_mapping=queue(RETAIL_GOOD), review_fields=rule_review)
        without = self.engine(llm()).process(spec("retail"), german)
        self.assertEqual(without.status, "needs_review")
        self.assertTrue(any("'availability'" in p for p in without.report.problems))
        self.assertIn("synonyms.test_availability", without.review_path.read_text())  # tells the person what to edit
        with_rules = Engine(llm(), CFG, Store(self.tmp / "store2"), self.tmp / "out2").process(spec("retail", "acme"), german)
        self.assertEqual(with_rules.status, "locked_new")

    def test_a_synonym_added_later_takes_effect_on_the_next_file_without_the_model(self):
        cfg_dir = self.tmp / "cfg"
        shutil.copytree(TEST_CONFIG, cfg_dir)
        (cfg_dir / "customers" / "late.json").write_text(json.dumps({"customer": "late"}))
        german = self.retail_sources(german_stock=True)
        first = self.engine(FakeLLM(propose_mapping=queue(RETAIL_GOOD), repair_mapping=queue(RETAIL_GOOD), review_fields=rule_review)
                            ).process(spec("retail", "late", cfg_dir), german)
        self.assertEqual(first.status, "needs_review")
        (cfg_dir / "customers" / "late.json").write_text(json.dumps(
            {"customer": "late", "synonyms": {"test_availability": {"in_stock": ["ja"], "out_of_stock": ["nein"]}}}))
        # the draft is not locked, so this onboards again; the point is the schema loads the new spelling
        second = self.engine(FakeLLM(propose_mapping=queue(RETAIL_GOOD), review_fields=rule_review)
                             ).process(spec("retail", "late", cfg_dir), german)
        self.assertEqual(second.status, "locked_new")

    def test_pinned_fields_cannot_be_overridden_by_the_model(self):
        wrong = dict(RETAIL_GOOD, currency=[{"op": "const", "value": "USD"}])
        llm = FakeLLM(propose_mapping=queue(wrong), review_fields=rule_review)
        result = self.engine(llm).process(spec("retail", "acme"), self.retail_sources())
        self.assertEqual(result.status, "locked_new")
        first = json.loads(Path(result.output_path).read_text().splitlines()[0])
        self.assertEqual(first["currency"], "EUR")
        payload = llm.payloads[0][1]
        self.assertEqual(payload["customer_rules"]["pinned_fields"], ["currency"])
        self.assertIn("price_eur", payload["customer_rules"]["hints"]["price"])

    def test_a_merge_key_in_the_customer_rules_skips_scoring_and_the_model(self):
        llm = FakeLLM(propose_mapping=queue(RETAIL_GOOD), review_fields=rule_review)  # on tied data a choose_merge_key call would fail the test
        result = self.engine(llm).process(spec("retail", "fixedkey"), self.tied_sources())
        self.assertEqual(result.status, "locked_new")

    def test_changing_the_customer_rules_makes_the_engine_recheck_a_locked_mapping(self):
        cfg_dir = self.tmp / "cfg"
        shutil.copytree(TEST_CONFIG, cfg_dir)
        sources = self.retail_sources()
        eng = self.engine(FakeLLM(propose_mapping=queue(RETAIL_GOOD), review_fields=rule_review))
        eng.process(spec("retail", "acme", cfg_dir), sources)
        unchanged = self.engine(FakeLLM()).process(spec("retail", "acme", cfg_dir), sources)
        self.assertEqual(unchanged.status, "reused")
        rules = json.loads((cfg_dir / "customers" / "acme.json").read_text())
        rules["hints"]["title"] = "product_name holds the title, with stray spaces"
        (cfg_dir / "customers" / "acme.json").write_text(json.dumps(rules))
        llm = FakeLLM(review_fields=rule_review)  # no proposal needed: the locked mapping still passes
        changed = self.engine(llm).process(spec("retail", "acme", cfg_dir), sources)
        self.assertEqual(changed.status, "locked_new")
        self.assertEqual(changed.version, 2)
        self.assertEqual([t for t, _ in llm.payloads], ["review_fields"])

    def test_bad_config_is_refused_with_a_clear_message(self):
        cfg_dir = self.tmp / "cfg"
        shutil.copytree(TEST_CONFIG, cfg_dir)
        (cfg_dir / "customers" / "bad.json").write_text(json.dumps({"customer": "bad", "pins": {"nope": [{"op": "const", "value": 1}]}}))
        with self.assertRaisesRegex(ConfigError, "field 'nope' is not in"):
            spec("retail", "bad", cfg_dir)
        (cfg_dir / "customers" / "bad.json").write_text(json.dumps({"customer": "bad", "synonyms": {"test_availability": {"maybe": ["x"]}}}))
        with self.assertRaisesRegex(ConfigError, "not a value"):
            spec("retail", "bad", cfg_dir)
        (cfg_dir / "vocabularies" / "test_availability.json").write_text(json.dumps(
            {"name": "test_availability", "kind": "closed", "values": {"a": ["x"], "b": ["X"]}}))
        self.assertTrue(any("both" in e for e in check_config(cfg_dir)))

    def test_an_open_vocabulary_accepts_custom_values_but_a_closed_one_does_not(self):
        from transformer.validate import is_valid
        sp = spec("retail")
        closed = sp.fields["availability"]
        self.assertFalse(is_valid(closed, "someday", sp.vocabularies))
        self.assertTrue(is_valid(dict(closed, open=True), "someday", sp.vocabularies))
        self.assertFalse(is_valid(dict(closed, open=True), 42, sp.vocabularies))

    def test_category_shortlist_puts_the_exact_leaf_first_in_the_real_taxonomy(self):
        vocab = build_spec(ROOT / "config", "google_merchant_product").vocabularies["google_product_category"]
        self.assertEqual(category_candidates(["shoe"], vocab)[0], "Apparel & Accessories > Shoes")
        self.assertEqual(category_candidates(["backpack"], vocab)[0], "Luggage & Bags > Backpacks")
        self.assertIn("Apparel & Accessories > Clothing > Outerwear > Coats & Jackets", category_candidates(["jacket", "coat"], vocab))

    def test_the_shipped_config_is_consistent(self):
        self.assertEqual(check_config(ROOT / "config"), [])


class TestModels(unittest.TestCase):
    @staticmethod
    def response(cost):
        body = json.dumps({"choices": [{"message": {"content": "{}"}}],
                           "usage": {"cost": cost, "prompt_tokens": 100, "completion_tokens": 10}}).encode()
        resp = mock.MagicMock()
        resp.__enter__.return_value = __import__("io").BytesIO(body)
        return resp

    def test_each_task_uses_the_model_the_config_names_for_it(self):
        cfg = Config(model="m/default", models={"repair_mapping": "m/strong"})
        llm = OpenRouterLLM(cfg, api_key="test")
        sent = []
        with mock.patch("urllib.request.urlopen", side_effect=lambda req, timeout: sent.append(json.loads(req.data)["model"]) or self.response(0.01)):
            llm.complete("propose_mapping", {})
            llm.complete("repair_mapping", {})
        self.assertEqual(sent, ["m/default", "m/strong"])
        self.assertEqual(llm.by_task["repair_mapping"]["model"], "m/strong")

    def test_unknown_task_names_in_the_config_are_refused(self):
        with self.assertRaises(ValueError):
            Config(models={"propose": "x"})

    def test_a_run_stops_when_the_cost_limit_is_reached(self):
        llm = OpenRouterLLM(Config(max_cost_usd=0.05), api_key="test")
        with mock.patch("urllib.request.urlopen", return_value=self.response(0.06)):
            llm.complete("propose_mapping", {})
            with self.assertRaises(BudgetExceeded):
                llm.complete("propose_mapping", {})


class TestModelAnswers(unittest.TestCase):
    """What the client does with an answer that is cut off or empty (a real run once got `content: null` with finish_reason `length`)."""

    @staticmethod
    def reply(content, finish="stop", cost=0.01, thought=None):
        usage = {"cost": cost, "prompt_tokens": 100, "completion_tokens": 10}
        if thought is not None:
            usage["completion_tokens_details"] = {"reasoning_tokens": thought}
        body = json.dumps({"choices": [{"message": {"content": content}, "finish_reason": finish}], "usage": usage}).encode()
        resp = mock.MagicMock()
        resp.__enter__.return_value = __import__("io").BytesIO(body)
        return resp

    def test_what_the_config_says_about_thinking_and_room_is_what_is_sent(self):
        sent = []
        capture = lambda req, timeout: sent.append(json.loads(req.data)) or self.reply("{}")
        with mock.patch("urllib.request.urlopen", side_effect=capture):
            OpenRouterLLM(Config(reasoning_effort="none", max_output_tokens=9000), api_key="t").complete("propose_mapping", {})
            OpenRouterLLM(Config(reasoning_effort=""), api_key="t").complete("propose_mapping", {})
        self.assertEqual((sent[0]["reasoning"], sent[0]["max_tokens"]), ({"effort": "none"}, 9000))
        self.assertNotIn("reasoning", sent[1])  # "" leaves it to the model
        self.assertEqual(Config().reasoning_effort, "none")  # the shipped default: no thinking for JSON steps
        with self.assertRaises(ValueError):
            Config(reasoning_effort="lots")
        with self.assertRaises(ValueError):
            Config(max_output_tokens=10)

    def test_an_answer_that_was_cut_off_fails_at_once_says_why_and_is_paid_for_once(self):
        llm = OpenRouterLLM(Config(), api_key="t")
        with mock.patch("urllib.request.urlopen", return_value=self.reply(None, "length", cost=0.066, thought=4096)) as urlopen:
            with self.assertRaises(ModelAnswerError) as cm:
                llm.complete("propose_enrichment", {})
        self.assertEqual(urlopen.call_count, 1)  # the same request would be cut off again at the same price
        self.assertEqual(llm.spent, 0.066)  # and the money it cost is counted
        self.assertIn("ran out of room", str(cm.exception))
        self.assertIn("4096 of them spent thinking", str(cm.exception))

    def test_an_empty_answer_gets_one_more_try_and_both_tries_are_counted(self):
        llm = OpenRouterLLM(Config(), api_key="t")
        with mock.patch("urllib.request.urlopen", side_effect=[self.reply(None, cost=0.02), self.reply('{"a": 1}', cost=0.03)]):
            self.assertEqual(llm.complete("propose_mapping", {}), '{"a": 1}')
        self.assertEqual((llm.spent, llm.by_task["propose_mapping"]["calls"]), (0.05, 2))
        again = OpenRouterLLM(Config(), api_key="t")
        with mock.patch("urllib.request.urlopen", side_effect=[self.reply("  "), self.reply(None), AssertionError("a third try")]):
            with self.assertRaises(ModelAnswerError) as cm:
                again.complete("propose_mapping", {})
        self.assertIn("empty answer twice", str(cm.exception))

    def test_a_reply_without_text_from_any_model_is_a_clean_error_not_a_crash(self):
        from transformer.brain import LLMOutputError, parse_json
        with self.assertRaises(LLMOutputError):
            parse_json(None)

    def test_the_first_json_object_of_a_reply_is_taken_even_with_more_text_after_it(self):
        from transformer.brain import parse_json
        self.assertEqual(parse_json('Here you go:\n{"a": {"b": [1, 2]}}\n{"c": 3}'), {"a": {"b": [1, 2]}})  # a second object, as a model sometimes adds
        self.assertEqual(parse_json('{"a": 1} (see {the note})'), {"a": 1})  # a remark with braces

    def test_a_crashed_run_still_reports_what_it_spent(self):
        class Costly(FakeLLM):
            spent = 0.0

            def complete(self, task, payload):
                self.spent += 0.05
                raise ModelAnswerError("cut off")

        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            catalog = tmp / "catalog.csv"
            catalog.write_text("sku,product_name\n1,Shirt\n2,Shoe\n")
            engine = Engine(Costly(), Config(), Store(tmp / "store"), tmp / "out")
            (result,) = engine.process_batch([(spec("retail"), {"catalog": Source("catalog", catalog)})])
        self.assertEqual((result.status, result.llm_calls), ("error", 1))
        self.assertAlmostEqual(result.cost_usd, 0.05)  # it was 0.0 before, so a crash cost nothing on the books


class TestClaudeCli(unittest.TestCase):
    CFG = Config(provider="claude-cli", model="haiku", models={"repair_mapping": "sonnet"}, max_calls=2)

    @staticmethod
    def done(stdout="{}", code=0):
        return mock.Mock(returncode=code, stdout=stdout, stderr="boom")

    def test_it_calls_the_local_command_with_the_task_model_and_no_tools(self):
        llm = make_llm(self.CFG)
        self.assertIsInstance(llm, ClaudeCliLLM)
        with mock.patch("subprocess.run", return_value=self.done('{"ok": 1}')) as run:
            self.assertEqual(llm.complete("propose_mapping", {"a": 1}), '{"ok": 1}')
            llm.complete("repair_mapping", {})
        first, second = run.call_args_list
        self.assertEqual(first.args[0][:3], ["claude", "-p", "--model"])
        self.assertEqual(first.args[0][3], "haiku")
        self.assertEqual(second.args[0][3], "sonnet")
        self.assertIn("--tools", first.args[0])
        self.assertEqual(first.args[0][first.args[0].index("--tools") + 1], "")
        self.assertIn('"a": 1', first.kwargs["input"])
        self.assertEqual(llm.by_task["repair_mapping"]["model"], "sonnet")

    def test_a_failing_command_raises_and_the_call_limit_stops_a_run(self):
        llm = make_llm(self.CFG)
        with mock.patch("subprocess.run", return_value=self.done(code=1)):
            with self.assertRaisesRegex(RuntimeError, "boom"):
                llm.complete("propose_mapping", {})
        with mock.patch("subprocess.run", return_value=self.done()):
            llm.complete("propose_mapping", {})
            with self.assertRaises(BudgetExceeded):
                llm.complete("propose_mapping", {})

    def test_only_claude_aliases_are_accepted_with_this_provider(self):
        with self.assertRaises(ValueError):
            Config(provider="claude-cli", model="anthropic/claude-haiku-5.5")
        with self.assertRaises(ValueError):
            Config(provider="nope")
