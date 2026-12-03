import dataclasses
import json
import unittest
from datetime import datetime, timedelta, timezone

from tests.test_service import Base
from transformer.jobs import load_job
from transformer.plans import PlanLimit
from transformer.schedule import is_due, latest_slot, parse_schedule
from transformer.schemas import ConfigError

UTC = timezone.utc


def at(y, mo, d, h=0, mi=0):
    return datetime(y, mo, d, h, mi, tzinfo=UTC)


class TestScheduleRules(unittest.TestCase):
    def test_the_forms_are_read_and_anything_else_is_refused(self):
        for text in ("hourly", "daily 03:00", "daily 3:00 Europe/Rome", "weekly mon 03:00", "weekly SUN 23:59 America/New_York", "every 6h", "every 30m"):
            with self.subTest(text=text):
                parse_schedule(text)
        for bad in ("", "sometimes", "daily 25:00", "daily 03:00 Mars/Base", "every 2m", "weekly funday 03:00", "every day"):
            with self.subTest(bad=bad):
                with self.assertRaises(ConfigError):
                    parse_schedule(bad)

    def test_a_daily_job_is_due_once_per_day_after_its_time(self):
        s = parse_schedule("daily 03:00")
        self.assertEqual(latest_slot(s, at(2026, 12, 1, 10)), at(2026, 12, 1, 3))
        self.assertEqual(latest_slot(s, at(2026, 12, 1, 2, 59)), at(2026, 11, 30, 3))
        self.assertTrue(is_due(s, None, at(2026, 12, 1, 1)))  # never ran: due at once
        self.assertTrue(is_due(s, at(2026, 11, 30, 3, 5), at(2026, 12, 1, 3, 0)))
        self.assertFalse(is_due(s, at(2026, 12, 1, 3, 5), at(2026, 12, 1, 23)))  # ran after today's slot
        self.assertFalse(is_due(s, at(2026, 11, 30, 3, 5), at(2026, 12, 1, 2, 59)))  # today's slot has not come yet

    def test_time_zones_move_the_slot(self):
        s = parse_schedule("daily 03:00 Europe/Rome")  # UTC+1 in December
        self.assertEqual(latest_slot(s, at(2026, 12, 1, 2, 30)).astimezone(UTC), at(2026, 12, 1, 2, 0))
        self.assertTrue(is_due(s, at(2026, 11, 30, 23), at(2026, 12, 1, 2, 30)))
        self.assertFalse(is_due(s, at(2026, 11, 30, 23), at(2026, 12, 1, 1, 30)))

    def test_weekly_hourly_and_interval(self):
        w = parse_schedule("weekly mon 03:00")  # 2026-11-30 is a Monday
        self.assertEqual(latest_slot(w, at(2026, 12, 2, 12)), at(2026, 11, 30, 3))
        self.assertFalse(is_due(w, at(2026, 11, 30, 4), at(2026, 12, 2, 12)))
        self.assertTrue(is_due(w, at(2026, 11, 30, 4), at(2026, 12, 7, 3, 1)))
        h = parse_schedule("hourly")
        self.assertTrue(is_due(h, at(2026, 12, 1, 9, 59), at(2026, 12, 1, 10, 0)))
        self.assertFalse(is_due(h, at(2026, 12, 1, 10, 1), at(2026, 12, 1, 10, 59)))
        e = parse_schedule("every 6h")
        self.assertFalse(is_due(e, at(2026, 12, 1, 4), at(2026, 12, 1, 9, 59)))
        self.assertTrue(is_due(e, at(2026, 12, 1, 4), at(2026, 12, 1, 10, 0)))


class TestScheduledJobs(Base):
    def schedule(self, text):
        self.svc.set_schedule("acme_catalog", text)

    def test_a_job_without_a_schedule_is_warned_about_everywhere_and_never_run_by_the_scheduler(self):
        self.assertTrue(load_job(self.cfg_dir, "acme_catalog").warnings())
        self.assertIn("no schedule", self.svc.status("acme_catalog")["warnings"][0])
        self.assertIn("no schedule", self.svc.jobs()[0]["warnings"][0])
        res = self.svc.run_due()
        self.assertEqual((res["ran"], res["no_schedule"]), ([], ["acme_catalog"]))
        self.assertIn("no schedule", res["warnings"][0])
        self.assertIsNone(self.svc.last_run(self.svc.job("acme_catalog")))  # nothing ran

    def test_a_scheduled_job_runs_when_due_and_not_again_until_its_next_slot(self):
        self.schedule("every 6h")
        now = datetime.now(UTC)
        first = self.svc.run_due(now)
        self.assertEqual([r["status"] for r in first["ran"]], ["locked_new"])
        self.assertEqual(self.svc.run_due(now + timedelta(hours=1))["not_due"], ["acme_catalog"])
        later = self.svc.run_due(now + timedelta(hours=7))
        self.assertEqual([(r["status"], r["model_calls"]) for r in later["ran"]], [("reused", 0)])  # due again; the locked mapping makes it free
        self.assertEqual(self.svc.status("acme_catalog")["warnings"], [])

    def test_setting_and_removing_a_schedule_rewrites_the_job_file_and_validates_it(self):
        path = self.cfg_dir / "jobs" / "acme_catalog.json"
        self.assertEqual(self.svc.set_schedule("acme_catalog", "daily 03:00 Europe/Rome")["warnings"], [])
        self.assertEqual(json.loads(path.read_text())["schedule"], "daily 03:00 Europe/Rome")
        before = path.read_text()
        with self.assertRaises(ConfigError):
            self.svc.set_schedule("acme_catalog", "whenever")
        self.assertEqual(path.read_text(), before)  # a bad schedule changes nothing
        removed = self.svc.set_schedule("acme_catalog", None)
        self.assertNotIn("schedule", json.loads(path.read_text()))
        self.assertTrue(removed["warnings"])

    def test_a_customer_can_schedule_once_a_day_or_less_but_an_administrator_can_go_further(self):
        path = self.cfg_dir / "jobs" / "acme_catalog.json"
        for text in ("daily 03:00", "weekly mon 03:00", "every 24h", "daily 03:00 Europe/Rome"):
            self.assertEqual(self.svc.set_schedule("acme_catalog", text, as_customer=True)["schedule"], text)
        self.svc.set_schedule("acme_catalog", "daily 05:00")
        before = path.read_text()
        for text in ("hourly", "every 6h", "every 23h", "every 30m"):
            with self.assertRaises(PlanLimit, msg=text) as cm:
                self.svc.set_schedule("acme_catalog", text, as_customer=True)
            self.assertEqual((cm.exception.code, cm.exception.limit), ("not_in_plan", "schedule"))
        self.assertEqual(path.read_text(), before)  # a refused schedule changes nothing
        for text in ("hourly", "every 30m"):
            self.assertEqual(self.svc.set_schedule("acme_catalog", text)["schedule"], text)  # administrator: no limit
        self.svc.cfg = dataclasses.replace(self.svc.cfg, customer_min_schedule_hours=0)  # the limit can be lifted in config.toml
        self.assertEqual(self.svc.set_schedule("acme_catalog", "hourly", as_customer=True)["schedule"], "hourly")
        self.svc.set_schedule("acme_catalog", None, as_customer=True)  # removing is always allowed

    def test_a_job_file_with_an_unreadable_schedule_is_a_config_error(self):
        data = json.loads((self.cfg_dir / "jobs" / "acme_catalog.json").read_text())
        data["schedule"] = "sometimes"
        (self.cfg_dir / "jobs" / "acme_catalog.json").write_text(json.dumps(data))
        from transformer.schemas import check_config
        self.assertTrue(any("cannot read schedule" in e for e in check_config(self.cfg_dir)))

    def test_mcp_offers_set_schedule_only_to_administrators_and_customer_scoped_servers(self):
        import asyncio
        try:
            from transformer.mcp_server import build_server
        except ImportError:
            self.skipTest("mcp is not installed")
        names = lambda server: {t.name for t in asyncio.run(server.list_tools())}
        self.assertNotIn("set_schedule", names(build_server(self.svc)))
        self.assertIn("set_schedule", names(build_server(self.svc, admin=True)))
        self.assertIn("set_schedule", names(build_server(self.svc, customer="acme")))


if __name__ == "__main__":
    unittest.main()
