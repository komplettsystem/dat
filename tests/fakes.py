import json

from transformer.llm import LLM


def col(source, name):
    return {"op": "col", "source": source, "name": name}


RETAIL_GOOD = {
    "id": [col("catalog", "sku"), {"op": "strip"}],
    "title": [col("catalog", "product_name"), {"op": "strip"}],
    "price": [col("catalog", "price_eur"), {"op": "number", "decimal": ","}],
    "currency": [{"op": "const", "value": "EUR"}],
    "availability": [col("catalog", "in_stock"), {"op": "vocab", "name": "test_availability"}],
    "link": [col("catalog", "link")],
    "color": [col("catalog", "colour"), {"op": "lower"}],
    "stock_quantity": [col("stock", "qty"), {"op": "number"}],
}
# Labels swapped: the price column feeds colour and the colour column feeds price.
RETAIL_SWAPPED = dict(RETAIL_GOOD, price=[col("catalog", "colour")], color=[col("catalog", "price_eur")])


def queue(*items):
    items = list(items)

    def pop(payload):
        if not items:
            raise AssertionError("model called more often than the test expected")
        return items.pop(0)
    return pop


def rule_review(payload):
    """Stands in for the model's judgment: a colour field must not hold digits."""
    out = {}
    for name, f in payload["fields"].items():
        bad = "Colour" in f["description"] and any(any(ch.isdigit() for ch in str(v)) for v in f["values"])
        out[name] = {"score": 0.1 if bad else 1.0, "reason": "values look like prices, not colours" if bad else "ok"}
    return out


class FakeLLM(LLM):
    """Answers each task from a callable (payload -> dict or str). A task nobody set up fails the test."""

    def __init__(self, **responders):
        self.responders = responders
        self.payloads: list[tuple[str, dict]] = []

    def complete(self, task, payload):
        self.payloads.append((task, payload))
        if task not in self.responders:
            raise AssertionError(f"unexpected model call: {task}")
        r = self.responders[task](payload)
        return r if isinstance(r, str) else json.dumps({"fields": r} if task.endswith("mapping") else r)
