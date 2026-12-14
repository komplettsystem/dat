# Config formats

Everything a person may want to change without touching code lives in this directory, as JSON files that are committed to git. `python3 -m transformer.check` validates all of it. Run it after every edit.

## schemas/<schema_id>.json

A target schema: the shape the engine transforms customer data into. The file name must equal `schema`.

```
{
  "schema": "google_merchant_product",
  "vertical": "retail",
  "kind": "catalog",
  "family": "google",
  "description": "one sentence",
  "sources": [{"url": "https://...", "retrieved": "2026-11-30"}],
  "unverified": ["anything in this file that was not confirmed on a fetched page"],
  "fields": {
    "price": {"type": "money", "required": true, "description": "what the field holds, in the spec's words", "max_length": 100}
  }
}
```

1. `kind` is `catalog` (product or listing feeds), `events` (user events) or `leads`.
2. `vertical` is one of `retail`, `hotel`, `flight`, `destination`, `real_estate`, `vehicle`, `job`, `education`, `events`, `leads`, `local`, `custom`.
3. `family` is `google`, `meta` or `own`. `google` and `meta` schemas must list `sources`.
4. A field `type` is one of `string`, `number`, `integer`, `boolean`, `enum`, `url`, `datetime` (ISO 8601), `date` (ISO 8601 date), `money` (text such as `15.00 USD`, as Google and Meta write prices), `json` (an object or array, or text that parses as one).
5. `required: true` only when the specification requires the field for every item. A field required under a condition ("for apparel", "if no gtin") is `required: false` with the condition written in `required_when`.
6. An `enum` field lists its values inline in `values`, or names a vocabulary in `vocabulary`. A `string` field may also name a `vocabulary` to be checked against a reference list or pattern.
7. Optional keys: `max_length`, `pattern` (a regular expression), `repeated` (true if the specification allows several values), `note`, `open`, `lookup`, `personal`. `personal: true` marks a field that holds personal data: the model sees the shape of its values (letters as x, digits as 9), not the values. `lookup` names a vocabulary the engine scans free text with to find this field's value (colour names for `color`), without making that vocabulary a validation rule. With `open: true` on a field that names a vocabulary, a text value outside the list is accepted too (custom event names, for example). Values the vocabulary knows are still normalised to its canonical spelling.
8. Field names are flat. A nested parameter is written with dots, for example `custom_data.value`.

## vocabularies/<name>.json

A controlled list of values, or a format. The file name must equal `name`. Names that belong to one family start with `google_`, `meta_` or `ga4_`. Shared reference lists have plain names (`iso_currency`, `iso_country`, `iso_language`).

```
{
  "name": "google_availability",
  "kind": "closed",
  "description": "one sentence",
  "sources": [{"url": "https://...", "retrieved": "2026-11-30"}],
  "unverified": [],
  "values": {
    "in_stock": ["in stock", "instock", "available", "yes", "auf lager"],
    "out_of_stock": ["out of stock", "sold out", "no", "ausverkauft"]
  }
}
```

1. `kind: closed` is a short list the target specification defines. `kind: reference` is a large list taken from a standard (currencies, countries, a product taxonomy). `kind: pattern` is a format given as one regular expression in `pattern`, with no `values`.
2. `values` maps each canonical value (exactly what the output must contain) to the raw spellings customers use for it. A plain list is allowed when there are no spellings to add.
3. Spellings are compared lower-case with whitespace collapsed. Give common English spellings, and German, French, Italian and Spanish ones where they are obvious. Never list a spelling under two canonical values.
4. The output is valid for a vocabulary field only when it equals a canonical value exactly.

## customers/<customer>.json

What a person knows about one customer's data. The engine applies it on top of the schema. All keys are optional except `customer`.

```
{
  "customer": "acme",
  "description": "who this is and where the files come from",
  "hints": {"price": "the column price_eur holds German-format prices"},
  "sources": {"catalog": {"ignore_columns": ["internal_notes"], "notes": "semicolon separated, ISO-8859-1", "sheet": "Data", "header_row": 3}},
  "pins": {"currency": [{"op": "const", "value": "EUR"}]},
  "synonyms": {"google_availability": {"in_stock": ["ja", "verfuegbar"]}},
  "merge": {"primary": "catalog", "key": {"catalog": "sku", "stock": "item_id"}, "how": "left"},
  "enrichment": {"color": "reconcile", "material": "suggest_only", "pattern": "off"},
  "mask_columns": ["name", "contact"],
  "output_format": "xlsx",
  "plan": "paid",
  "notes": "free text the model reads"
}
```

1. `hints` are read by the model when it proposes or repairs a mapping. They do not force anything.
2. `pins` are fixed pipelines for target fields. The model cannot change them. Use them when a field must be filled one way for this customer.
3. `synonyms` add raw spellings to a vocabulary for this customer only. They act at run time, so a change takes effect on the next file without re-onboarding.
4. `merge` fixes the join between two sources and skips the engine's key scoring.
5. `enrichment` sets, per target field, what the engine does with values it finds in free text or by classifying a category (see `docs/REFERENCE.md`): `fill_empty` (default) fills empty fields and keeps a provided value; `suggest_only` never fills and only reports; `reconcile` lets a model judge a sample of provided-versus-found conflicts once and, if the found value wins in at least 80% of them, replaces provided values; `off` skips the field. A provided value that is replaced or kept against a different finding is always written to the row's `_extension`.
6. A change to `hints`, `sources`, `pins`, `merge`, `enrichment` or `notes`, or to a schema's fields, makes the engine re-check the locked mapping for that customer and propose a new version if needed. `plan`, `mask_columns`, `output_format` and `category_as` do not: they change what the customer may do, what the model sees and what file the result is written as, not the mapping.
6a. `sources.<name>` is read by the model (`ignore_columns`, `notes`), except `sheet` and `header_row`, which the reader obeys for an `.xlsx` source: the sheet's name (case does not matter, a hidden sheet can be named) and the row number of the header (1 is the first row). Without them the first visible sheet with a table is used and the header row is found by looking at the top 30 rows.
7. `mask_columns` lists columns whose values the model must not see, on top of the columns the engine already recognises as personal by their names (email, phone, first name, address, iban and the like) and the emails, IBANs and international phone numbers it finds in any text. A bare `name` is masked when the target is a lead layout (kind `leads`) and not in a catalog or event layout, where a product or event has one: list it here when it holds people in those.
7a. `output_format` (csv, xlsx, jsonl or parquet) is this customer's default result format. A run can ask for another one; without either, the service's `output_format` in `config.toml` applies.
7b. `category_as` (`path` or `id`) is how a Google product category is written in the result: its full English path (the default) or its numeric id, which is the same in every language. Google and Meta take either one. Like `output_format`, it does not change the mapping and never forces a recheck.
8. `plan` names a plan in `config/plans.json`. A customer without one gets the plan marked `default`; without a plans file nothing is limited.
