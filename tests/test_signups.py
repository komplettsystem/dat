import dataclasses
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from tests.test_legal import ENV as LEGAL_ENV
from tests.test_service import ApiBase, Base
from transformer import signups
from transformer.api import MAX_REQUEST_BODY, PAGE_HEADERS, REQUEST_ANSWER
from transformer.signups import InvitationRequests, clean_email

ROOT = Path(__file__).resolve().parent.parent


class TestStore(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = InvitationRequests(f"{self._tmp.name}/r.db")

    def test_an_address_is_stored_once_whatever_its_case(self):
        self.assertEqual(self.store.add("Ada@Example.com "), "stored")
        self.assertEqual(self.store.add("ada@example.com"), "known")
        self.assertEqual([r["email"] for r in self.store.list()], ["ada@example.com"])

    def test_only_plain_addresses_get_in_and_nothing_with_control_characters(self):
        for bad in ("", "no-at-sign", "a@b", "a b@example.com", "a@example..com", "a@@example.com", "x\x1b[31m@example.com", "a@example.com\nbcc: x@y.com",
                    "ä@example.com", "a@exämple.com", "a" * 65 + "@example.com", "a@" + ".".join(["b" * 60] * 5), "a..b@example.com", "@example.com", "a@.com", None):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                clean_email(bad)
        self.assertEqual(clean_email("first.last+tag@sub.example.co.uk"), "first.last+tag@sub.example.co.uk")

    def test_the_list_cannot_grow_past_its_two_caps(self):
        t = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
        signups.MAX_PER_DAY, signups.MAX_PENDING = 2, 3
        self.addCleanup(lambda: (setattr(signups, "MAX_PER_DAY", 50), setattr(signups, "MAX_PENDING", 200)))
        self.assertEqual([self.store.add(f"a{i}@example.com", t) for i in range(3)], ["stored", "stored", "full"])  # two a day
        self.assertEqual(self.store.add("a0@example.com", t), "known")  # a known address still gets its normal answer when the list is full
        self.assertEqual(self.store.add("a2@example.com", t + timedelta(hours=25)), "stored")  # the next day there is room again
        self.assertEqual(self.store.add("a3@example.com", t + timedelta(hours=26)), "full")  # three are waiting: the second cap

    def test_a_handled_request_is_deleted_and_an_unknown_id_is_not_found(self):
        self.store.add("a@example.com")
        self.store.add("b@example.com")
        self.assertEqual(self.store.done(1), {"removed": 1})
        self.assertEqual([r["email"] for r in self.store.list()], ["b@example.com"])
        with self.assertRaises(KeyError):
            self.store.done(1)

    def test_expiry_deletes_the_old_requests_and_keeps_the_new_ones(self):
        t = datetime(2026, 12, 1, tzinfo=timezone.utc)
        self.store.add("old@example.com", t - timedelta(days=31))
        self.store.add("new@example.com", t - timedelta(days=29))
        self.assertEqual(self.store.expire(t - timedelta(days=30)), 1)
        self.assertEqual([r["email"] for r in self.store.list()], ["new@example.com"])


class TestConfig(unittest.TestCase):
    def test_the_form_is_off_by_default_and_a_request_lives_more_than_zero_days(self):
        from transformer.config import Config
        self.assertFalse(Config().invitation_requests)
        with self.assertRaises(ValueError):
            Config(invitation_request_days=0)


class FormBase(ApiBase):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.dict(os.environ, LEGAL_ENV)  # the form is served only when the imprint details are set
        patcher.start()
        self.addCleanup(patcher.stop)
        self.svc.cfg = dataclasses.replace(self.svc.cfg, invitation_requests=True)

    def ask(self, body, headers=None):
        req = urllib.request.Request(self.base + "/invitation-requests", method="POST", data=json.dumps(body).encode(), headers=headers or {})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.load(r), r.headers
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.load(e), e.headers

    def page(self, path):
        try:
            with urllib.request.urlopen(self.base + path) as r:
                return r.status, r.read().decode(), r.headers
        except urllib.error.HTTPError as e:
            with e:
                return e.code, "", e.headers


class TestForm(FormBase):
    def test_it_is_off_until_the_operator_switches_it_on(self):
        self.svc.cfg = dataclasses.replace(self.svc.cfg, invitation_requests=False)
        self.assertEqual(self.ask({"email": "a@example.com"})[0], 404)
        self.assertNotEqual(self.page("/request")[0], 200)
        self.assertNotEqual(self.page("/request.js")[0], 200)
        self.assertEqual(self.svc.invitation_requests(), [])
        self.assertNotIn("/request", self.page("/")[1])  # no link to a page that is not there

    def test_a_new_and_a_known_address_get_the_same_answer_and_only_the_operator_reads_the_list(self):
        first, second = self.ask({"email": "Ada@example.com"}), self.ask({"email": "ada@example.com"})
        self.assertEqual((first[0], first[1]), (202, {"ok": True, "message": REQUEST_ANSWER}))
        self.assertEqual((second[0], second[1]), (first[0], first[1]))
        code, listed = self.call("GET", "/invitation-requests", token=self.ADMIN)
        self.assertEqual((code, [r["email"] for r in listed["requests"]]), (200, ["ada@example.com"]))
        self.assertEqual(self.call("GET", "/invitation-requests", token=self.ACME)[0], 403)  # a customer cannot read who asked
        self.assertEqual(self.call("GET", "/invitation-requests")[0], 401)
        self.assertEqual(self.call("DELETE", "/invitation-requests/1", token=self.ACME)[0], 403)
        self.assertEqual(self.call("DELETE", "/invitation-requests/1", token=self.ADMIN), (200, {"removed": 1}))
        self.assertEqual(self.call("DELETE", "/invitation-requests/1", token=self.ADMIN)[0], 404)
        self.assertEqual(self.call("GET", "/invitation-requests", token=self.ADMIN)[1]["requests"], [])

    def test_a_bad_address_is_refused_and_a_program_that_fills_the_hidden_field_stores_nothing(self):
        for body in ({"email": "nonsense"}, {}, {"email": ["a@example.com"]}, {"email": 5}):
            self.assertEqual(self.ask(body)[0], 400, body)
        trapped = self.ask({"email": "bot@example.com", "website": "http://spam.example"})
        self.assertEqual((trapped[0], trapped[1]["message"]), (202, REQUEST_ANSWER))  # it learns nothing from the answer
        self.assertEqual(self.svc.invitation_requests(), [])

    def test_a_network_address_that_keeps_asking_waits_whatever_user_agent_it_claims(self):
        for i in range(5):
            self.assertEqual(self.ask({"email": f"a{i}@example.com"}, {"User-Agent": f"agent-{i}"})[0], 202)
        code, body, headers = self.ask({"email": "a9@example.com"}, {"User-Agent": "a-brand-new-agent"})
        self.assertEqual((code, body["code"]), (429, "too_many_requests"))
        self.assertTrue(int(headers["Retry-After"]) > 0)
        self.assertEqual(len(self.svc.invitation_requests()), 5)
        self.assertEqual(self.call("GET", "/usage", token=self.ACME)[0], 200)  # customers with a token are not affected

    def test_every_try_counts_even_a_bad_one(self):
        for _ in range(5):
            self.assertEqual(self.ask({"email": "nonsense"})[0], 400)
        self.assertEqual(self.ask({"email": "a@example.com"})[0], 429)

    def test_a_full_list_says_so_but_still_answers_a_known_address_as_usual(self):
        signups.MAX_PENDING = 2
        self.addCleanup(lambda: setattr(signups, "MAX_PENDING", 200))
        self.api.request_limiter.max_failures = 100
        self.assertEqual([self.ask({"email": f"a{i}@example.com"})[0] for i in range(3)], [202, 202, 503])
        self.assertEqual(self.ask({"email": "a0@example.com"})[0], 202)

    def test_the_body_may_not_be_large(self):
        req = urllib.request.Request(self.base + "/invitation-requests", method="POST", data=b'{"email": "' + b"a" * (MAX_REQUEST_BODY + 10) + b'"}')
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(req)
        self.assertEqual(caught.exception.code, 413)
        caught.exception.close()

    def test_the_page_tells_what_is_kept_for_how_long_and_carries_the_strict_headers(self):
        self.svc.cfg = dataclasses.replace(self.svc.cfg, invitation_request_days=14)
        status, html, headers = self.page("/request")
        self.assertEqual(status, 200)
        self.assertIn("for at most 14 days", html)
        self.assertNotIn("{{", html)
        self.assertEqual(headers["Content-Security-Policy"], PAGE_HEADERS["Content-Security-Policy"])
        self.assertEqual(self.page("/request.js")[0], 200)
        status, index, _ = self.page("/")
        self.assertIn('<a href="/request">', index)
        self.assertNotIn("<!--request-link-->", index)

    def test_the_page_script_posts_to_a_route_that_exists_and_the_html_holds_no_inline_script(self):
        js = (ROOT / "transformer" / "web" / "request.js").read_text()
        self.assertIn('fetch("/invitation-requests"', js)
        html = (ROOT / "transformer" / "web" / "request.html").read_text()
        self.assertEqual(re.findall(r"<script(?![^>]*\bsrc=)[^>]*>", html), [])
        self.assertNotRegex(html, r"\son[a-z]+\s*=|javascript:")
        self.assertIn('id="website"', html)  # the hidden field the server looks at

    def test_old_requests_are_purged_with_the_rest(self):
        self.svc.signups.add("old@example.com", datetime.now(timezone.utc) - timedelta(days=31))
        self.svc.signups.add("new@example.com")
        self.assertEqual(self.svc.purge()["invitation_requests_expired"], 1)
        self.assertEqual([r["email"] for r in self.svc.invitation_requests()], ["new@example.com"])


class TestCommandLine(Base):
    def run_cli(self, *args):
        s = self.settings
        out = subprocess.run([sys.executable, "-I", "-m", "transformer", *args, "--config", s.config_path, "--config-dir", s.config_dir, "--store", s.store_dir,
                              "--state", s.state_dir, "--out", s.out_dir], cwd=ROOT, capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        return out.stdout

    def test_the_operator_reads_the_requests_and_deletes_one_when_handled(self):
        self.assertIn("no requests waiting", self.run_cli("invite", "requests"))
        self.svc.request_invitation("ada@example.com")
        listed = self.run_cli("invite", "requests")
        self.assertRegex(listed, r"1  ada@example\.com  asked 20\d\d-")
        self.assertIn("removed", self.run_cli("invite", "done", "1"))
        self.assertIn("no requests waiting", self.run_cli("invite", "requests"))


if __name__ == "__main__":
    unittest.main()
