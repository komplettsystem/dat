"""A customer changes where one field of its own job comes from. Only a feed and a column are taken (never steps); the change is kept in that job alone;
the mapping that was waiting for approval is kept and only that field changes, with no new proposal; and it can be undone."""
import dataclasses
import json
import unittest

from tests.fakes import RETAIL_GOOD, FakeLLM, col, queue, rule_review
from tests.test_engine import Base as EngineBase
from tests.test_engine import spec
from tests.test_report_and_files import UploadBase
from tests.test_service import ApiBase
from tests.test_structure import CFG, ONE
from transformer.engine import Engine
from transformer.schemas import ConfigError
from transformer.service import Service
from transformer.sources import Source
from transformer.store import Store

JOB = "acme--shop"


class PinsBase(UploadBase):
    def setUp(self):
        super().setUp()
        self.use_plans(min_minutes_between_runs=None, cache_identical_runs=False, storage=["upload"])
        self.upload_feeds()
        self.svc.create_customer_job("acme", "shop", "test_retail", {"catalog": "catalog.csv", "stock": "stock.csv"})
        self.llm = FakeLLM(propose_mapping=queue(RETAIL_GOOD), review_fields=rule_review)

    def review(self, **kw):
        return self.svc.run_job(JOB, enforce=True, review=True, **kw)

    @staticmethod
    def entry(record, field):
        return next(m for m in record["mapping"] if m["field"] == field)


class TestEditingKeepsTheTextSearch(EngineBase):
    def test_the_text_search_rules_of_the_waiting_mapping_stay_and_are_not_proposed_again(self):
        from tests.test_engine import ENRICH, ALL_RIGHT
        cat, stock = __import__("tests.fixtures", fromlist=["make_retail"]).make_retail(self.tmp / "retail")
        srcs = {"catalog": Source("catalog", cat), "stock": Source("stock", stock)}
        cfg = dataclasses.replace(CFG, enrich_enabled=True, enrich_review_cases=100)
        first = Engine(FakeLLM(propose_mapping=queue(RETAIL_GOOD), review_fields=rule_review, propose_enrichment=queue(ENRICH), review_extractions=ALL_RIGHT),
                       cfg, Store(self.tmp / "store"), self.tmp / "out", review=True).process(spec("retail"), srcs)
        self.assertEqual(first.status, "matched")
        self.assertEqual(set(first.enrichment), {"color", "material"})
        base = spec("retail")
        pinned = dataclasses.replace(base, rules=dataclasses.replace(base.rules, pins={"link": [col("catalog", "image_url")]}), config_hash="with the change")
        llm = FakeLLM(review_fields=rule_review)  # no propose_enrichment, no review_extractions: asking for them would fail the test
        second = Engine(llm, cfg, Store(self.tmp / "store"), self.tmp / "out", review=True).process(pinned, srcs)
        self.assertEqual((second.status, second.version), ("matched", 2))
        self.assertEqual(set(second.enrichment), {"color", "material"})
        by = {m["field"]: m for m in second.mapping_detail}
        self.assertEqual(by["link"]["source"]["column"], "image_url")
        self.assertIn("(found in the text)", by["material"]["how"])  # the text search of the first draft is still there
        self.assertNotIn("propose_enrichment", [t for t, _ in llm.payloads])

    def enriched_run(self, **kw):
        from tests.test_engine import ENRICH, ALL_RIGHT
        cat, stock = __import__("tests.fixtures", fromlist=["make_retail"]).make_retail(self.tmp / "retail")
        srcs = {"catalog": Source("catalog", cat), "stock": Source("stock", stock)}
        cfg = dataclasses.replace(CFG, enrich_enabled=True, enrich_review_cases=100)
        first = Engine(FakeLLM(propose_mapping=queue(RETAIL_GOOD), review_fields=rule_review, propose_enrichment=queue(ENRICH), review_extractions=ALL_RIGHT),
                       cfg, Store(self.tmp / "store"), self.tmp / "out", **kw).process(spec("retail"), srcs)
        return first, srcs, cfg

    def test_a_change_to_an_approved_mapping_keeps_its_text_search_and_asks_for_no_new_one(self):
        first, srcs, cfg = self.enriched_run()  # approved the plain way, with the text search
        self.assertEqual(first.status, "locked_new")
        base = spec("retail")
        pinned = dataclasses.replace(base, rules=dataclasses.replace(base.rules, pins={"link": [col("catalog", "image_url")]}), config_hash="with the change")
        llm = FakeLLM(review_fields=rule_review)  # no propose_enrichment, no review_extractions
        second = Engine(llm, cfg, Store(self.tmp / "store"), self.tmp / "out", review=True).process(pinned, srcs)
        self.assertEqual(second.status, "matched")
        self.assertEqual(set(second.enrichment), {"color", "material"})
        self.assertNotIn("propose_enrichment", [t for t, _ in llm.payloads])

    def test_the_settings_hash_without_pins_moves_with_the_rules_but_not_with_the_persons_pins(self):
        from tests.test_engine import TEST_CONFIG
        from transformer.schemas import build_spec
        plain = build_spec(TEST_CONFIG, "test_retail")
        pinned = build_spec(TEST_CONFIG, "test_retail", None, None, {"link": [col("catalog", "image_url")]})
        self.assertNotEqual(plain.config_hash, pinned.config_hash)  # a pin is a change of settings ...
        self.assertEqual(plain.base_hash, pinned.base_hash)  # ... but not one that the text search depends on
        other = build_spec(TEST_CONFIG, "test_events")
        self.assertNotEqual(plain.base_hash, other.base_hash)

    def test_a_waiting_mapping_gets_a_new_text_search_when_the_rules_changed_not_only_a_pin(self):
        from tests.test_engine import ENRICH, ALL_RIGHT
        first, srcs, cfg = self.enriched_run(review=True)
        self.assertEqual(first.status, "matched")
        base = spec("retail")
        other_rules = dataclasses.replace(base, config_hash="rules changed", base_hash="rules changed")
        llm = FakeLLM(review_fields=rule_review, propose_enrichment=queue(ENRICH), review_extractions=ALL_RIGHT)
        second = Engine(llm, cfg, Store(self.tmp / "store"), self.tmp / "out", review=True).process(other_rules, srcs)
        self.assertIn("propose_enrichment", [t for t, _ in llm.payloads])

    def test_a_change_of_the_rules_that_is_not_a_pin_asks_for_a_new_text_search(self):
        from tests.test_engine import ENRICH, ALL_RIGHT
        first, srcs, cfg = self.enriched_run()
        base = spec("retail")
        other_rules = dataclasses.replace(base, config_hash="rules changed", base_hash="rules changed")
        llm = FakeLLM(review_fields=rule_review, propose_enrichment=queue(ENRICH), review_extractions=ALL_RIGHT)
        second = Engine(llm, cfg, Store(self.tmp / "store"), self.tmp / "out", review=True).process(other_rules, srcs)
        self.assertEqual(second.status, "matched")
        self.assertIn("propose_enrichment", [t for t, _ in llm.payloads])  # something other than the person's pins changed: the model looks at the text again

    def test_a_field_the_person_pins_is_no_longer_searched_for_in_the_text(self):
        from tests.test_engine import ENRICH, ALL_RIGHT
        cat, stock = __import__("tests.fixtures", fromlist=["make_retail"]).make_retail(self.tmp / "retail")
        srcs = {"catalog": Source("catalog", cat), "stock": Source("stock", stock)}
        cfg = dataclasses.replace(CFG, enrich_enabled=True, enrich_review_cases=100)
        Engine(FakeLLM(propose_mapping=queue(RETAIL_GOOD), review_fields=rule_review, propose_enrichment=queue(ENRICH), review_extractions=ALL_RIGHT),
               cfg, Store(self.tmp / "store"), self.tmp / "out", review=True).process(spec("retail"), srcs)
        base = spec("retail")
        pinned = dataclasses.replace(base, rules=dataclasses.replace(base.rules, pins={"material": [col("catalog", "category")]}), config_hash="with the change")
        second = Engine(FakeLLM(review_fields=rule_review), cfg, Store(self.tmp / "store"), self.tmp / "out", review=True).process(pinned, srcs)
        by = {m["field"]: m for m in second.mapping_detail}
        self.assertEqual(by["material"]["source"]["column"], "category")
        self.assertNotIn("(found in the text)", by["material"]["how"])  # the chosen column, not the text search
        self.assertEqual(set(second.enrichment), {"color"})


class TestChangingAField(PinsBase):
    def test_the_mapping_that_waited_is_kept_and_only_the_changed_field_differs_with_no_new_proposal(self):
        first = self.review()
        self.assertEqual(first["status"], "matched")
        self.svc.set_job_pin(JOB, "link", "catalog", "image_url")
        self.llm = FakeLLM(review_fields=rule_review)  # no propose_mapping, no repair_mapping: a model call for them would fail the test
        second = self.review()
        self.assertEqual((second["status"], second["approval"]["version"]), ("matched", 2))
        self.assertIn("applied to the mapping that was waiting", " ".join(second["notes"]))
        self.assertEqual(self.entry(second, "link")["source"], {"feed": "catalog", "column": "image_url"})
        self.assertTrue(self.entry(second, "link")["pinned"])
        for m in first["mapping"]:
            if m["field"] != "link":
                self.assertEqual(self.entry(second, m["field"])["how"], m["how"], m["field"])  # everything else is as it was
        link = second["preview"]["columns"].index("link")
        self.assertTrue(all(row[link].startswith("https://cdn.shop.example/img/") for row in second["preview"]["rows"]))  # the column the person chose
        self.llm = FakeLLM()
        done = self.svc.run_job(JOB, enforce=True, approve=2)
        self.assertEqual((done["status"], done["model_calls"], done["rows"]), ("locked_new", 0, 600))
        out = self.svc.output_file("acme", done["download"]).read_text().splitlines()
        self.assertTrue(json.loads(out[0])["link"].startswith("https://cdn.shop.example/img/"))

    def test_the_steps_of_the_field_stay_and_only_the_column_changes(self):
        self.review()
        self.svc.set_job_pin(JOB, "price", "catalog", "long_text")
        pinned = json.loads((self.svc.jobs_dir / f"{JOB}.json").read_text())["pins"]["price"]
        self.assertEqual(pinned, [{"op": "col", "source": "catalog", "name": "long_text"}, *RETAIL_GOOD["price"][1:]])  # the number step the model wrote is kept

    def test_a_field_can_be_left_empty_unless_it_is_required(self):
        self.review()
        out = self.svc.set_job_pin(JOB, "color", empty=True)
        self.assertEqual(out["pinned"], "left empty")
        self.llm = FakeLLM(review_fields=rule_review)
        record = self.review()
        self.assertNotIn("color", {m["field"] for m in record["mapping"]})
        self.assertIn("color", record["unmapped"])
        with self.assertRaises(ConfigError) as cm:
            self.svc.set_job_pin(JOB, "price", empty=True)
        self.assertIn("required", str(cm.exception))

    def test_a_field_that_is_empty_can_be_added_from_a_column(self):
        first = self.review()
        self.assertIn("material", first["unmapped"])
        self.svc.set_job_pin(JOB, "material", "catalog", "category")
        self.llm = FakeLLM(review_fields=rule_review)
        second = self.review()
        self.assertEqual(self.entry(second, "material")["source"], {"feed": "catalog", "column": "category"})
        self.assertNotIn("material", second["unmapped"])

    def test_the_columns_the_person_may_choose_from_are_names_only(self):
        record = self.review()
        self.assertEqual(sorted(record["columns"]), ["catalog", "stock"])
        self.assertIn("sku", record["columns"]["catalog"])
        self.assertEqual(self.entry(record, "id")["source"], {"feed": "catalog", "column": "sku"})
        self.assertTrue(self.entry(record, "id")["required"])
        self.assertNotIn("A-1000", json.dumps(record["columns"]))  # no values

    def test_undoing_a_change_brings_back_the_mapping_that_was_waiting_first(self):
        first = self.review()
        self.svc.set_job_pin(JOB, "link", "catalog", "image_url")
        self.llm = FakeLLM(review_fields=rule_review)
        self.assertEqual(self.review()["approval"]["version"], 2)
        self.svc.clear_job_pin(JOB, "link")
        self.llm = FakeLLM()  # nothing to ask the model: the first version is back
        again = self.review()
        self.assertEqual((again["status"], again["approval"]["version"], again["model_calls"]), ("matched", 1, 0))
        self.assertEqual(again["mapping"], first["mapping"])
        with self.assertRaises(FileNotFoundError):
            self.svc.clear_job_pin(JOB, "link")  # nothing left to undo
        self.assertNotIn("pins", json.loads((self.svc.jobs_dir / f"{JOB}.json").read_text()))

    def test_undoing_a_change_to_an_approved_mapping_gives_the_field_back_as_it_was_before_the_change(self):
        self.svc.run_job(JOB, enforce=True)  # approved the plain way: link comes from the column link
        self.svc.set_job_pin(JOB, "link", "catalog", "image_url")
        self.llm = FakeLLM(review_fields=rule_review)
        changed = self.review()
        self.assertEqual(self.entry(changed, "link")["source"]["column"], "image_url")
        self.llm = FakeLLM()
        self.svc.run_job(JOB, enforce=True, approve=changed["approval"]["version"])  # the changed mapping is the approved one now
        self.svc.clear_job_pin(JOB, "link")
        self.llm = FakeLLM(review_fields=rule_review)
        undone = self.review()
        self.assertEqual(self.entry(undone, "link")["source"]["column"], "link")  # the model's column, not the one the person had chosen
        self.assertFalse(self.entry(undone, "link")["pinned"])

    def test_undoing_a_change_made_before_any_other_mapping_waited_gives_the_field_back_without_a_new_proposal(self):
        self.svc.set_job_pin(JOB, "link", "catalog", "image_url")  # the change comes first: the first mapping is made with it
        first = self.review()
        self.assertEqual(self.entry(first, "link")["source"]["column"], "image_url")
        self.svc.clear_job_pin(JOB, "link")
        self.llm = FakeLLM(review_fields=rule_review)  # a proposal would fail the test
        second = self.review()
        self.assertEqual((second["status"], second["approval"]["version"]), ("matched", 2))
        self.assertEqual(self.entry(second, "link")["source"]["column"], "link")  # what the model had mapped, kept in the draft for this
        self.assertFalse(self.entry(second, "link")["pinned"])

    def test_a_change_to_an_approved_mapping_makes_a_new_waiting_version_from_it(self):
        self.svc.run_job(JOB, enforce=True)  # approved the plain way
        self.svc.set_job_pin(JOB, "link", "catalog", "image_url")
        self.llm = FakeLLM(review_fields=rule_review)
        record = self.review()
        self.assertEqual((record["status"], record["approval"]["version"]), ("matched", 2))
        self.assertEqual(self.entry(record, "link")["source"]["column"], "image_url")
        self.assertEqual(self.svc.status(JOB)["locked"]["version"], 1)  # the approved one stays in use until the new one is approved


class TestWhatIsRefused(PinsBase):
    def test_a_job_file_with_changes_that_are_not_a_map_of_steps_is_refused(self):
        path = self.svc.jobs_dir / f"{JOB}.json"
        data = json.loads(path.read_text())
        for bad in ("x", [1], {"link": "a column"}, {f"f{i}": [] for i in range(101)}):
            path.write_text(json.dumps(dict(data, pins=bad)))
            with self.subTest(bad=str(bad)[:20]), self.assertRaises(ConfigError):
                self.svc.job(JOB)
        path.write_text(json.dumps(dict(data, pins={"link": []})))
        self.assertEqual(self.svc.job(JOB).pins, {"link": []})

    def test_a_job_the_operator_made_cannot_be_changed_here(self):
        with self.assertRaises(ConfigError) as cm:
            self.svc.set_job_pin("acme_catalog", "link", "catalog", "image_url")
        self.assertIn("set up by the operator", str(cm.exception))

    def test_an_unknown_field_feed_or_column_and_a_step_that_does_not_fit_are_refused_and_nothing_is_saved(self):
        self.review()
        for args in (("nope", "catalog", "sku"), ("link", "nofeed", "sku"), ("link", "catalog", "no_such_column"), ("link", "catalog", ""), ("link", "catalog", None), ("link", "catalog", "a\nb")):
            with self.subTest(args=args), self.assertRaises(ConfigError):
                self.svc.set_job_pin(JOB, *args)
        self.assertNotIn("pins", json.loads((self.svc.jobs_dir / f"{JOB}.json").read_text()))

    def test_a_column_that_is_not_a_plain_name_is_refused_even_before_any_mapping_says_which_columns_there_are(self):
        for column in ("", "  ", "a\nb", "x" * 201, None, 7):
            with self.subTest(column=column), self.assertRaises(ConfigError):
                self.svc.set_job_pin(JOB, "link", "catalog", column)  # no review run yet: the job has no list of columns to compare with
        self.assertNotIn("pins", json.loads((self.svc.jobs_dir / f"{JOB}.json").read_text()))

    def test_a_change_is_for_one_job_only(self):
        self.svc.create_customer_job("acme", "other", "test_retail", {"catalog": "catalog.csv"})
        self.svc.set_job_pin(JOB, "link", "catalog", "image_url")
        mine, other = self.svc._spec_of(self.svc.job(JOB)), self.svc._spec_of(self.svc.job("acme--other"))
        self.assertIn("link", mine.rules.pins)
        self.assertNotIn("link", other.rules.pins)
        self.assertNotEqual(mine.config_hash, other.config_hash)  # and a mapping made for one is not taken for the other's settings


class TestEveryDraftKnowsTheColumns(EngineBase):
    def test_a_mapping_that_does_not_pass_still_records_the_columns_so_a_change_can_be_checked_against_them(self):
        from tests.fakes import RETAIL_SWAPPED
        srcs = {k: Source(k, p) for k, p in zip(("catalog", "stock"), __import__("tests.fixtures", fromlist=["make_retail"]).make_retail(self.tmp / "retail"))}
        llm = FakeLLM(propose_mapping=queue(RETAIL_SWAPPED), repair_mapping=queue(RETAIL_SWAPPED), review_fields=rule_review)
        result = Engine(llm, CFG, Store(self.tmp / "store"), self.tmp / "out", review=True).process(spec("retail"), srcs)
        self.assertEqual(result.status, "needs_review")
        self.assertIn("price", {m["field"] for m in result.mapping_detail})  # shown to the person with what fails, so a field can be changed
        self.assertIn("sku", result.source_columns["catalog"])
        (fp,) = [p.name for p in (self.tmp / "store" / "default" / "test_retail").iterdir()]
        _, meta = Store(self.tmp / "store").load("default/test_retail", fp, result.version)
        self.assertIn("sku", meta["structure"]["catalog"]["columns"])


class TestWhatAFieldWasBeforeTheChange(EngineBase):
    def test_it_is_kept_through_a_repair_round_that_repeats_the_field_with_the_persons_column(self):
        from tests.fakes import RETAIL_SWAPPED
        srcs = {k: Source(k, p) for k, p in zip(("catalog", "stock"), __import__("tests.fixtures", fromlist=["make_retail"]).make_retail(self.tmp / "retail"))}
        base = spec("retail")
        pinned = dataclasses.replace(base, rules=dataclasses.replace(base.rules, pins={"link": [col("catalog", "image_url")]}), config_hash="pinned")
        wrong_price = dict(RETAIL_GOOD, price=RETAIL_SWAPPED["price"])  # the first proposal needs a repair
        repeated = dict(RETAIL_GOOD, link=[col("catalog", "image_url")])  # the model's repair repeats the field as it sees it: with the person's column
        llm = FakeLLM(propose_mapping=queue(wrong_price), repair_mapping=queue(repeated), review_fields=rule_review)
        store = Store(self.tmp / "store")
        result = Engine(llm, CFG, store, self.tmp / "out", review=True).process(pinned, srcs)
        self.assertEqual(result.status, "matched")
        (fp,) = [p.name for p in (self.tmp / "store" / "default" / "test_retail").iterdir()]
        self.assertEqual(store.load("default/test_retail", fp, result.version)[1]["overridden"], {"link": RETAIL_GOOD["link"]})  # what the model first had, not the person's own choice repeated back


class TestAChangeForAColumnTheFileLacks(EngineBase):
    def test_it_is_left_out_with_a_note_instead_of_failing_the_run(self):
        cat, _ = __import__("tests.fixtures", fromlist=["make_retail"]).make_retail(self.tmp / "retail")
        base = spec("retail")
        pinned = dataclasses.replace(base, rules=dataclasses.replace(base.rules, pins={"link": [col("catalog", "gone")]}))
        llm = FakeLLM(propose_mapping=queue(ONE), review_fields=rule_review)
        result = Engine(llm, CFG, Store(self.tmp / "store"), self.tmp / "out").process(pinned, {"catalog": Source("catalog", cat)})
        self.assertEqual(result.status, "locked_new")
        self.assertIn('Your change for "link" was not applied: this file has no column "gone".', result.notes)
        self.assertEqual(result.rows_out, 600)


class TestChangingAFieldOverHttp(ApiBase):
    def setUp(self):
        super().setUp()
        self.svc.create_customer_job("acme", "shop", "test_retail", {"catalog": "catalog.csv"})

    def test_a_feed_and_a_column_are_taken_and_nothing_else(self):
        for body in ({"feed": "catalog", "column": "sku", "ops": [{"op": "const", "value": "x"}]}, {"feed": "catalog", "column": "sku", "steps": []}, {"empty": "yes"}, {"feed": "catalog"}, {}):
            self.assertEqual(self.call("PUT", f"/jobs/{JOB}/pins/link", body, token=self.ACME)[0], 400, body)
        status, answer = self.call("PUT", f"/jobs/{JOB}/pins/link", {"feed": "catalog", "column": "image_url"}, token=self.ACME)
        self.assertEqual((status, answer["field"]), (200, "link"))
        self.assertEqual(self.call("DELETE", f"/jobs/{JOB}/pins/link", token=self.ACME)[0], 200)
        self.assertEqual(self.call("DELETE", f"/jobs/{JOB}/pins/link", token=self.ACME)[0], 404)

    def test_only_the_owner_may_change_it_and_a_script_token_may_not(self):
        self.assertEqual(self.call("PUT", f"/jobs/{JOB}/pins/link", {"feed": "catalog", "column": "image_url"}, token=self.BETA)[0], 404)  # not found: not yours
        push = self.svc.create_token("acme", "push", "script")["token"]
        self.assertEqual(self.call("PUT", f"/jobs/{JOB}/pins/link", {"feed": "catalog", "column": "image_url"}, token=push)[0], 403)
        self.assertEqual(self.call("PUT", f"/jobs/{JOB}/pins/link", {"feed": "catalog", "column": "image_url"})[0], 401)
        self.assertEqual(self.call("PUT", "/jobs/acme_catalog/pins/link", {"feed": "catalog", "column": "image_url"}, token=self.ACME)[0], 400)  # the operator's job


if __name__ == "__main__":
    unittest.main()
