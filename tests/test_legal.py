import dataclasses
import os
import re
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from tests.test_service import ApiBase
from transformer import legal
from transformer.api import PAGE_HEADERS
from transformer.config import Config

WEB = Path(__file__).resolve().parent.parent / "transformer" / "web"
ENV = {"TRANSFORMER_LEGAL_NAME": "Ada Example", "TRANSFORMER_LEGAL_ADDRESS": "1 Example Street\\n12345 Example City\\nCountry",
       "TRANSFORMER_CONTACT_EMAIL": "ada@example.com", "TRANSFORMER_HOSTING_LABEL": "Example Hosting, Example City"}


def fill(name, env=None, **cfg):
    return legal.fill((WEB / name).read_text(), Config(**cfg), ENV if env is None else env)


class TestFill(unittest.TestCase):
    def test_every_placeholder_in_both_pages_has_a_value(self):
        for name in legal.LEGAL_PAGES:
            for env in (ENV, {}):
                for form in (True, False):
                    self.assertNotIn("{{", fill(name, env, invitation_requests=form), (name, bool(env), form))

    def test_what_the_operator_sets_is_shown_and_escaped(self):
        env = dict(ENV, TRANSFORMER_LEGAL_NAME='<script>alert(1)</script> & "Co"', TRANSFORMER_CONTACT_EMAIL='a"b@example.com',
                   TRANSFORMER_LEGAL_EXTRA="VAT id XX123")
        page = fill("imprint.html", env)
        self.assertNotIn("<script>", page)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt; &amp; &quot;Co&quot;", page)
        self.assertIn('href="mailto:a&quot;b@example.com"', page)  # nothing can break out of the attribute
        self.assertIn("1 Example Street<br>12345 Example City<br>Country", fill("imprint.html"))  # \n in the setting becomes a line break
        self.assertIn("VAT id XX123", page)
        self.assertNotIn("VAT id", fill("imprint.html"))

    def test_a_missing_detail_is_shown_as_missing_and_the_page_is_a_draft_until_it_is_marked_reviewed(self):
        self.assertEqual(fill("imprint.html", {}).count("(not set)"), 3)  # name, address, email
        self.assertIn("(not set)", fill("privacy.html", {}))
        for value in ("", "0", "yes", "true"):
            self.assertIn('class="draft"', fill("privacy.html", dict(ENV, TRANSFORMER_LEGAL_REVIEWED=value)), value)
        self.assertNotIn('class="draft"', fill("privacy.html", dict(ENV, TRANSFORMER_LEGAL_REVIEWED="1")))
        self.assertNotIn('class="draft"', fill("imprint.html", dict(ENV, TRANSFORMER_LEGAL_REVIEWED="1")))

    def test_the_numbers_in_the_text_come_from_the_configuration(self):
        page = fill("privacy.html", retention_days=3)
        self.assertIn("deleted after 3 day(s)", page)
        self.assertNotIn("if you ask for an invitation", fill("privacy.html", invitation_requests=False).lower())
        asked = fill("privacy.html", invitation_requests=True, invitation_request_days=14)
        self.assertIn("for at most 14 days", asked)
        self.assertIn("If you ask for an invitation", asked)

    def test_the_backup_is_named_only_when_there_is_one_and_the_days_match_the_script(self):
        none = fill("privacy.html")
        self.assertNotIn("nightly backup of the service", none)
        named = fill("privacy.html", dict(ENV, TRANSFORMER_BACKUP_LABEL="Example <Storage>, Example City"))
        self.assertIn("kept at Example &lt;Storage&gt;, Example City.", named)
        self.assertIn(f"{legal.BACKUP_DAYS} days for the operator's own nightly backup", none)  # the sentence on deleted data is there either way
        script = (WEB.parent.parent / "deploy" / "backup.sh").read_text()
        self.assertIn(f"--keep-daily {legal.BACKUP_DAYS} ", script)  # what the privacy text promises is what the script does

    def test_the_start_page_offers_a_mail_link_when_the_form_is_off_and_a_contact_address_is_set(self):
        self.assertEqual(legal.mailto_hint({}), "")
        hint = legal.mailto_hint({"TRANSFORMER_CONTACT_EMAIL": 'a"b@example.com'})
        self.assertEqual(hint, ' Or write to <a href="mailto:a&quot;b@example.com">a&quot;b@example.com</a>.')  # escaped: nothing breaks out of the attribute

    def test_the_model_route_follows_the_provider(self):
        self.assertIn("OpenRouter", fill("privacy.html", provider="openrouter"))
        self.assertIn("Anthropic, through the operator's own account", fill("privacy.html", provider="claude-cli", model="haiku"))

    def test_the_form_needs_all_four_details(self):
        self.assertTrue(legal.complete(ENV))
        for key in legal.REQUIRED:
            self.assertFalse(legal.complete({k: v for k, v in ENV.items() if k != key}), key)
            self.assertFalse(legal.complete(dict(ENV, **{key: "  "})), key)

    def test_the_browser_storage_the_text_admits_to_is_what_the_scripts_use(self):
        uses = {p.name for p in WEB.glob("*.js") if re.search(r"sessionStorage|localStorage", p.read_text())}
        self.assertEqual(uses, {"app.js", "claim.js"})  # the privacy text says the upload and invitation pages store a token and nothing else does
        text = (WEB / "privacy.html").read_text()
        self.assertIn("session storage", text)
        self.assertIn("local storage", text)
        for name in ("index.html", "claim.html", "request.html", "imprint.html", "privacy.html"):
            page = (WEB / name).read_text()
            self.assertIn('<a href="/imprint">Imprint</a>', page, name)
            self.assertIn('<a href="/privacy">Privacy</a>', page, name)


class TestPages(ApiBase):
    def get(self, path):
        try:
            with urllib.request.urlopen(self.base + path) as r:
                return r.status, r.read().decode(), r.headers
        except urllib.error.HTTPError as e:
            with e:
                return e.code, "", e.headers

    def ask(self, email):
        req = urllib.request.Request(self.base + "/invitation-requests", method="POST", data=('{"email": "%s"}' % email).encode())
        try:
            with urllib.request.urlopen(req) as r:
                return r.status
        except urllib.error.HTTPError as e:
            e.close()
            return e.code

    def test_the_imprint_and_the_privacy_page_need_no_token_and_carry_the_strict_headers(self):
        with mock.patch.dict(os.environ, ENV):
            for path in ("/imprint", "/privacy"):
                status, body, headers = self.get(path)
                self.assertEqual(status, 200, path)
                self.assertIn("Ada Example", body)
                self.assertEqual(headers["Content-Security-Policy"], PAGE_HEADERS["Content-Security-Policy"])
                self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(self.get("/imprint")[0], 200)  # also with nothing set: the page says what is missing
        self.assertIn("(not set)", self.get("/imprint")[1])

    def test_the_start_page_says_how_to_ask_for_an_invitation_by_mail_while_the_form_is_off(self):
        with mock.patch.dict(os.environ, {**ENV, "TRANSFORMER_CONTACT_EMAIL": "hello@example.com"}):
            page = self.get("/")[1]
            self.assertIn('href="mailto:hello@example.com"', page)
            self.assertNotIn('href="/request"', page)
            self.svc.cfg = dataclasses.replace(self.svc.cfg, invitation_requests=True)
            page = self.get("/")[1]
            self.assertIn('href="/request"', page)  # the form replaces the mail link when it is on
            self.assertNotIn("mailto:", page)
        with mock.patch.dict(os.environ, {"TRANSFORMER_CONTACT_EMAIL": ""}):
            self.assertNotIn("mailto:", self.get("/")[1])

    def test_the_request_form_stays_closed_until_the_imprint_details_are_set(self):
        self.svc.cfg = dataclasses.replace(self.svc.cfg, invitation_requests=True)
        with mock.patch.dict(os.environ, {k: "" for k in legal.REQUIRED}):
            self.assertEqual(self.ask("a@example.com"), 404)
            self.assertNotEqual(self.get("/request")[0], 200)
            self.assertNotIn("/request", self.get("/")[1])
        with mock.patch.dict(os.environ, ENV):
            self.assertEqual(self.get("/request")[0], 200)
            self.assertEqual(self.ask("a@example.com"), 202)
            self.assertIn('<a href="/request">', self.get("/")[1])


class TestProviderOnAServer(unittest.TestCase):
    def test_the_provider_that_runs_on_the_operators_own_plan_is_refused_where_others_can_reach_the_service(self):
        from transformer.api import check_provider_for_host, serve
        for host in ("0.0.0.0", "10.1.2.3", "::", "app.example.com"):
            with self.assertRaises(SystemExit, msg=host):
                check_provider_for_host("claude-cli", host)
        for host in ("127.0.0.1", "localhost", "::1"):
            check_provider_for_host("claude-cli", host)  # your own computer: fine
        for host in ("0.0.0.0", "127.0.0.1"):
            check_provider_for_host("openrouter", host)
        service = mock.Mock()
        service.cfg = Config(provider="claude-cli", model="haiku")
        with self.assertRaises(SystemExit) as caught:
            serve(service, "0.0.0.0", 0)  # the real entry point checks before it opens a port
        self.assertIn("openrouter", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
