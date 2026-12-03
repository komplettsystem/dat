"""Step one of "a mapping is a named thing and a file is just input": a run can be told which upload to read for each feed (any name), and an output comes
with a report of what was read, how each field was filled and what was found in the text. The report expires with its output."""
import gzip
import io
import json
import time
import unittest
from datetime import datetime, timezone

from tests.fakes import RETAIL_GOOD, FakeLLM, col, queue, rule_review
from tests.test_retention import UploadBase
from tests.test_service import ApiBase
from transformer import report
from transformer.plans import PlanLimit

TEXT = [{"op": "text", "sources": [{"source": "catalog", "name": "long_text"}]}]
ENRICH = {"enrich": {"color": [*TEXT, {"op": "find_vocab", "name": "test_colors"}], "material": [*TEXT, {"op": "find_vocab", "name": "test_materials"}]}}
ALL_RIGHT = lambda p: {"results": {str(c["id"]): True for c in p["cases"]}}


class TestRunningOnAnUploadOfYourChoice(UploadBase):
    def send(self, name, source):
        data = (self.feeds / source).read_bytes()
        self.svc.save_upload("acme", name, io.BytesIO(data), len(data))

    def test_a_feed_can_be_read_from_any_upload_without_changing_the_job(self):
        self.use_plans(min_minutes_between_runs=None, cache_identical_runs=False, storage=["upload"])
        self.upload_feeds()
        self.send("catalog-2026-12-02.csv", "catalog.csv")  # a dated name, as files come
        before = json.loads(self.job_file.read_text())
        first = self.svc.run_job("acme_catalog", enforce=True)
        self.llm = FakeLLM()  # a model call from here on would fail the test
        later = self.svc.run_job("acme_catalog", enforce=True, files={"catalog": "catalog-2026-12-02.csv"})
        self.assertEqual((first["status"], later["status"]), ("locked_new", "reused"))  # the same mapping: the feed name is the job's, the file name is not
        self.assertEqual(later["model_calls"], 0)
        self.assertEqual({i["feed"]: i["file"] for i in later["inputs"]}, {"catalog": "catalog-2026-12-02.csv", "stock": "stock.csv"})  # the other feed keeps the file the job names
        self.assertEqual(json.loads(self.job_file.read_text()), before)  # nothing was written into the job

    def test_what_a_run_may_be_told_is_checked_before_anything_runs(self):
        self.use_plans(min_minutes_between_runs=None, storage=["upload"])
        self.upload_feeds()
        for files, error in (({"nope": "catalog.csv"}, ValueError), ({"catalog": "missing.csv"}, FileNotFoundError), ({"catalog": "../x.csv"}, Exception),
                             ({"catalog": "catalog.csv", "stock": "catalog.csv"}, ValueError), ({}, ValueError), ("catalog.csv", ValueError)):
            with self.subTest(files=files), self.assertRaises(error):
                self.svc.run_job("acme_catalog", enforce=True, files=files)
        self.assertEqual(self.svc.usage.runs_since("acme", datetime(2000, 1, 1, tzinfo=timezone.utc)), 0)  # a refused run is not a run
        self.svc.create_customer("beta")
        self.svc.save_upload("beta", "theirs.csv", io.BytesIO(b"a,b\n1,2\n"), 8)
        with self.assertRaises(FileNotFoundError):
            self.svc.run_job("acme_catalog", enforce=True, files={"catalog": "theirs.csv"})  # an upload of another customer is not there for this one

    def test_the_identical_input_cache_follows_the_file_that_is_read_not_the_job(self):
        self.use_plans(min_minutes_between_runs=None, cache_identical_runs=True, storage=["upload"])
        self.upload_feeds()
        self.send("other.csv", "catalog.csv")
        a = self.svc.run_job("acme_catalog", enforce=True)
        same = self.svc.run_job("acme_catalog", enforce=True, files={"catalog": "catalog.csv"})
        self.assertEqual(same["status"], "cached")  # the job's own file, named explicitly: the same input
        time.sleep(1.1)
        self.send("other.csv", "catalog.csv")  # same bytes, newer upload
        elsewhere = self.svc.run_job("acme_catalog", enforce=True, files={"catalog": "other.csv"})
        self.assertNotEqual(elsewhere["status"], "cached")
        self.assertEqual(elsewhere["inputs"][0]["file"], "other.csv")
        self.assertEqual((a["download"], elsewhere["download"]), ("catalog.jsonl", "other.jsonl"))  # a result is named after the file the run read, not the job's usual one

    def test_going_back_to_an_earlier_file_does_not_hand_back_the_result_of_the_file_read_in_between(self):
        """Two inputs with one stem (`catalog.csv` and `catalog.csv.gz`) give one result name, so a run on file B overwrites the output of file A. Running A again must not be answered with
        'cached, your result is ...' while that result holds B's rows."""
        from tests.fixtures import make_retail
        self.use_plans(min_minutes_between_runs=None, cache_identical_runs=True, storage=["upload"])
        self.upload_feeds()
        other, _ = make_retail(self.t / "other", seed=2)  # the same columns, other rows
        data = other.read_bytes()
        packed = gzip.compress(data)
        self.svc.save_upload("acme", "catalog.csv.gz", io.BytesIO(packed), len(packed))
        a = self.svc.run_job("acme_catalog", enforce=True)
        out = self.svc.output_file("acme", a["download"])
        rows_of_a = out.read_text()
        self.llm = FakeLLM()
        b = self.svc.run_job("acme_catalog", enforce=True, files={"catalog": "catalog.csv.gz"})
        self.assertNotEqual(out.read_text(), rows_of_a)  # B's run wrote its rows over A's output
        again = self.svc.run_job("acme_catalog", enforce=True)  # A again: the file is the same as in the first run ...
        self.assertNotEqual(again["status"], "cached")  # ... but its result is not what the output holds now
        self.assertEqual(out.read_text(), rows_of_a)  # so it ran again, with the locked mapping, and the output is A's
        self.assertEqual((b["status"], again["model_calls"]), ("reused", 0))
        once_more = self.svc.run_job("acme_catalog", enforce=True)
        self.assertEqual(once_more["status"], "cached")  # and now the output is A's, so a repeat is a real hit

    def test_a_result_is_not_handed_back_after_the_job_got_another_mapping(self):
        from transformer.service import Service
        self.use_plans(min_minutes_between_runs=None, cache_identical_runs=True, storage=["upload"])
        self.upload_feeds()
        self.svc.run_job("acme_catalog", enforce=True)
        self.llm = FakeLLM()
        self.assertEqual(self.svc.run_job("acme_catalog", enforce=True)["status"], "cached")
        scope = Service._scope(self.svc.job("acme_catalog"))
        fp, version = self.svc.store.latest_locked(scope)
        mapping, meta = self.svc.store.load(scope, fp, version)
        self.svc.store.lock(scope, fp, self.svc.store.save(scope, fp, mapping, meta))  # another version of this job's mapping is now the one in use
        self.assertNotEqual(self.svc.run_job("acme_catalog", enforce=True)["status"], "cached")  # so the old result may not stand in for it

    def test_a_result_that_nobody_overwrote_is_still_handed_back(self):
        self.use_plans(min_minutes_between_runs=None, cache_identical_runs=True, storage=["upload"])
        self.upload_feeds()
        self.svc.run_job("acme_catalog", enforce=True)
        self.llm = FakeLLM()
        cached = self.svc.run_job("acme_catalog", enforce=True)
        self.assertEqual(cached["status"], "cached")
        self.assertNotIn("_output_signature", cached)  # bookkeeping of the cache, not part of the answer


class TestTheReport(UploadBase):
    def setUp(self):
        super().setUp()
        self.use_plans(min_minutes_between_runs=None, cache_identical_runs=False, storage=["upload"])
        self.upload_feeds()
        self.llm = FakeLLM(propose_mapping=queue(RETAIL_GOOD), review_fields=rule_review, propose_enrichment=queue(ENRICH), review_extractions=ALL_RIGHT)
        self.svc.cfg = __import__("dataclasses").replace(self.svc.cfg, enrich_enabled=True, enrich_review_cases=100)
        self.record = self.svc.run_job("acme_catalog", enforce=True)
        self.report = json.loads(self.svc.output_file("acme", self.record["report"]).read_text())

    def test_it_says_what_was_read_where_it_came_from_and_what_it_cost(self):
        r = self.report
        self.assertEqual((r["job"], r["customer"], r["schema"], r["status"], r["mapping_version"]), ("acme_catalog", "acme", "test_retail", "locked_new", 1))
        files = {i["feed"]: i for i in r["inputs"]}
        self.assertEqual(files["catalog"]["file"], "catalog.csv")
        self.assertEqual(files["catalog"]["bytes"], (self.feeds / "catalog.csv").stat().st_size)
        self.assertTrue(datetime.fromisoformat(files["catalog"]["uploaded_at"]) <= datetime.now(timezone.utc))
        self.assertEqual(r["inputs"], self.record["inputs"])
        self.assertEqual((r["model_calls"], r["cost_usd"]), (self.record["model_calls"], self.record["cost_usd"]))
        self.assertEqual(r["rows"]["out"], 600)
        self.assertEqual(r["rows"]["in"], 600)

    def test_every_field_of_the_result_has_its_fill_in_plain_words_and_the_text_finds_are_counted(self):
        by = {f["field"]: f for f in self.report["fields"]}
        self.assertEqual(by["id"]["filled"] + by["id"]["empty"], 600)
        self.assertIn('from the column "sku" of catalog', by["id"]["how"])
        self.assertEqual(by["price"]["empty"], 0)
        stock = by["stock_quantity"]  # the stock file lacks some products: those rows have no quantity
        self.assertGreater(stock["empty"], 0)
        self.assertEqual(stock["filled"] + stock["empty"], 600)
        self.assertGreater(by["color"]["empty"] + by["color"]["filled"], 0)
        self.assertGreater(by["color"]["found_in_text"].get("filled", 0), 0)  # the colour the text had and the column lacked
        self.assertIn("found in the text", by["material"]["how"])
        self.assertGreater(by["material"]["found_in_text"].get("filled", 0), 0)

    def test_it_says_which_fields_the_text_search_was_used_for_and_why_not_for_the_others(self):
        used = {e["field"]: e for e in self.report["enrichment"]}
        self.assertTrue(used["color"]["used"] and used["material"]["used"])
        self.assertEqual(used["color"]["precision"], 1.0)

    def test_it_holds_names_and_counts_but_no_values_from_the_rows(self):
        text = json.dumps(self.report)
        first = (self.feeds / "catalog.csv").read_text().splitlines()[1].split(";")
        for value in (first[0], first[1].strip(), first[6]):  # an id, a name, a link of the first row
            self.assertNotIn(value, text)

    def test_it_is_listed_and_fetched_like_the_output_and_gone_with_it(self):
        names = [o["name"] for o in self.svc.list_outputs("acme")]
        self.assertEqual(names, ["catalog.jsonl", "catalog.report.json"])
        self.assertTrue(self.svc.output_file("acme", "catalog.report.json").is_file())

    def test_a_run_without_an_output_has_no_report(self):
        self.llm = FakeLLM()
        (self.feeds / "catalog.csv").write_text((self.feeds / "catalog.csv").read_text().replace("price_eur", "price", 1))
        self.upload_feeds()
        record = self.svc.run_job("acme_catalog", enforce=True)
        self.assertEqual(record["status"], "needs_match")
        self.assertNotIn("report", record)  # nothing was produced, so nothing is reported


class TestAReportThroughTheApi(ApiBase):
    def test_the_run_call_takes_files_and_refuses_what_is_not_a_choice(self):
        data = (self.t / "feeds" / "catalog.csv").read_bytes()
        import urllib.request
        for name in ("c.csv", "s.csv"):
            req = urllib.request.Request(f"{self.base}/uploads/{name}", method="PUT", data=data, headers={"Authorization": f"Bearer {self.ACME}", "Content-Length": str(len(data))})
            urllib.request.urlopen(req).close()
        self.assertEqual(self.call("POST", "/jobs/acme_catalog/run", {"files": {"nope": "c.csv"}}, token=self.ACME)[0], 400)
        self.assertEqual(self.call("POST", "/jobs/acme_catalog/run", {"files": "c.csv"}, token=self.ACME)[0], 400)
        self.assertEqual(self.call("POST", "/jobs/acme_catalog/run", {"files": {"catalog": "missing.csv"}}, token=self.ACME)[0], 404)


class TestTheReportBuilder(unittest.TestCase):
    def test_what_is_not_filled_is_counted_from_the_output_columns_whether_or_not_the_mapping_was_just_made(self):
        from transformer.engine import Result
        field = lambda required: type("F", (), {"required": required, "mapped": False})()
        checked = type("R", (), {"fields": {"a": field(True), "b": field(False), "c": field(True), "d": field(False)}, "problems": []})()
        result = Result("reused", "s", rows_out=5, field_stats={"a": 5, "b": 0}, report=checked)  # the validation report says nothing is mapped: it is not the source
        data = report.build(job="j", customer="c", schema="s", result=result, inputs=[], seconds=0, model_seconds=0, at="x")
        self.assertEqual(data["not_mapped"], {"count": 2, "required": ["c"]})  # c and d are not in the output; only c is required

    def test_a_merge_adds_the_rows_without_a_partner(self):
        from transformer.engine import Result
        result = Result("reused", "s", version=2, rows_out=90, merge={"rows": 100, "unmatched": 10, "duplicate_keys": 1}, field_stats={"a": 90},
                        mapping_lines={"a": "from x"}, extension_counts={"a:rejected": 3, "a:filled": 5, "a:dropped_formula": 1})
        data = report.build(job="j", customer="c", schema="s", result=result, inputs=[], seconds=1.23, model_seconds=0.5, at="2026-01-01T00:00:00+00:00")
        self.assertEqual(data["rows"], {"in": 100, "out": 90, "without_partner": 10, "duplicate_keys": 1})
        (field,) = data["fields"]
        self.assertEqual((field["filled"], field["empty"], field["rejected"], field["found_in_text"]), (90, 0, 3, {"filled": 5}))


if __name__ == "__main__":
    unittest.main()
