import gzip
import hashlib
import json
import unittest
import uuid
from pathlib import Path

import fsspec

from tests.fakes import FakeLLM, col, queue, rule_review
from tests.fixtures import make_two_feeds
from tests.test_engine import CFG, Base, spec
from transformer.sources import Source
from transformer.transform import MappingError, OPS, validate_mapping

TWO = {
    "id": [col("shop", "product_id"), {"op": "strip"}],
    "title": [col("shop", "name")],
    "price": [col("shop", "price"), {"op": "number"}],
    "currency": [{"op": "const", "value": "EUR"}],
    "link": [col("shop", "url")],
    "availability": [col("inventory", "in_stock"), {"op": "vocab", "name": "test_availability"}],
    "stock_quantity": [col("inventory", "stock.qty"), {"op": "number"}],
}


def sources(base: Path, remote: bool, **kw):
    shop, inventory = make_two_feeds(base, **kw)
    if remote:  # the second feed lives somewhere else, in another format and compressed
        uri = f"memory://{uuid.uuid4().hex}/inventory.jsonl.gz"
        with fsspec.open(uri, "wb") as f:
            f.write(inventory.read_bytes())
        inventory = uri
    return {"shop": Source("shop", shop), "inventory": Source("inventory", inventory)}


class TestTwoFeeds(Base):
    def test_two_feeds_in_different_formats_and_places_become_one_output_with_the_merge_reported(self):
        llm = FakeLLM(propose_mapping=queue(TWO), review_fields=rule_review)  # a merge-key question to the model would fail the test
        result = self.engine(llm).process(spec("retail"), sources(self.tmp / "feeds", remote=True, overlap=0.99))
        self.assertEqual(result.status, "locked_new")
        # 400 products, the stock feed covers 396 of them and lists 3 articles twice
        self.assertEqual(result.merge, {"rows": 400, "unmatched": 4, "duplicate_keys": 3})
        rows = [json.loads(line) for line in Path(result.output_path).read_text().splitlines()]
        self.assertEqual(len(rows), 400)
        self.assertNotIn(999, [r.get("stock_quantity") for r in rows])  # the first line for a duplicated key is used, the second is not
        self.assertEqual(rows[0]["id"], "A-1000")  # " A-1000 " in one feed, "a-1000" in the other: the same product
        self.assertIsNotNone(rows[0]["stock_quantity"])
        self.assertIsNone(rows[399]["stock_quantity"])  # a product the stock feed does not know stays, with empty stock

    def test_a_merge_key_that_barely_matches_is_flagged_instead_of_signed_off(self):
        llm = FakeLLM(propose_mapping=queue(TWO), repair_mapping=queue(TWO), review_fields=rule_review)
        result = self.engine(llm).process(spec("retail"), sources(self.tmp / "feeds", remote=False, overlap=0.4))
        self.assertEqual(result.status, "needs_review")
        self.assertTrue(any("found a partner row" in p for p in result.report.problems))
        self.assertEqual(result.report.merge["unmatched"], 240)
        self.assertIn("found a partner row", Path(result.review_path).read_text())

    def test_a_later_feed_that_stops_matching_is_not_silently_reused(self):
        self.engine(FakeLLM(propose_mapping=queue(TWO), review_fields=rule_review)).process(spec("retail"), sources(self.tmp / "a", remote=False, overlap=0.99))
        later = FakeLLM(review_fields=rule_review, repair_mapping=queue(TWO))
        result = self.engine(later).process(spec("retail"), sources(self.tmp / "b", remote=False, overlap=0.3, seed=2))
        self.assertEqual(result.status, "kept_current")  # the old version stays; a person is told
        self.assertTrue(any("found a partner row" in p for p in result.report.problems))


class TestHash(unittest.TestCase):
    h = staticmethod(lambda v, **op: OPS["hash"](v, op))
    sha = staticmethod(lambda s: hashlib.sha256(s.encode()).hexdigest())

    def test_each_value_is_normalised_as_the_target_describes_before_hashing(self):
        self.assertEqual(self.h("  Max.Mustermann@Example.COM ", normalize="email"), self.sha("max.mustermann@example.com"))
        self.assertEqual(self.h("+1 (650) 555-1212", normalize="phone"), self.sha("16505551212"))
        self.assertEqual(self.h("0049 171 1234567", normalize="phone"), self.sha("491711234567"))
        self.assertEqual(self.h("0171 1234567", normalize="phone", country_code="49"), self.sha("491711234567"))
        self.assertEqual(self.h("0171 1234567", normalize="phone"), self.sha("1711234567"))  # no country code known: leading zeros dropped
        self.assertEqual(self.h("Anne-Marie", normalize="name"), self.sha("annemarie"))
        self.assertEqual(self.h("New York", normalize="city"), self.sha("newyork"))
        self.assertEqual(self.h("12345-6789", normalize="zip", us=True), self.sha("12345"))
        self.assertEqual(self.h("SW1A 1AA", normalize="zip"), self.sha("sw1a1aa"))
        self.assertEqual(self.h("DE", normalize="country"), self.sha("de"))
        self.assertEqual(self.h("Weiblich", normalize="gender"), self.sha("f"))
        self.assertEqual(self.h("31.12.1985", normalize="date"), self.sha("19851231"))
        self.assertEqual(self.h("03/04/1985", normalize="date", dayfirst=True), self.sha("19850403"))
        self.assertEqual(self.h("03/04/1985", normalize="date"), self.sha("19850304"))

    def test_nothing_unhashed_ever_comes_out_and_hashing_twice_changes_nothing(self):
        for raw, kind in [("not an email", "email"), ("abc", "phone"), ("x", "gender"), ("sometime", "date"), ("Germany", "country"), ("   ", "name"), (None, "email")]:
            with self.subTest(raw=raw):
                self.assertIsNone(self.h(raw, normalize=kind))  # an unusable value is dropped, not passed on in clear
        digest = self.sha("a@b.de")
        self.assertEqual(self.h(digest, normalize="email"), digest)
        self.assertEqual(self.h(digest.upper(), normalize="email"), digest)
        self.assertNotIn("@", str(self.h("max@example.com", normalize="email")))

    def test_a_mapping_with_an_unknown_normalisation_is_refused(self):
        bad = {"vertical": "v", "sources": ["a"], "fields": {"x": [{"op": "col", "name": "c"}, {"op": "hash", "normalize": "soundex"}]}}
        with self.assertRaisesRegex(MappingError, "normalize must be one of"):
            validate_mapping(bad)

    def test_meta_hashed_fields_only_accept_a_digest(self):
        from tests.test_engine import ROOT
        from transformer.schemas import build_spec
        from transformer.validate import is_valid
        field = build_spec(ROOT / "config", "meta_event").fields["user_data.em"]
        self.assertTrue(is_valid(field, hashlib.sha256(b"a@b.de").hexdigest()))
        self.assertFalse(is_valid(field, "max@example.com"))  # clear text is rejected, so it can never reach the output


if __name__ == "__main__":
    unittest.main()
