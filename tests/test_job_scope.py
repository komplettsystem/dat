"""Mappings are kept per job (customer/job/schema), not per customer and schema: two jobs never share one, a job made again under the same name for another
schema does not find the old one, and what was kept the old way is copied for each job once and still found, with no model call."""
import json
import unittest
from pathlib import Path

from tests.fakes import RETAIL_GOOD, FakeLLM, queue, rule_review
from tests.test_engine import spec
from tests.test_service import ApiBase, Base
from transformer.config import Config
from transformer.engine import Engine
from transformer.service import Service
from transformer.sources import Source, profile_source
from transformer.store import Store, fingerprint


class TestWhereMappingsAreKept(Base):
    def lock_the_old_way(self):
        """What a version before this one did: the engine without a scope keeps the mapping under customer/schema."""
        files = {n: Source(n, p) for n, p in self.job["sources"].items()}
        engine = Engine(FakeLLM(propose_mapping=queue(RETAIL_GOOD), review_fields=rule_review), Config(sample_size=100, enrich_enabled=False, output_format="jsonl"),
                        Store(self.settings.store_dir), self.t / "out_old")
        result = engine.process(spec("retail", customer="acme"), files)
        assert result.status == "locked_new", result.error
        return fingerprint("acme/test_retail", [profile_source(s) for s in files.values()])

    def test_the_scope_names_the_customer_the_job_and_the_schema(self):
        job = self.svc.job("acme_catalog")
        self.assertEqual(Service._scope(job), "acme/acme_catalog/test_retail")
        self.assertNotEqual(Service._scope(job), Service._scope(type(job)(**{**job.__dict__, "schema": "test_events"})))  # same name, other schema: other folder
        self.assertNotEqual(Service._scope(job), Service._scope(type(job)(**{**job.__dict__, "job": "acme_other"})))

    def test_what_was_kept_the_old_way_is_found_by_the_job_with_no_model_call_under_the_same_fingerprint(self):
        fp = self.lock_the_old_way()
        old = Path(self.settings.store_dir) / "acme" / "test_retail"
        self.assertTrue((old / fp / "locked").exists())
        fresh = Service(self.settings, lambda cfg: FakeLLM())  # a start of the service: the migration runs, and a model call would fail the test
        new = Path(self.settings.store_dir) / "acme" / "acme_catalog" / "test_retail"
        self.assertTrue((new / fp / "locked").exists(), "the copy keeps the fingerprint: it is the same folder name")
        self.assertTrue((old / fp / "locked").exists(), "the old folder stays as a backup")
        record = fresh.run_job("acme_catalog")
        self.assertEqual((record["status"], record["model_calls"], record["version"]), ("reused", 0, 1))
        self.assertEqual(fresh.status("acme_catalog")["locked"], {"fingerprint": fp, "version": 1})

    def test_the_copy_is_made_once_and_never_overwrites_what_the_job_has_since(self):
        fp = self.lock_the_old_way()
        Service(self.settings, lambda cfg: FakeLLM())
        mark = Path(self.settings.store_dir) / "acme" / "acme_catalog" / "test_retail" / fp / "mark.txt"
        mark.write_text("the job's own")
        Service(self.settings, lambda cfg: FakeLLM())  # started again
        self.assertEqual(mark.read_text(), "the job's own")

    def test_two_jobs_of_one_customer_and_schema_do_not_share_a_mapping(self):
        (self.cfg_dir / "jobs" / "acme_second.json").write_text(json.dumps(dict(self.job, job="acme_second")))
        self.svc.run_job("acme_catalog")
        self.llm = FakeLLM(propose_mapping=queue(RETAIL_GOOD), review_fields=rule_review)
        second = self.svc.run_job("acme_second")
        self.assertEqual(second["status"], "locked_new")  # it made its own: the first job's mapping was not taken
        self.assertGreater(second["model_calls"], 0)
        a, b = (self.svc.store.latest_locked(Service._scope(self.svc.job(n))) for n in ("acme_catalog", "acme_second"))
        self.assertEqual(a[0], b[0])  # the same structure, the same fingerprint ...
        base = Path(self.settings.store_dir) / "acme"
        self.assertTrue((base / "acme_catalog" / "test_retail" / a[0] / "locked").exists() and (base / "acme_second" / "test_retail" / b[0] / "locked").exists())  # ... in two folders


class TestRunLogsPerJob(Base):
    def setUp(self):
        super().setUp()
        (self.cfg_dir / "jobs" / "acme_second.json").write_text(json.dumps(dict(self.job, job="acme_second")))

    def test_each_job_has_its_own_log_and_its_own_last_run(self):
        self.svc.run_job("acme_catalog")
        self.assertEqual(self.svc.last_run(self.svc.job("acme_catalog"))["job"], "acme_catalog")
        self.assertIsNone(self.svc.last_run(self.svc.job("acme_second")))  # the other job of the same customer and schema has not run
        self.assertEqual(sorted(p.name for p in (self.t / "state" / "runs").glob("*.jsonl")), ["acme__acme_catalog.jsonl"])
        self.assertIsNone(self.svc.status("acme_second")["last_run"])

    def test_a_log_kept_the_old_way_is_shared_out_to_the_jobs_it_belongs_to_once(self):
        runs = self.t / "state" / "runs"
        runs.mkdir(parents=True, exist_ok=True)
        lines = [json.dumps({"job": "acme_catalog", "at": "2026-01-01T00:00:00+00:00"}), json.dumps({"job": "acme_second", "at": "2026-01-02T00:00:00+00:00"}),
                 "{not json", json.dumps({"job": "acme_catalog", "at": "2026-01-03T00:00:00+00:00"}), "[1, 2]"]
        (runs / "acme__test_retail.jsonl").write_text("\n".join(lines) + "\n")
        self.svc._migrate_store()
        a, b = (self.svc.last_run(self.svc.job(n)) for n in ("acme_catalog", "acme_second"))
        self.assertEqual((a["at"], b["at"]), ("2026-01-03T00:00:00+00:00", "2026-01-02T00:00:00+00:00"))
        self.assertEqual(len((runs / "acme__acme_catalog.jsonl").read_text().splitlines()), 2)
        with open(runs / "acme__acme_catalog.jsonl", "a") as f:
            f.write(json.dumps({"job": "acme_catalog", "at": "2026-02-01T00:00:00+00:00"}) + "\n")  # the job ran since
        self.svc._migrate_store()  # started again
        self.assertEqual(len((runs / "acme__acme_catalog.jsonl").read_text().splitlines()), 3)  # nothing it logged since is overwritten by the old copy
        self.assertTrue((runs / "acme__test_retail.jsonl").exists())  # the old log stays


class TestTheMappingViewAfterTheMove(ApiBase):
    def test_how_is_my_file_mapped_shows_the_version_of_a_mapping_kept_the_old_way(self):
        TestWhereMappingsAreKept.lock_the_old_way(self)
        self.svc._migrate_store()
        status, view = self.call("GET", "/jobs/acme_catalog/mapping", token=self.ACME)
        self.assertEqual(status, 200)
        self.assertEqual((view["version"], view["locked_version"]), (1, 1))
        self.assertIn("price", view["text"])
        status, st = self.call("GET", "/jobs/acme_catalog/status", token=self.ACME)
        self.assertEqual(st["locked"]["version"], 1)


if __name__ == "__main__":
    unittest.main()
