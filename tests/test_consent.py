import json
import re
import unittest
from pathlib import Path

from tests.test_service import ApiBase, Base
from tests.test_web import fetch
from transformer import legal
from transformer.tokens import TokenStore

ROOT = Path(__file__).resolve().parent.parent


class TestStore(unittest.TestCase):
    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = TokenStore(f"{self._tmp.name}/t.db")

    def test_the_confirmed_version_and_time_are_kept_with_the_invitation(self):
        made = self.store.invite("acme")
        self.assertIsNone(self.store.invitations("acme")[0]["accepted_version"])
        self.store.claim(made["code"], 3)
        row = self.store.invitations("acme")[0]
        self.assertEqual((row["status"], row["accepted_version"]), ("claimed", 3))
        self.assertRegex(row["accepted_at"], r"^20\d\d-\d\d-\d\dT")

    def test_a_database_made_before_the_notice_existed_gets_the_new_columns(self):
        import sqlite3
        path = f"{self._tmp.name}/old.db"
        with sqlite3.connect(path) as db:
            db.execute("""CREATE TABLE invitations (id INTEGER PRIMARY KEY AUTOINCREMENT, hash TEXT NOT NULL UNIQUE, customer TEXT NOT NULL, scope TEXT NOT NULL,
                label TEXT NOT NULL, created_at TEXT NOT NULL, expires_at TEXT NOT NULL, claimed_at TEXT, token_id INTEGER, revoked_at TEXT)""")
        db.close()
        store = TokenStore(path)
        made = store.invite("acme")
        store.claim(made["code"], 1)
        self.assertEqual(store.invitations("acme")[0]["accepted_version"], 1)


class TestClaim(ApiBase):
    def claim(self, code, body):
        return fetch(f"{self.base}/invite/{code}/claim", "POST", json.dumps(body).encode() if body is not None else b"")

    def test_without_the_confirmation_nothing_is_claimed_and_the_invitation_stays_usable(self):
        made = self.svc.create_invitation("acme")
        for body in (None, {}, {"accept": 0}, {"accept": legal.NOTICE_VERSION + 1}, {"accept": "1"}, {"accept": True}, {"accept": None}):
            status, _, raw = self.claim(made["code"], body)
            self.assertEqual(status, 400, body)
            self.assertEqual(json.loads(raw)["code"], "consent_needed")
        self.assertEqual([i["status"] for i in self.svc.tokens.invitations("acme")], ["pending"])
        self.assertEqual(self.svc.tokens.list("acme"), [])
        self.assertEqual(self.claim(made["code"], {"accept": legal.NOTICE_VERSION})[0], 201)

    def test_a_missing_confirmation_is_not_a_wrong_guess_and_a_wrong_code_is_still_counted(self):
        from transformer.ratelimit import FailureLimiter
        self.api.limiter = FailureLimiter(max_failures=2, window=60)
        for _ in range(10):
            self.assertEqual(self.claim("inv_wrong", {})[0], 400)  # nothing was looked up, nothing counted
        self.assertEqual(self.claim("inv_wrong", {"accept": legal.NOTICE_VERSION})[0], 404)
        self.assertEqual(self.claim("inv_wrong", {"accept": legal.NOTICE_VERSION})[0], 404)
        self.assertEqual(self.claim("inv_wrong", {"accept": legal.NOTICE_VERSION})[0], 429)

    def test_the_confirmation_is_recorded_and_the_operator_can_see_it(self):
        made = self.svc.create_invitation("acme")
        self.claim(made["code"], {"accept": legal.NOTICE_VERSION})
        shown = self.call("GET", "/invitations", token=self.ADMIN)[1]["invitations"][0]
        self.assertEqual(shown["accepted_version"], legal.NOTICE_VERSION)
        self.assertTrue(shown["accepted_at"])

    def test_the_invitation_page_says_what_is_sent_and_carries_the_version_it_asks_the_server_to_accept(self):
        made = self.svc.create_invitation("acme")
        status, _, raw = fetch(self.base + made["path"])
        page = raw.decode()
        self.assertEqual(status, 200)
        self.assertNotIn("{{", page)
        self.assertIn(f'data-notice="{legal.NOTICE_VERSION}"', page)
        self.assertIn("up to 8 example values for each column", page)  # what is sent, as the code sends it (profile_source: 8 per column)
        self.assertIn("up to 15 values of each field of the result", page)
        self.assertIn("OpenRouter", page)  # the route the model is reached through, from the configuration
        self.assertIn("no separate agreement with them", page)
        self.assertIn('href="/privacy"', page)
        self.assertIn("I have read this and I agree to this processing.", page)


class TestWhatTheTextsSay(unittest.TestCase):
    def test_the_numbers_in_the_notice_and_the_privacy_text_are_the_ones_the_code_uses(self):
        import inspect
        from transformer.sources import profile_source
        from transformer.validate import distinct_values
        per_column = inspect.signature(profile_source).parameters["samples_per_column"].default
        per_field = inspect.signature(distinct_values).parameters["limit"].default
        for name in ("claim.html", "privacy.html"):
            text = (ROOT / "transformer" / "web" / name).read_text()
            self.assertIn(f"up to {per_column} example values for each column", text, name)
            self.assertIn(f"up to {per_field} values of each field of the result", text, name)


class TestNoticeAndPrivacyPage(unittest.TestCase):
    def test_the_privacy_page_says_the_confirmation_is_kept(self):
        text = (ROOT / "transformer" / "web" / "privacy.html").read_text()
        self.assertRegex(text, r"confirm.{0,80}notice about the language model.{0,120}version")


if __name__ == "__main__":
    unittest.main()
