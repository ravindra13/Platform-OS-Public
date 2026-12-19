# Expression & data-type sanitisation

**Rule:** nothing is stored un-sanitised, and malformed data is refused. Every formula, validation rule, filter and
flow condition goes through one gate and only its *normalised* form is persisted.

## Where the gate sits
`MetadataSchemaEngine` (`add_field`, `update_field`, `add_validation_rule`, `update_validation_rule`,
`upsert_flow_definition`) is the single choke point, so REST, the AI tools and manifest import are all covered.
The evaluator uses the same sanitiser at runtime, so metadata that predates the gate also cannot run anything outside
the grammar (it now fails loudly instead of silently returning `None`).

* `foundation/expressions/expression_sanitizer.py`: grammar whitelist, limits, normalisation (`ast.unparse`, round-trip checked).
* `foundation/metadata/definition_sanitizer.py`: field configs, picklists, rules, flows, reference resolution, formula cycles.
* `foundation/metadata/type_validator.py`: format-level validation of every field type.

## Expression grammar
Allowed: numbers, text and `True/False/None` literals; `+ - * /`; unary `- + not`; `== != > < >= <=`; `and`/`or`;
field names and dotted paths (`Customer.Email`); the built-in functions
`UPPER LOWER CONTAINS BEGINS_WITH IF NOW TODAY IS_NULL` with their exact arity.
Everything else is rejected with a reason (`a if b else c` -> use `IF(a, b, c)`; `**`, `//`, `%`, `in`, `is`, lists,
subscripts, anonymous functions, f-strings, comprehensions, unknown functions, keyword/starred arguments ...).

Limits: 1000 characters, 150 nodes, 24 levels deep, text literals 200 chars, numbers within +/-(2^53-1),
no control characters / line breaks / lone surrogates, no identifiers starting with `__`, dotted paths <= 6 levels.

Additionally, when stored on an object:
* every referenced field must exist (same navigation rule as the query parser: `Customer` -> `CustomerId`); the error
  suggests the nearest name;
* a formula chain that loops (`A -> B -> A`, or `A -> A`) is refused - it would block every save of the object;
* a validation rule must evaluate to true/false (a comparison, `and/or/not`, a boolean function, or a BOOLEAN field);
* `rule_id`, object and field names are `[A-Za-z][A-Za-z0-9_]*`; Python keywords and redefining a system field are refused;
* rule messages are trimmed, single-line, <= 300 chars, with no HTML tags;
* picklist values are non-empty, unique, <= 255 chars, <= 500 values; `return_type` must be a known type.

## Data types
* NUMBER / CURRENCY / PERCENT: int or float, not bool, finite (no NaN or Infinity), within +/-(2^53-1).
* STRING: text up to 32 768 chars, no control characters except tab/CR/LF, valid unicode.
* BOOLEAN: true or false only.
* DATE: YYYY-MM-DD, a real calendar date, years 1900-2200.
* DATETIME: ISO 8601 (T or space; seconds, fraction and Z or +hh:mm optional), valid ranges.
* TIME: HH:MM[:SS[.ffffff]].
* EMAIL: single address, up to 254 chars, dotted domain, no spaces.
* PHONE: digits with + ( ) - . and spaces, 7-15 digits, optional x123 extension.
* URL: http or https with a host, up to 2048 chars, no whitespace.
* GEOLOCATION: lat,lng within -90..90 and -180..180.
* REFERENCE and record Id: 1-128 chars: letters, digits and . _ : @ + -
* PICKLIST: text from the allowed list.
* FORMULA: result checked against return_type (numeric, BOOLEAN, DATE ...); always finite and storable.

A required text field that is blank or whitespace-only counts as missing. Rollup values are engine-owned: USER-mode
writes to them are dropped (SYSTEM-mode, used by the rollup engine itself, still writes them).

Business ranges (e.g. "GST between 0 and 28") are intentionally *not* type rules; express them as validation rules.

## Rolling out
1. Back up, then run the read-only audit against the real database:
   `POSTGRES_DSN=postgresql://... python -m scripts.audit_sanitization [--tenant TENANT-ACME]`
   It lists stored formulas/rules that would now be rejected and stored values that violate the type rules
   (e.g. a `DATE` holding `"garbage"`). A record holding such a value cannot be saved again until it is corrected,
   because every save validates the whole record.
2. Fix what it reports, re-run until clean, deploy.
3. `pytest tests -q` (set `TEST_POSTGRES_DSN` for the database tests).

## Known limits
* Add-time checks cannot know runtime values: `Label * 5` with a STRING `Label` is accepted (numeric text is allowed in
  arithmetic) and fails at runtime with "Text cannot be multiplied" for non-numeric text.
* `IF()` evaluates both branches, so `IF(x == 0, 0, 10 / x)` still divides by zero when `x == 0` (pre-existing).
* Rollup `filter_expression` is validated and stored but the rollup engine does not apply it (pre-existing).
