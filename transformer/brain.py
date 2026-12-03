"""The four things the model is asked: propose a mapping, repair it, review values, break a key tie."""
import json
from typing import Callable

from .keys import KeyCandidate
from .llm import LLM
from .transform import MappingError

RETRIES = 2  # extra tries when the model returns something that is not a valid mapping


class LLMOutputError(ValueError):
    pass


def parse_json(text: str) -> dict:
    if not isinstance(text, str):
        raise LLMOutputError(f"the model returned no text ({text!r})")
    start = text.find("{")
    if start < 0 or text.rfind("}") < start:
        raise LLMOutputError(f"no JSON object in model reply: {text[:200]!r}")
    try:
        return json.JSONDecoder().raw_decode(text[start:])[0]  # the first object: a model may add a second one or a remark with braces after it
    except json.JSONDecodeError as e:
        raise LLMOutputError(f"model reply is not valid JSON: {e}") from e


class Brain:
    def __init__(self, llm: LLM):
        self.llm = llm
        self.consumer_flags: list[dict] = []  # set by the engine while open flags exist

    def _mapping(self, task: str, payload: dict, build: Callable[[dict], dict]) -> dict:
        error = None
        for _ in range(RETRIES + 1):
            body = dict(payload, previous_error=error) if error else payload
            try:
                data = parse_json(self.llm.complete(task, body))
                return build(data.get("fields", data))
            except (LLMOutputError, MappingError) as e:
                error = str(e)
        raise MappingError(f"model gave no valid mapping after {RETRIES + 1} tries: {error}")

    def propose_mapping(self, spec: dict, profiles: list[dict], build) -> dict:
        return self._mapping("propose_mapping", {"target_spec": spec.for_prompt(), "customer_rules": spec.rules.for_prompt(), "sources": profiles}, build)

    def repair_mapping(self, spec: dict, mapping: dict, report: dict, profiles: list[dict], build) -> dict:
        payload = {"target_spec": spec.for_prompt(), "customer_rules": spec.rules.for_prompt(), "sources": profiles, "current_mapping": mapping["fields"], "validation": report}
        if self.consumer_flags:
            payload["consumer_flags"] = self.consumer_flags
        return self._mapping("repair_mapping", payload, build)

    def review_fields(self, spec: dict, values: dict[str, list]) -> dict[str, tuple[float, str]]:
        if not values:
            return {}
        payload = {"fields": {n: {"description": spec.fields[n].get("description", ""), "values": v}
                              for n, v in values.items()}}
        if self.consumer_flags:
            payload["consumer_flags"] = self.consumer_flags
        data = parse_json(self.llm.complete("review_fields", payload))
        missing = set(values) - set(data)
        if missing:
            raise LLMOutputError(f"review is missing fields {sorted(missing)}")
        return {n: (float(data[n]["score"]), str(data[n].get("reason", ""))) for n in values}

    def choose_merge_key(self, cands: list[KeyCandidate]) -> KeyCandidate:
        payload = {"candidates": [{"index": i, "primary_column": c.primary_col, "secondary_column": c.secondary_col,
                                   "overlap": round(c.overlap, 3), "uniqueness": round(c.uniqueness, 3)}
                                  for i, c in enumerate(cands)]}
        choice = parse_json(self.llm.complete("choose_merge_key", payload))["choice"]
        if not isinstance(choice, int) or not 0 <= choice < len(cands):
            raise LLMOutputError(f"merge key choice {choice!r} is not one of the candidates")
        return cands[choice]

    def propose_enrichment(self, spec, fields: list[str], profiles: list[dict], sample_rows: list[dict], build) -> dict:
        brief = {f: {k: (v[:100] if k == "description" else v) for k, v in spec.fields[f].items()
                     if k in ("type", "vocabulary", "lookup", "description", "values")} for f in fields}  # big schemas: keep the prompt small
        payload = {"target_fields": brief, "vocabularies": spec.for_prompt()["vocabularies"],
                   "customer_rules": spec.rules.for_prompt(), "sources": profiles, "sample_rows": sample_rows}
        return self._mapping("propose_enrichment", payload, build)

    def review_extractions(self, cases: list[dict]) -> dict[int, bool]:
        data = parse_json(self.llm.complete("review_extractions", {"cases": cases}))["results"]
        return {c["id"]: bool(data[str(c["id"])]) for c in cases if str(c["id"]) in data}  # a case the model skipped has no verdict

    def reconcile_conflicts(self, cases: list[dict]) -> dict[int, str]:
        data = parse_json(self.llm.complete("reconcile_conflicts", {"cases": cases}))["results"]
        return {c["id"]: data[str(c["id"])] for c in cases}

    def classify_terms(self, labels: list[str], vocabulary: str, examples: dict | None = None) -> dict[str, list[str]]:
        payload = {"vocabulary": vocabulary, "labels": labels, **({"examples": examples} if examples else {})}
        data = parse_json(self.llm.complete("classify_terms", payload))
        return {label: [str(t) for t in data.get(label, [])] for label in labels}

    def classify_review(self, items: list[dict], vocabulary: str) -> dict[str, bool]:
        """Is each chosen category right for the products of its label? A label the model does not answer for counts as right: only a clear no removes a choice."""
        data = parse_json(self.llm.complete("classify_review", {"vocabulary": vocabulary, "items": items}))
        return {it["label"]: data.get(it["label"]) is not False for it in items}

    def classify_choose(self, items: list[dict], vocabulary: str) -> dict[str, int | None]:
        data = parse_json(self.llm.complete("classify_choose", {"vocabulary": vocabulary, "items": items}))
        out = {}
        for item in items:
            choice = data.get(item["label"])
            if choice is not None and not (isinstance(choice, int) and 0 <= choice < len(item["candidates"])):
                raise LLMOutputError(f"choice {choice!r} for {item['label']!r} is not one of its candidates")
            out[item["label"]] = choice
        return out
