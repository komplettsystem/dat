import json
import unittest
from pathlib import Path

from tests.fakes import FakeLLM, col, queue
from tests.fixtures import make_leads
from tests.test_engine import Base as EngineBase
from tests.test_engine import spec
from transformer.config import Config
from transformer.masking import PEOPLE_FEED, mask_text, masker, personal_key, shape

LEADS = {
    "lead_id": [col("leads", "ref")],
    "email": [col("leads", "mail"), {"op": "strip"}, {"op": "lower"}],
    "product_type": [col("leads", "product"), {"op": "lower"}, {"op": "map", "values": {"auto": "car", "gesundheit": "health", "leben": "life", "haus": "home"}}],
    "requested_at": [col("leads", "created")],
    "country": [col("leads", "cc"), {"op": "upper"}],
    "consent": [col("leads", "gdpr_ok"), {"op": "bool"}],
}


class TestShapes(unittest.TestCase):
    def test_a_value_keeps_its_shape_and_loses_its_content(self):
        self.assertEqual(shape("Jane.Doe@acme.com"), "Xxxx.Xxx@xxxx.xxx")
        self.assertEqual(shape("+49 170 1234567"), "+99 999 9999999")
        self.assertEqual(shape("Ärger"), "Xxxxx")

    def test_column_names_say_what_is_personal(self):
        for k in ("email", "customer_email", "E-Mail", "mail", "emailAddress", "phone", "mobile_number", "first_name", "FirstName", "last_name", "street",
                  "ip_address", "iban", "date_of_birth", "postal_code", "Vorname", "tel"):
            self.assertTrue(personal_key(k), k)
        for k in ("product", "title", "price", "name", "mailing_list", "category", "gtin", "link", "id", "stock_quantity", "telephony_plan"):
            self.assertFalse(personal_key(k), k)
        self.assertTrue(personal_key("name", {"name"}))  # a customer can add columns; a bare `name` is ambiguous (a product has one too)

    def test_values_are_found_in_free_text_under_any_column_name(self):
        self.assertEqual(mask_text("write to jane@acme.com or call +49 170 1234567 today"), "write to xxxx@xxxx.xxx or call +99 999 9999999 today")
        self.assertEqual(mask_text("pay to DE89 3704 0044 0532 0130 00 please"), "pay to XX99 9999 9999 9999 9999 99 please")
        for innocent in ("DE89 3704 0044 0532 0130 01", "4006381333931", "1.299,00", "model 2026-11-30", "SKU AB12 CD34", "call 030 1234567", "0049 170 1234567"):
            self.assertEqual(mask_text(innocent), innocent, innocent)  # a wrong IBAN checksum, a GTIN, prices, dates, a national number

    def test_a_column_called_description_or_score_is_data_like_any_other(self):
        row = {"description": "call jane@x.com or +49 170 1234567", "score": "a@b.co", "index": "iban DE89 3704 0044 0532 0130 00"}
        out = masker()({"sample_rows": [{"raw": row, "provided": {"description": "mail me: a@b.co"}}]})
        blob = json.dumps(out)
        for secret in ("jane", "1234567", "a@b.co", "DE89 3704"):
            self.assertNotIn(secret, blob)

    def test_only_the_rows_are_masked_not_the_schema_the_rules_the_mapping_or_the_statistics(self):
        payload = {"target_spec": {"fields": {"email": {"description": "e.g. a@b.co"}}}, "customer_rules": {"notes": "mail Jane at a@b.co"},
                   "sources": [{"columns": {"mail": {"samples": ["a@b.co"], "fill_rate": 0.97, "unique_ratio": 1.0}, "product": {"samples": ["Shoe"]}}}],
                   "current_mapping": {"email": [{"op": "const", "value": "x@y.zz"}]},
                   "fields": {"email": {"description": "Contact email address (a@b.co)", "values": ["a@b.co", 5551234]}}}
        out = masker()(payload)
        self.assertEqual((out["target_spec"], out["customer_rules"], out["current_mapping"]), (payload["target_spec"], payload["customer_rules"], payload["current_mapping"]))
        self.assertEqual(out["sources"][0]["columns"]["mail"], {"samples": ["x@x.xx"], "fill_rate": 0.97, "unique_ratio": 1.0})
        self.assertEqual(out["sources"][0]["columns"]["product"], {"samples": ["Shoe"]})
        self.assertEqual(out["fields"]["email"], {"description": "Contact email address (a@b.co)", "values": ["x@x.xx", "9999999"]})
        self.assertEqual(payload["sources"][0]["columns"]["mail"]["samples"], ["a@b.co"])  # the original is untouched


class TestWiring(unittest.TestCase):
    def test_statistics_of_a_personal_column_stay_readable(self):
        out = masker()({"sources": [{"rows_profiled": 5000, "columns": {"email": {"samples": ["a@b.co"], "fill_rate": 1, "unique_ratio": 1}}}]})
        self.assertEqual(out["sources"][0]["columns"]["email"], {"samples": ["x@x.xx"], "fill_rate": 1, "unique_ratio": 1})
        self.assertEqual(out["sources"][0]["rows_profiled"], 5000)


class TestWhatTheModelReceives(EngineBase):
    def run_leads(self, cfg=None, bad=0.0):
        src = make_leads(self.tmp / "leads", bad_email_share=bad)
        from transformer.sources import Source
        llm = FakeLLM(propose_mapping=queue(LEADS), repair_mapping=queue(LEADS), review_fields=lambda p: {n: {"score": 1.0, "reason": f"ok {v[:1]}"} for n, v in ((n, f["values"]) for n, f in p["fields"].items())})
        result = self.engine(llm, cfg or Config(sample_size=100, enrich_enabled=False, output_format="jsonl")).process(spec("leads"), {"leads": Source("leads", src)})
        return result, llm

    def test_no_email_reaches_the_model_in_any_call_but_the_run_still_works(self):
        result, llm = self.run_leads()
        self.assertEqual(result.status, "locked_new", result.report.problems if result.report else result.error)
        self.assertGreaterEqual(len(llm.payloads), 2)  # a proposal and a review at least
        blob = json.dumps(llm.payloads)
        self.assertNotIn("Person", blob)  # the local part of every sample address
        self.assertNotIn("Example.com", blob)
        self.assertIn("Xxxxxx0@Xxxxxxx.xxx".replace("0", "9"), blob)  # the shape is what the model sees
        out = Path(result.output_path).read_text().splitlines()
        self.assertIn("person0@example.com", out[0])  # the transformed output has the real value, lower-cased by the mapping

    def payloads(self, spec_, name, mask=True):
        """Everything the model is sent while onboarding the lead feed under this spec, with a store of its own so nothing is reused."""
        from transformer.engine import Engine
        from transformer.sources import Source
        from transformer.store import Store
        src = make_leads(self.tmp / name)
        llm = FakeLLM(propose_mapping=queue(LEADS), review_fields=lambda p: {n: {"score": 1.0, "reason": "ok"} for n in p["fields"]})
        cfg = Config(sample_size=100, enrich_enabled=False, output_format="jsonl", mask_samples=mask)
        Engine(llm, cfg, Store(self.tmp / f"store_{name}"), self.tmp / f"out_{name}").process(spec_, {"leads": Source("leads", src)})
        return llm.payloads

    def test_identifiers_and_postal_codes_are_personal_but_plain_ids_and_names_are_not(self):
        for k in ("user_id", "userId", "client_id", "customer_id", "device_id", "visitor_id", "external_id", "session_id", "member_id", "app_instance_id",
                  "anon_id", "lead_id", "account_id", "plz", "PLZ", "page_scoped_user_id"):
            self.assertTrue(personal_key(k), k)
        for k in ("id", "order_id", "product_id", "sku", "item_id", "name", "user_agent_family", "idle", "valid", "transaction_id"):
            self.assertFalse(personal_key(k), k)

    def test_a_column_called_plainly_name_is_a_person_in_a_lead_feed_and_a_product_elsewhere(self):
        import csv
        import dataclasses
        self.assertFalse(personal_key("name"))
        self.assertTrue(personal_key("name", {PEOPLE_FEED}))
        self.assertTrue(personal_key("Name", {PEOPLE_FEED}))
        self.assertFalse(personal_key("product_name", {PEOPLE_FEED}))  # only the bare word; a longer name says what it is about
        self.assertFalse(personal_key("title", {PEOPLE_FEED}))
        src = make_leads(self.tmp / "named")
        with open(src, newline="") as f:
            rows = list(csv.reader(f))
        with open(src, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(rows[0] + ["name"])
            w.writerows(r + ["Zacharias Quimby"] for r in rows[1:])
        from transformer.engine import Engine
        from transformer.sources import Source
        from transformer.store import Store

        def seen(spec_, tag):
            llm = FakeLLM(propose_mapping=queue(LEADS), review_fields=lambda p: {n: {"score": 1.0, "reason": "ok"} for n in p["fields"]})
            cfg = Config(sample_size=100, enrich_enabled=False, output_format="jsonl")
            Engine(llm, cfg, Store(self.tmp / f"store_{tag}"), self.tmp / f"out_{tag}").process(spec_, {"leads": Source("leads", src)})
            return json.dumps(llm.payloads)
        leads = spec("leads")
        self.assertEqual(leads.kind, "leads")
        self.assertNotIn("Zacharias", seen(leads, "leads"))
        self.assertIn("Xxxxxxxxx Xxxxxx", seen(leads, "leads2"))  # the model still sees the shape of the column
        as_catalog = dataclasses.replace(leads, kind="catalog")
        self.assertIn("Zacharias Quimby", seen(as_catalog, "catalog"))  # the same column in a product layout is not hidden

    def test_the_cases_of_a_personal_field_in_the_enrichment_steps_are_masked_by_the_field_they_belong_to(self):
        mask = masker({"first_name"})
        case = {"id": 3, "field": "first_name", "text": "Order by Jane Doe", "provided": "Jane", "suggested": "Jane", "action": "kept_provided"}
        out = mask({"cases": [case, dict(case, id=4, field="color", provided="red", suggested="red", text="a red coat")]})["cases"]
        self.assertEqual((out[0]["provided"], out[0]["suggested"], out[0]["text"]), ("Xxxx", "Xxxx", "Xxxxx xx Xxxx Xxx"))
        self.assertEqual((out[0]["id"], out[0]["field"], out[0]["action"]), (3, "first_name", "kept_provided"))  # the bookkeeping keys stay readable
        self.assertEqual((out[1]["provided"], out[1]["text"]), ("red", "a red coat"))  # a field that is not personal is left as it is
        self.assertEqual(masker()({"cases": [case]})["cases"][0]["provided"], "Xxxx")  # a field whose name says personal needs no listing: first_name is built in

    def test_the_identifier_fields_of_the_event_layouts_are_marked_personal(self):
        root = Path(__file__).resolve().parent.parent / "config" / "schemas"
        ga4 = json.loads((root / "ga4_event.json").read_text())["fields"]
        meta = json.loads((root / "meta_event.json").read_text())["fields"]
        for f in ("client_id", "user_id", "app_instance_id", "session_id", "ip_override", "user_properties"):
            self.assertTrue(ga4[f].get("personal"), f)
        for f in ("em", "ph", "fn", "ln", "db", "ge", "ct", "st", "zp", "external_id", "client_ip_address", "fbp", "madid"):
            self.assertTrue(meta["user_data." + f].get("personal"), f)
        self.assertFalse(ga4["currency"].get("personal"))  # the rest of an event is not

    def test_a_customer_lists_columns_the_built_in_words_do_not_know_and_a_schema_marks_fields(self):
        import dataclasses
        base = spec("leads")
        everything = lambda payloads: json.dumps(payloads)
        reviews = lambda payloads: json.dumps([p for task, p in payloads if task == "review_fields"])
        plain = self.payloads(base, "plain")
        self.assertIn("Gesundheit", everything(plain))  # a product value: nothing hides it by default, a product is not personal
        self.assertIn('"health"', reviews(plain))  # and its mapped value reaches the review
        by_customer = dataclasses.replace(base, rules=dataclasses.replace(base.rules, mask_columns=["product"]))
        self.assertNotIn("Gesundheit", everything(self.payloads(by_customer, "customer")))
        by_schema = dataclasses.replace(base, fields={n: dict(f, personal=True) if n == "product_type" else f for n, f in base.fields.items()})
        self.assertNotIn('"health"', reviews(self.payloads(by_schema, "schema")))  # a field the schema marks personal: its values in the review are shapes

    def test_masking_can_be_switched_off(self):
        _, llm = self.run_leads(Config(sample_size=100, enrich_enabled=False, output_format="jsonl", mask_samples=False))
        self.assertIn("Person", json.dumps(llm.payloads))

    def test_a_repair_call_carries_the_validation_report_and_it_is_masked_too(self):
        _, llm = self.run_leads(bad=0.3)
        self.assertIn("repair_mapping", [task for task, _ in llm.payloads])  # failing values travel in the validation report of a repair call
        self.assertNotIn("Person", json.dumps(llm.payloads))


if __name__ == "__main__":
    unittest.main()
