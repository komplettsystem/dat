"""A recheck of a locked mapping must not make it poorer, and must not repeat itself forever."""
import json
import unittest
from pathlib import Path

from tests.fakes import RETAIL_GOOD, FakeLLM, queue, rule_review
from tests.fixtures import make_retail
from tests.test_engine import ALL_RIGHT, ENRICH, Base, col, spec
from transformer import drift
from transformer.config import Config
from transformer.engine import Engine
from transformer.sources import Source
from transformer.store import Store


class Recheck(Base):
    CFG = Config(sample_size=100, enrich_enabled=True, enrich_review_cases=100, output_format="jsonl")

    def engine_of(self, llm, cfg=None):
        return Engine(llm, cfg or self.CFG, Store(self.tmp / "store"), self.tmp / "out")

    def lock_first(self):
        llm = FakeLLM(propose_mapping=queue(RETAIL_GOOD), review_fields=rule_review, propose_enrichment=queue(ENRICH), review_extractions=ALL_RIGHT)
        first = self.engine_of(llm).process(spec("retail"), self.retail_sources())
        self.assertEqual((first.status, first.version), ("locked_new", 1))
        return first

    def saved(self, version):
        d = self.fp_dir()
        (fp,) = [p for p in d.iterdir() if p.is_dir()]
        return json.loads((fp / f"v{version}.json").read_text())

    def price_text_changed(self):
        cat, stock = make_retail(self.tmp / "retail2", n=300, seed=3)
        cat.write_text(cat.read_text().replace("€", "EUR pro Stück"))
        return {"catalog": Source("catalog", cat), "stock": Source("stock", stock)}

    FIXED = dict(RETAIL_GOOD, price=[col("catalog", "price_eur"), {"op": "regex", "pattern": r"^([\d.,]+)"}, {"op": "number", "decimal": ","}])


class TestTextSearchSurvivesARecheck(Recheck):
    def test_the_rules_that_worked_stay_when_the_model_proposes_nothing_this_time(self):
        self.lock_first()
        llm = FakeLLM(review_fields=rule_review, propose_enrichment=queue({}), review_extractions=ALL_RIGHT)
        result = self.engine_of(llm).process(spec("retail"), self.retail_sources(n=300, seed=2, price_scale=0.001))  # values moved: a recheck
        self.assertEqual((result.status, result.version), ("locked_new", 2))
        self.assertEqual(sorted(self.saved(2)["mapping"]["enrich"]), ["color", "material"])  # a rebuilt mapping used to start without them
        self.assertEqual({f: s["carried_over"] for f, s in result.enrichment.items()}, {"color": True, "material": True})
        self.assertEqual(result.extension_counts["material:filled"], 300)

    def test_a_carried_rule_is_judged_again_and_dropped_only_with_a_measured_reason(self):
        self.lock_first()
        no_material = lambda p: {"results": {str(c["id"]): c["field"] != "material" for c in p["cases"]}}
        llm = FakeLLM(review_fields=rule_review, propose_enrichment=queue({}), review_extractions=no_material)
        result = self.engine_of(llm).process(spec("retail"), self.retail_sources(n=300, seed=2, price_scale=0.001))
        self.assertEqual(result.status, "locked_new")  # a measured drop is a reason, not a silent loss: it does not block the new version
        self.assertIn("precision 0.00", result.enrichment["material"]["dropped"])
        self.assertEqual(list(self.saved(2)["mapping"]["enrich"]), ["color"])

    def test_the_model_is_asked_only_for_fields_the_kept_rules_do_not_cover(self):
        self.lock_first()
        llm = FakeLLM(review_fields=rule_review, propose_enrichment=queue({}), review_extractions=ALL_RIGHT)
        self.engine_of(llm).process(spec("retail"), self.retail_sources(n=300, seed=2, price_scale=0.001))
        asked = [p for t, p in llm.payloads if t == "propose_enrichment"]
        for payload in asked:
            self.assertFalse({"color", "material"} & set(payload["target_fields"]))


class TestAnUnexplainedLossIsNotKept(Recheck):
    def test_a_repair_that_would_stop_filling_a_field_is_not_locked(self):
        self.lock_first()
        without_stock = {k: v for k, v in self.FIXED.items() if k != "stock_quantity"}
        llm = FakeLLM(repair_mapping=queue(without_stock), review_fields=rule_review, propose_enrichment=queue({}), review_extractions=ALL_RIGHT)
        eng = self.engine_of(llm)
        result = eng.process(spec("retail"), self.price_text_changed())
        self.assertEqual((result.status, result.version), ("kept_current", 1))
        self.assertEqual(eng.store.locked("default/test_retail", self.fp())[0], 1)
        self.assertTrue(result.stopped.startswith("the new version would lose: stock_quantity"))
        self.assertIn("stock_quantity", result.notes[0])

    def test_a_repair_of_the_field_the_recheck_is_about_is_kept(self):
        self.lock_first()
        llm = FakeLLM(repair_mapping=queue(self.FIXED), review_fields=rule_review, propose_enrichment=queue({}), review_extractions=ALL_RIGHT)
        result = self.engine_of(llm).process(spec("retail"), self.price_text_changed())
        self.assertEqual((result.status, result.version), ("locked_new", 2))
        self.assertEqual(result.notes, [])

    def test_the_field_a_recheck_is_about_may_end_up_less_filled(self):
        from types import SimpleNamespace
        eng = self.engine_of(FakeLLM())
        final = SimpleNamespace(sample=SimpleNamespace(rows=[({}, {"id": "A-1"})]))
        eng._seen = {"profile": {"price": {"fill": 1.0}}, "failing": ["price"], "moved": []}
        eng._subject = {"price"}  # the locked mapping failed on price: a version that fills it in fewer rows is what a repair may do
        self.assertEqual(eng._lost(spec("retail"), final, {}), [])
        eng._subject = set()
        self.assertEqual(len(eng._lost(spec("retail"), final, {})), 1)

    def test_the_fields_a_recheck_is_about_are_the_moved_the_flagged_and_the_failing(self):
        from types import SimpleNamespace
        eng = self.engine_of(FakeLLM())
        eng._flags = [SimpleNamespace(field="stock_quantity")]
        self.assertEqual(eng._subject_of(["price: median value is 3, was 1"], ["link"]), {"price", "stock_quantity", "link"})

    def test_drift_lost_names_a_field_that_empties_and_lets_the_subject_change(self):
        old = {"price": {"fill": 1.0}, "color": {"fill": 0.9}}
        self.assertEqual(drift.lost(old, {"price": {"fill": 1.0}}), ["color is filled in 90% of rows by the saved version and would be in 0%"])
        self.assertEqual(drift.lost(old, {"price": {"fill": 1.0}}, allowed={"color"}), [])
        self.assertEqual(drift.lost(old, {"price": {"fill": 0.95}, "color": {"fill": 0.8}}), [])  # two samples of one file differ a little


class TestItDoesNotAskAgainForTheSamePlace(Recheck):
    def broken(self):
        return self.retail_sources(n=300, seed=2, broken_links=True)

    def test_the_same_problem_in_the_next_file_costs_no_model_call(self):
        self.lock_first()
        seen = []
        for n in range(3):
            llm = FakeLLM(repair_mapping=queue(RETAIL_GOOD), review_fields=rule_review, propose_enrichment=queue({}), review_extractions=ALL_RIGHT)
            result = self.engine_of(llm).process(spec("retail"), self.broken())
            seen.append((result.status, len(llm.payloads), result.can_accept))
        self.assertEqual(seen[0][:2], ("kept_current", seen[0][1]))
        self.assertGreater(seen[0][1], 0)  # the first time the model looks
        self.assertEqual(seen[1:], [("kept_current", 0, False)] * 2)  # and then it does not, while the same fields fail
        self.assertIn("link", result.notes[0])

    def test_a_different_problem_than_the_one_seen_gets_its_look(self):
        self.lock_first()
        eng = self.engine_of(FakeLLM())
        eng.store.note_check("default/test_retail", self.fp(), 1, {"price": {"fill": 1.0}}, ["title"], 1)  # an earlier look at another field
        llm = FakeLLM(repair_mapping=queue(RETAIL_GOOD), review_fields=rule_review, propose_enrichment=queue({}), review_extractions=ALL_RIGHT)
        self.engine_of(llm).process(spec("retail"), self.broken())  # now the links fail
        self.assertGreater(len(llm.payloads), 0)
        self.assertEqual(eng.store.checked("default/test_retail", self.fp())["attempts"], 2)  # each look that finds nothing counts

    def test_a_check_made_for_an_older_version_does_not_apply_to_the_locked_one(self):
        self.lock_first()
        eng = self.engine_of(FakeLLM())
        eng.store.note_check("default/test_retail", self.fp(), 7, {"price": {"fill": 1.0}}, ["link"], 1)
        llm = FakeLLM(repair_mapping=queue(RETAIL_GOOD), review_fields=rule_review, propose_enrichment=queue({}), review_extractions=ALL_RIGHT)
        self.engine_of(llm).process(spec("retail"), self.broken())
        self.assertGreater(len(llm.payloads), 0)

    def test_a_new_flag_always_gets_its_look(self):
        self.lock_first()
        llm = FakeLLM(repair_mapping=queue(RETAIL_GOOD), review_fields=rule_review, propose_enrichment=queue({}), review_extractions=ALL_RIGHT)
        self.engine_of(llm).process(spec("retail"), self.broken())
        from transformer.flags import FlagStore
        flags = FlagStore(self.tmp / "flags.db")
        flags.add("default", "test_retail", "price", "looks wrong", valid_fields={"price"})
        llm = FakeLLM(repair_mapping=queue(RETAIL_GOOD), review_fields=rule_review, propose_enrichment=queue({}), review_extractions=ALL_RIGHT)
        result = Engine(llm, self.CFG, Store(self.tmp / "store"), self.tmp / "out", flags=flags).process(spec("retail"), self.broken())
        self.assertGreater(len(llm.payloads), 0)
        self.assertEqual(len(result.flags_considered), 1)

    def test_after_three_looks_it_stops_asking_even_when_the_values_differ(self):
        self.lock_first()
        eng = self.engine_of(FakeLLM())
        fp = self.fp()
        eng.store.note_check("default/test_retail", fp, 1, {"price": {"fill": 1.0, "median": 5.0}}, ["link"], drift.MAX_CHECKS)
        llm = FakeLLM(repair_mapping=queue(RETAIL_GOOD), review_fields=rule_review, propose_enrichment=queue({}), review_extractions=ALL_RIGHT)
        result = self.engine_of(llm).process(spec("retail"), self.broken())
        self.assertEqual(len(llm.payloads), 0)
        self.assertIn(f"checked {drift.MAX_CHECKS} times", result.notes[0])

    def test_a_new_locked_version_starts_with_a_clean_slate(self):
        self.lock_first()
        store = Store(self.tmp / "store")
        fp = self.fp()
        store.note_check("default/test_retail", fp, 1, {}, ["link"], 2)
        self.assertEqual(store.checked("default/test_retail", fp)["attempts"], 2)
        store.lock("default/test_retail", fp, 1)
        self.assertIsNone(store.checked("default/test_retail", fp))


class TestAcceptingMovedValues(Recheck):
    NO_SEARCH = Config(sample_size=100, enrich_enabled=False, output_format="jsonl")

    def test_moved_values_can_be_accepted_and_the_next_file_is_compared_with_them(self):
        self.lock_first()
        moved = lambda: self.retail_sources(n=300, seed=2, price_scale=0.001)
        llm = FakeLLM(review_fields=rule_review)
        first = self.engine_of(llm, self.NO_SEARCH).process(spec("retail"), moved())  # a recheck that would drop the text search: not kept
        self.assertEqual((first.status, first.version, first.can_accept), ("kept_current", 1, True))
        self.assertTrue(any("price" in line for line in first.values_moved))
        llm = FakeLLM(review_fields=rule_review)
        again = self.engine_of(llm, self.NO_SEARCH).process(spec("retail"), moved())
        self.assertEqual((again.status, len(llm.payloads)), ("reused", 0))  # known: no model call
        self.assertTrue(again.values_moved and again.can_accept)
        self.assertEqual(Store(self.tmp / "store").accept("default/test_retail"), [1])
        self.assertEqual(Store(self.tmp / "store").accept("default/test_retail"), [])  # accepted once, nothing waits any more
        llm = FakeLLM(review_fields=rule_review)
        accepted = self.engine_of(llm).process(spec("retail"), moved())
        self.assertEqual((accepted.status, len(llm.payloads), accepted.values_moved, accepted.notes), ("reused", 0, [], []))  # nothing moved any more

    def test_a_mapping_that_fails_its_checks_cannot_be_accepted_as_moved_values(self):
        self.lock_first()
        self.engine_of(FakeLLM(repair_mapping=queue(RETAIL_GOOD), review_fields=rule_review)).process(spec("retail"), self.retail_sources(n=300, seed=2, broken_links=True))
        with self.assertRaises(ValueError) as said:
            Store(self.tmp / "store").accept("default/test_retail")
        self.assertIn("link", str(said.exception))


if __name__ == "__main__":
    unittest.main()
