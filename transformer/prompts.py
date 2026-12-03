import json

from .transform import OPS_DOC

_OPS = "\n".join(f"- {k}: {v}" for k, v in OPS_DOC.items())

MAPPING_RULES = f"""You write a field mapping as JSON: {{"fields": {{"<target field>": [op, op, ...]}}}}.
Every pipeline starts with a `col` or `const` op, followed by transform ops. Allowed ops:
{_OPS}
Map only fields you can fill from the data; leave a target field out rather than guess.
With several sources, every `col` names its source. Reply with the JSON object only."""

SYSTEMS = {
    "propose_mapping": "You connect incoming customer data to a fixed target schema.\n" + MAPPING_RULES,
    "repair_mapping": ("You fix a field mapping that failed validation. Change only what the problems point at.\n"
                       + MAPPING_RULES + "\nIf `consumer_flags` are present, people who use the output reported problems with the evidence "
                       "of the row they pointed at; fix the mapping where the report is right. Return the complete corrected mapping."),
    "review_fields": ('You check whether values belong in the field they sit in: a price field holds no colour name, '
                      'a colour field holds no size or price, a title is not a URL. Judge only that. Do not judge style, '
                      'specificity, completeness or how good the values are. Score 1.0 unless some values clearly belong to '
                      'a different kind of field; lower the score in proportion to the share of such values. '
                      'If `consumer_flags` are present, people who use the output reported problems; each shows the output value and the raw '
                      'source values of the row they pointed at. Judge whether the reported problem is real for that field and lower its score if so, '
                      'and say which flag in the reason. '
                      'Reply {"<field>": {"score": 0..1, "reason": "<short>"}}, JSON object only.'),
    "propose_enrichment": ("A mapping from the customer's columns to the target schema is done. Now find values of OTHER target fields "
                           "that are written in free text (title, description, category columns) or can be derived from a column. "
                           'Reply {"enrich": {"<target field>": [op, ...]}}. Start a pipeline with a `text` op over the columns that hold the text, '
                           "then use find_vocab (the field's vocabulary or lookup list), find_terms, regex or map. For a field with a large "
                           'vocabulary use [{"op":"col",...},{"op":"classify","vocabulary":"<name>"}] on the column holding the customer\'s own category. '
                           "A field may already be mapped from a column (sample rows list the values the customer provided as `provided`; a field not listed there is empty in that row). Propose it anyway when the text also holds the value "
                           "and the provided values are often empty or differ from the text: the engine never overwrites a provided value, it keeps "
                           "the extracted one beside it. Never propose a pipeline that only copies a column that is already mapped. "
                           "Only propose a field when the sample rows show its value appears in the text; a wrong value is worse than none. "
                           "Ops:\n" + _OPS),
    "review_extractions": ("Each case shows the source text of one product and a value that was extracted for a target field. "
                           'Decide whether the value is correct for that text. Reply {"results": {"<id>": true|false}}, JSON object only.'),
    "reconcile_conflicts": ("Each case shows the source text of one product, the value the customer provided for a field, and a value "
                            "extracted from the text. Decide which is right. "
                            'Reply {"results": {"<id>": "provided"|"suggested"|"neither"}}, JSON object only.'),
    "classify_terms": ("Each label is a customer's own product category, in any language. For each, give one to four short English "
                       'words for the product type it names (singular nouns). If "examples" are given, they are titles of products in that category: use them to see what the '
                       'products are, because a label can be broader than the products. Reply {"<label>": ["word", ...]}, JSON object only.'),
    "classify_choose": ("Each item has a customer category label, example products from it and candidate categories from a standard taxonomy. Choose the candidate that fits "
                        "ALL the example products, as specifically as they allow: when the examples are of different kinds, choose the broader candidate that contains them all, not one "
                        "that fits only some of them. Give its index, or null if none fits. If \"not\" lists indexes, those were tried and judged wrong: do not choose them. "
                        'Reply {"<label>": <index or null>}, JSON object only.'),
    "classify_review": ("Each item has a customer category label, example products from it, the category that was chosen for it from a standard taxonomy and the other "
                        "candidates. Answer false only when the chosen category is wrong for some of the products (a different kind of product, an accessory instead of the product itself) "
                        "or too narrow to contain all of them. A broader category that contains all the products is right, even if a narrower candidate fits some of them better. "
                        'Reply {"<label>": true|false}, JSON object only.'),
    "choose_merge_key": ('Two data sources must be joined. Pick the column pair that identifies the same entity. '
                         'Reply {"choice": <index>} only.'),
}


def render(task: str, payload: dict) -> tuple[str, str]:
    return SYSTEMS[task], json.dumps(payload, ensure_ascii=False, indent=1, default=str)
