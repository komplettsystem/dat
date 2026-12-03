"""The report that goes with an output: what was read, how each field of the result was filled, what was found in the text or not, what the run cost.

It holds names and counts, never rows or failing values. The mapping lines may contain the customer's own spellings (a translation table), as the mapping
view does, so it goes only to the customer whose run it is. It is a file next to the output, deleted when the output is, and downloaded the same way."""


def build(*, job: str, customer: str, schema: str, result, inputs: list, seconds: float, model_seconds: float, at: str) -> dict:
    rows = result.rows_out
    found: dict = {}  # field -> {action: rows} for what enrichment did to the rows
    for key, n in result.extension_counts.items():
        name, _, action = key.rpartition(":")
        found.setdefault(name, {})[action] = n
    fields = []
    for name, filled in result.field_stats.items():
        counts = found.get(name, {})
        fields.append({"field": name, "how": result.mapping_lines.get(name, ""), "filled": filled, "empty": rows - filled,
                       "rejected": counts.get("rejected", 0),  # a value the schema does not accept: left empty
                       "found_in_text": {a: n for a, n in counts.items() if a not in ("rejected", "dropped_formula")}})
    enrichment = [{"field": name, "used": not s.get("dropped"), "why_not": s.get("dropped") or "", "mode": s.get("mode"),
                   "cases_reviewed": s.get("cases_reviewed"), "precision": s.get("precision"), "carried_over": bool(s.get("carried_over")),
                   **({"labels_judged": s["labels_judged"], "labels_rejected": s["labels_rejected"], "labels_recovered": s.get("labels_recovered", 0)} if "labels_judged" in s else {})} for name, s in result.enrichment.items()]
    checked = result.report.fields if result.report else {}
    return {
        "report_version": 1, "at": at, "job": job, "customer": customer, "schema": schema, "status": result.status, "mapping_version": result.version,
        "inputs": inputs,
        "rows": {"in": result.merge["rows"] if result.merge else rows, "out": rows, **({"without_partner": result.merge["unmatched"], "duplicate_keys": result.merge["duplicate_keys"]} if result.merge else {})},
        "fields": fields,
        "not_mapped": {"count": len(checked) - len(result.field_stats), "required": [n for n, f in checked.items() if f.required and n not in result.field_stats]},  # by what the output holds, so a first run and a reuse count alike
        "enrichment": enrichment,
        "notes": list(result.notes),
        "problems": list(result.report.problems[:10]) if result.report else [],
        "seconds": round(seconds, 1), "model_seconds": round(model_seconds, 1), "model_calls": result.llm_calls, "cost_usd": round(result.cost_usd, 5),
    }
