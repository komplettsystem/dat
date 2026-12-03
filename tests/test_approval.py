"""A new or changed mapping can be made for a person to look at (review) and is then locked and run only when that person approves it (approve): the page's Run
is the approval; over the API it is a second call with the version. Until then nothing is locked and nothing is written, so a script's plain run never uses a
mapping nobody has seen."""
import io
import json
import unittest
from pathlib import Path

from tests.fakes import FakeLLM, col, queue, rule_review
from tests.fixtures import make_retail
from tests.test_engine import Base as EngineBase
from tests.test_engine import spec
from tests.test_report_and_files import UploadBase
from tests.test_service import ApiBase
from tests.test_structure import CFG, ONE, variant
from transformer.engine import Engine
from transformer.sources import Source
from transformer.store import Store


class TestReviewThenApprove(EngineBase):
    def setUp(self):
        super().setUp()
        self.cat, _ = make_retail(self.tmp / "retail")
        self.scope = "default/test_retail"

    def process(self, llm, path=None, **kw):
        self.llm = llm
        source = {"catalog": Source("catalog", path or self.cat)}
        return Engine(llm, CFG, Store(self.tmp / "store"), self.tmp / "out", **kw).process(spec("retail"), source)

    def locked_fps(self):
        return [p.name for p in (self.tmp / "store" / self.scope).iterdir() if (p / "locked").exists()]

    def matched(self):
        return self.process(FakeLLM(propose_mapping=queue(ONE), review_fields=rule_review), review=True)

    def test_a_new_mapping_made_for_review_is_saved_but_not_locked_and_nothing_is_written(self):
        result = self.matched()
        self.assertEqual((result.status, result.version), ("matched", 1))
        self.assertGreater(result.llm_calls, 0)
        self.assertIsNone(result.output_path)
        self.assertEqual(list((self.tmp / "out").rglob("*")), [])  # no output, no folder
        self.assertEqual(self.locked_fps(), [])
        (fp,) = [p.name for p in (self.tmp / "store" / self.scope).iterdir()]
        mapping, meta = Store(self.tmp / "store").load(self.scope, fp, 1)
        self.assertTrue(meta["awaiting_approval"])
        self.assertEqual(set(mapping["fields"]), set(ONE))

    def test_the_person_gets_the_mapping_in_words_how_the_sample_fares_and_the_first_rows(self):
        result = self.matched()
        self.assertIn('from the column "sku" of catalog', result.mapping_lines["id"])
        self.assertEqual(result.field_checks["id"], {"fill": 1.0, "valid": 1.0})
        columns, rows = result.preview["columns"], result.preview["rows"]
        self.assertEqual(len(rows), 10)
        self.assertEqual(columns[:2], ["id", "title"])
        self.assertTrue(all(len(r) == len(columns) for r in rows))
        self.assertTrue(all(isinstance(v, (str, int, float, bool, type(None))) for r in rows for v in r))
        self.assertTrue(all(r[columns.index("id")].startswith("A-") for r in rows))

    def test_asking_for_review_again_shows_the_mapping_that_still_waits_and_does_not_pay_for_a_new_one(self):
        first = self.matched()
        again = self.process(FakeLLM(), review=True)  # no model answers: a call would fail the test
        self.assertEqual((again.status, again.version, again.llm_calls, again.cost_usd), ("matched", first.version, 0, 0))
        self.assertEqual(again.mapping_lines, first.mapping_lines)
        self.assertEqual(again.preview["columns"], first.preview["columns"])
        self.assertEqual(len(again.preview["rows"]), 10)
        self.assertIn("still waiting for your approval", " ".join(again.notes))
        self.assertEqual(len(list((self.tmp / "store" / self.scope).rglob("v*.json"))), 1)  # no second version
        done = self.process(FakeLLM(), approve=first.version)
        self.assertEqual((done.status, done.llm_calls), ("locked_new", 0))

    def test_a_waiting_mapping_made_under_other_settings_is_not_shown_again(self):
        import dataclasses
        self.matched()
        changed = dataclasses.replace(spec("retail"), config_hash="changed settings")
        engine = Engine(FakeLLM(propose_mapping=queue(ONE), review_fields=rule_review), CFG, Store(self.tmp / "store"), self.tmp / "out", review=True)
        result = engine.process(changed, {"catalog": Source("catalog", self.cat)})
        self.assertEqual((result.status, result.version), ("matched", 2))  # a new one under the new settings

    def test_a_waiting_mapping_that_no_longer_passes_on_the_file_is_not_shown_again(self):
        self.matched()
        broken = self.tmp / "broken.csv"
        broken.write_text(self.cat.read_text(encoding="utf-8").replace("https://shop.example/p/", "n/a-"), encoding="utf-8")
        fixed = dict(ONE, link=[{"op": "const", "value": "https://shop.example/x"}])
        result = self.process(FakeLLM(repair_mapping=queue(fixed), review_fields=rule_review), broken, review=True)  # the waiting one fails on this file: it is repaired into a new version, not made from nothing
        self.assertEqual((result.status, result.version), ("matched", 2))
        self.assertGreater(result.llm_calls, 0)

    def test_match_again_makes_a_new_mapping_even_when_one_waits(self):
        self.matched()
        fresh = self.process(FakeLLM(propose_mapping=queue(ONE), review_fields=rule_review), rematch=True, review=True)
        self.assertEqual((fresh.status, fresh.version), ("matched", 2))
        self.assertGreater(fresh.llm_calls, 0)

    def test_a_waiting_mapping_made_under_other_settings_is_not_approved(self):
        import dataclasses
        self.matched()
        changed = dataclasses.replace(spec("retail"), config_hash="the schema or the customer's rules changed in between")
        result = Engine(FakeLLM(), CFG, Store(self.tmp / "store"), self.tmp / "out", approve=1).process(changed, {"catalog": Source("catalog", self.cat)})
        self.assertEqual((result.status, result.rows_out), ("needs_match", 0))  # not repaired and locked behind anyone's back
        self.assertEqual(self.locked_fps(), [])
        self.assertIn("changed since", " ".join(result.notes))

    def test_a_plain_run_does_not_use_a_mapping_that_waits_for_approval(self):
        self.matched()
        later = self.process(FakeLLM(propose_mapping=queue(ONE), review_fields=rule_review))  # a script: no review, no approve
        self.assertEqual((later.status, later.version), ("locked_new", 2))  # it made its own: the waiting one was not taken for approved
        self.assertGreater(later.llm_calls, 0)

    def test_approving_locks_the_version_and_writes_the_output_with_no_model_call(self):
        self.matched()
        result = self.process(FakeLLM(), approve=1)  # a model call would fail the test
        self.assertEqual((result.status, result.llm_calls, result.rows_out), ("locked_new", 0, 600))
        self.assertEqual(len(self.locked_fps()), 1)
        self.assertEqual(Store(self.tmp / "store").locked(self.scope, self.locked_fps()[0])[0], 1)
        self.assertTrue(Path(result.output_path).exists())
        again = self.process(FakeLLM(), approve=1)  # the same approval twice is just a run with the locked mapping
        self.assertEqual((again.status, again.llm_calls), ("reused", 0))

    def test_approving_what_is_not_waiting_runs_nothing_and_says_to_match_again(self):
        self.matched()
        for version in (2, 7):
            result = self.process(FakeLLM(), approve=version)
            self.assertEqual((result.status, result.rows_out), ("needs_match", 0), version)
            self.assertIn("no mapping waiting for approval", " ".join(result.notes))
        self.assertEqual(self.locked_fps(), [])
        renamed = variant(self.cat, self.tmp / "renamed.csv", rename={"price_eur": "price"})  # a file with other columns has no waiting mapping
        self.assertEqual(self.process(FakeLLM(), renamed, approve=1).status, "needs_match")
        self.assertEqual(self.locked_fps(), [])

    def test_a_saved_version_that_was_never_made_for_approval_cannot_be_approved(self):
        self.matched()
        (fp,) = [p.name for p in (self.tmp / "store" / self.scope).iterdir()]
        store = Store(self.tmp / "store")
        mapping, _ = store.load(self.scope, fp, 1)
        store.save(self.scope, fp, mapping, {"draft": True})  # version 2: a best attempt that never passed, not something a person was asked about
        result = self.process(FakeLLM(), approve=2)
        self.assertEqual((result.status, result.rows_out), ("needs_match", 0))
        self.assertEqual(self.locked_fps(), [])

    def test_a_mapping_that_does_not_pass_on_the_file_it_is_approved_for_is_not_locked_or_repaired_behind_the_back(self):
        self.matched()
        broken = self.tmp / "broken.csv"
        broken.write_text(self.cat.read_text(encoding="utf-8").replace("https://shop.example/p/", "n/a-"), encoding="utf-8")  # same columns, links that are not links
        result = self.process(FakeLLM(), broken, approve=1)  # no repair answer: it must not ask the model
        self.assertEqual(result.status, "needs_match")
        self.assertIn("does not pass its checks", " ".join(result.notes))
        self.assertEqual(self.locked_fps(), [])
        self.assertEqual(list((self.tmp / "out").rglob("*.jsonl")), [])

    def test_an_approved_mapping_that_still_fits_runs_at_once_even_when_review_is_asked_for(self):
        self.process(FakeLLM(propose_mapping=queue(ONE), review_fields=rule_review))
        result = self.process(FakeLLM(), review=True)
        self.assertEqual((result.status, result.llm_calls, result.rows_out), ("reused", 0, 600))  # nothing new to look at

    def test_matching_again_for_review_on_a_changed_file_waits_too_and_remembers_where_it_started(self):
        self.process(FakeLLM(propose_mapping=queue(ONE), review_fields=rule_review))
        renamed = variant(self.cat, self.tmp / "renamed.csv", rename={"price_eur": "price"})
        fixed = dict(ONE, price=[col("catalog", "price"), {"op": "number", "decimal": ","}])
        result = self.process(FakeLLM(repair_mapping=queue(fixed), review_fields=rule_review), renamed, rematch=True, review=True)
        self.assertEqual(result.status, "matched")
        self.assertIn("Fitted to this file again", " ".join(result.notes))
        self.assertEqual(len(self.locked_fps()), 1)  # only the first, approved mapping is locked
        done = self.process(FakeLLM(), renamed, approve=result.version)
        self.assertEqual((done.status, done.rows_out), ("locked_new", 600))
        self.assertEqual(len(self.locked_fps()), 2)


class TestReviewThroughTheService(UploadBase):
    def setUp(self):
        super().setUp()
        self.use_plans(min_minutes_between_runs=10, cache_identical_runs=True, storage=["upload"])
        self.upload_feeds()
        self.llm = FakeLLM(propose_mapping=queue(__import__("tests.fakes", fromlist=["RETAIL_GOOD"]).RETAIL_GOOD), review_fields=rule_review)

    def test_a_run_for_review_stops_with_the_mapping_and_the_preview_and_costs_no_wait(self):
        record = self.svc.run_job("acme_catalog", enforce=True, review=True)
        self.assertEqual((record["status"], record["rows"]), ("matched", 0))
        self.assertNotIn("download", record)
        self.assertNotIn("report", record)
        self.assertEqual(record["approval"]["version"], 1)
        self.assertEqual({m["field"] for m in record["mapping"]}, {"id", "title", "price", "currency", "availability", "link", "color", "stock_quantity"})
        self.assertEqual(len(record["preview"]["rows"]), 10)
        self.assertEqual(self.svc.list_outputs("acme"), [])
        self.llm = FakeLLM()
        done = self.svc.run_job("acme_catalog", enforce=True, approve=1)  # right away: the match did not start the 10 minute wait
        self.assertEqual((done["status"], done["model_calls"], done["rows"]), ("locked_new", 0, 600))
        self.assertEqual(done["report"], "catalog.report.json")
        self.assertEqual(self.svc.usage.model_runs_since("acme", __import__("transformer.usage", fromlist=["now"]).now() - __import__("datetime").timedelta(days=1)), 1)  # the match used the model, the approval did not

    def test_what_is_shown_to_the_person_is_not_kept_in_the_run_log(self):
        self.svc.run_job("acme_catalog", enforce=True, review=True)
        log = next(self.t.glob("state/runs/*.jsonl")).read_text().splitlines()
        last = json.loads(log[-1])
        self.assertEqual(last["status"], "matched")
        self.assertNotIn("preview", last)  # rows of the customer's data
        self.assertNotIn("mapping", last)  # their spellings
        self.assertNotIn("A-1000", "\n".join(log))

    def test_a_refused_request_leaves_the_job_free_to_run(self):
        for review, approve in (("yes", None), (False, "x"), (False, 0), (False, True), (False, -1)):
            with self.subTest(review=review, approve=approve), self.assertRaises(ValueError):
                self.svc.run_job("acme_catalog", enforce=True, review=review, approve=approve)
        self.assertEqual(self.svc.run_job("acme_catalog", enforce=True, review=True)["status"], "matched")  # not stuck as running

    def test_a_script_with_a_push_token_gets_no_rows_and_no_mapping(self):
        record = self.svc.run_job("acme_catalog", enforce=True, review=True)
        pushed = self.svc.for_push({"state": "done", "result": record})["result"]
        self.assertEqual(pushed["status"], "matched")
        self.assertNotIn("preview", pushed)
        self.assertNotIn("mapping", pushed)
        self.assertIn("Open the service page", " ".join(pushed["notes"]))


class TestReviewOverHttp(ApiBase):
    def test_the_run_call_takes_review_as_true_or_false_and_approve_as_a_version_number_only(self):
        for body in ({"review": "yes"}, {"review": 1}, {"approve": "x"}, {"approve": 0}, {"approve": True}, {"approve": 1.5}):
            self.assertEqual(self.call("POST", "/jobs/acme_catalog/run", body, token=self.ACME)[0], 400, body)
        seen = []
        original = self.svc.start_run
        self.svc.start_run = lambda job, **kw: seen.append((kw["review"], kw["approve"])) or original(job, **kw)
        status, answer = self.call("POST", "/jobs/acme_catalog/run", {"review": True, "approve": 3}, token=self.ACME)
        self.assertEqual(status, 202)
        import time
        while self.svc.run_state(answer["run_id"])["state"] == "running":
            time.sleep(0.05)
        self.assertEqual(seen, [(True, 3)])


if __name__ == "__main__":
    unittest.main()
