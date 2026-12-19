# foundation/metadata/definition_sanitizer.py
"""
Pure (no I/O) sanitisation of metadata *definitions*: field configs, validation
rules and flow expressions.  The schema engine calls these before anything is
persisted, and stores the NORMALISED values they return, never the raw input.
"""
import difflib
import graphlib
import keyword
import re
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from foundation.core.schema_types import FieldType, ReferenceConfig
from foundation.expressions.expression_sanitizer import (
    CONTROL_RE, ExpressionError, _HTML_TAG_RE, SanitizedExpression, require_boolean, sanitize_expression,
    sanitize_identifier, sanitize_message,
)

NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,62}$")
RULE_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_\-]{0,63}$")
FORMULA_RETURN_TYPES = {
    "STRING", "NUMBER", "BOOLEAN", "CURRENCY", "PERCENT", "DATE", "DATETIME",
    "TIME", "EMAIL", "PHONE", "URL", "GEOLOCATION",
}
MAX_PICKLIST_VALUES = 500
MAX_FLOW_DEPTH = 20
MAX_FLOW_STEPS = 500


# ---- names ----------------------------------------------------------------
def check_object_name(name: Any) -> str:
    name = sanitize_identifier(name, what="object name", pattern=NAME_RE)
    if keyword.iskeyword(name):
        raise ExpressionError(f"'{name}' is a reserved word and cannot be used as an object name.")
    return name


MAX_LABEL_LENGTH = 120


def sanitize_label(label: Any, *, what: str = "label") -> str:
    """Labels are shown in navigation and headers: single line, no HTML, 1-120 characters."""
    if not isinstance(label, str):
        raise ExpressionError(f"The {what} must be text.")
    clean = sanitize_message(label, what=what)          # trims, single line, no HTML tags, no control characters
    if len(clean) > MAX_LABEL_LENGTH:
        raise ExpressionError(f"The {what} is too long ({len(clean)} > {MAX_LABEL_LENGTH} characters).")
    return clean


def find_case_collision(name: str, existing) -> Optional[str]:
    """An existing name that differs from ``name`` only by letter case (or None)."""
    lowered = name.lower()
    for other in existing:
        if other != name and other.lower() == lowered:
            return other
    return None


# Names that mean something inside formulas / flows: a field called ``Record`` or ``UPPER`` would be ambiguous.
def _function_names():
    from foundation.expressions.expression_sanitizer import FUNCTION_ARITY
    return frozenset(FUNCTION_ARITY)


RESERVED_FIELD_NAMES = frozenset({"Record", "Prior"}) | _function_names()


def check_field_name(name: Any) -> str:
    name = sanitize_identifier(name, what="field name", pattern=NAME_RE)
    if keyword.iskeyword(name):
        raise ExpressionError(f"'{name}' is a reserved word and cannot be used as a field name.")
    if name in RESERVED_FIELD_NAMES:
        raise ExpressionError(f"'{name}' is reserved by the formula/flow language and cannot be used as a field name.")
    return name


def check_rule_id(rule_id: Any) -> str:
    return sanitize_identifier(rule_id, what="rule id", pattern=RULE_ID_RE)


# ---- field configs --------------------------------------------------------
def sanitize_picklist_config(config: Any) -> Dict[str, Any]:
    values = config.get("allowed_values") if isinstance(config, dict) else None
    if not isinstance(values, list) or not values:
        raise ExpressionError("A PICKLIST field needs a non-empty allowed_values list.")
    if len(values) > MAX_PICKLIST_VALUES:
        raise ExpressionError(f"A PICKLIST can have at most {MAX_PICKLIST_VALUES} values.")
    cleaned: List[str] = []
    for v in values:
        if not isinstance(v, str):
            raise ExpressionError(f"PICKLIST values must be text, got {v!r}.")
        v = v.strip()
        if not v or len(v) > 255 or CONTROL_RE.search(v):
            raise ExpressionError(f"Invalid PICKLIST value {v!r} (1-255 characters, no control characters).")
        try:
            v.encode("utf-8")
        except UnicodeEncodeError:
            raise ExpressionError("PICKLIST value contains invalid unicode.")
        if v in cleaned:
            raise ExpressionError(f"Duplicate PICKLIST value '{v}'.")
        cleaned.append(v)
    out = dict(config)
    out["allowed_values"] = cleaned
    return out


def sanitize_formula_config(config: Any) -> Tuple[Dict[str, Any], SanitizedExpression]:
    if not isinstance(config, dict) or "expression" not in config:
        raise ExpressionError("A FORMULA field needs an expression.")
    s = sanitize_expression(config["expression"], kind="formula")
    out = dict(config)
    out["expression"] = s.normalized
    if config.get("decimals") is not None:
        from foundation.core import money
        try:
            out["decimals"] = money.check_money_config("NUMBER", {"decimals": config["decimals"]})["decimals"]
        except ValueError as exc:
            raise ExpressionError(str(exc))
    rtype = config.get("return_type")
    if rtype is not None:
        if not isinstance(rtype, str) or rtype.upper() not in FORMULA_RETURN_TYPES:
            raise ExpressionError(
                f"Invalid formula return_type {rtype!r}. Use one of: {', '.join(sorted(FORMULA_RETURN_TYPES))}."
            )
        out["return_type"] = rtype.upper()
    return out, s


def sanitize_filter_expression(expr: Any, *, kind: str) -> Optional[str]:
    """Optional filter (lookup / rollup).  Empty -> None, otherwise the normalised text."""
    if expr is None or (isinstance(expr, str) and not expr.strip()):
        return None
    return sanitize_expression(expr, kind=kind).normalized


# ---- schema view (for reference checks) ----------------------------------
@dataclass(frozen=True)
class FieldInfo:
    data_type: FieldType
    target_object: Optional[str] = None


SchemaView = Dict[str, Dict[str, FieldInfo]]


def field_info(field_def: Any) -> FieldInfo:
    cfg = field_def.config
    target = None
    if field_def.data_type == FieldType.REFERENCE and cfg:
        target = cfg.get("target_object") if isinstance(cfg, dict) else getattr(cfg, "target_object", None)
    return FieldInfo(field_def.data_type, target)


def _suggest(name: str, candidates) -> str:
    close = difflib.get_close_matches(name, list(candidates), n=1)
    return f" Did you mean '{close[0]}'?" if close else ""


def resolve_path(view: SchemaView, object_name: str, path: str) -> FieldInfo:
    """Mirrors QueryParser: a segment is a field name, or a reference field name minus its 'Id' suffix."""
    parts = path.split(".")
    current = object_name
    info: Optional[FieldInfo] = None
    for i, seg in enumerate(parts):
        fields = view.get(current)
        if fields is None:
            raise ExpressionError(f"Cannot resolve '{path}': object '{current}' does not exist.")
        actual = seg if seg in fields else (f"{seg}Id" if f"{seg}Id" in fields else None)
        if actual is None:
            raise ExpressionError(f"Unknown field '{seg}' on '{current}' (in '{path}').{_suggest(seg, fields)}")
        info = fields[actual]
        if i < len(parts) - 1:
            if info.data_type != FieldType.REFERENCE or not info.target_object:
                raise ExpressionError(f"'{seg}' on '{current}' is not a reference, so '{path}' cannot go through it.")
            current = info.target_object
    return info


def check_references(view: SchemaView, object_name: str, s: SanitizedExpression) -> Dict[str, FieldType]:
    """Every field the expression mentions must exist.  Returns path -> FieldType."""
    types: Dict[str, FieldType] = {}
    problems: List[str] = []
    for ident in sorted(s.identifiers):
        try:
            types[ident] = resolve_path(view, object_name, ident).data_type
        except ExpressionError as exc:
            problems.append(str(exc))
    if problems:
        raise ExpressionError(" ".join(problems))
    return types


def detect_formula_cycle(formulas: Dict[str, SanitizedExpression]) -> None:
    """A formula chain that loops would block EVERY save of the object at runtime."""
    graph = {
        name: {i for i in s.identifiers if "." not in i and i in formulas}
        for name, s in formulas.items()
    }
    try:
        tuple(graphlib.TopologicalSorter(graph).static_order())
    except graphlib.CycleError as exc:
        cycle = " -> ".join(exc.args[1]) if len(exc.args) > 1 else "?"
        raise ExpressionError(f"Circular formula dependency: {cycle}.")


# ---- validation rules -----------------------------------------------------
def sanitize_rule(
    rule_id: Any, expr: Any, message: Any,
    *, object_name: Optional[str] = None, view: Optional[SchemaView] = None,
) -> Tuple[str, str, str]:
    rid = check_rule_id(rule_id)
    s = sanitize_expression(expr, kind="validation rule condition")
    type_of: Optional[Callable[[str], Any]] = None
    if view is not None and object_name is not None:
        types = check_references(view, object_name, s)
        type_of = types.get
    require_boolean(s, type_of)
    return rid, s.normalized, sanitize_message(message, what="validation rule error message")


# ---- flows ----------------------------------------------------------------
def _get(obj: Any, key: str, default=None):
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def sanitize_flow_expressions(flow_def: Any) -> None:
    """Normalise (in place) every text expression inside a flow: branch conditions and variable formulas."""
    count = 0

    def walk(steps: Any, depth: int) -> None:
        nonlocal count
        if depth > MAX_FLOW_DEPTH:
            raise ExpressionError(f"Flow is nested too deeply (more than {MAX_FLOW_DEPTH} levels).")
        for step in steps or []:
            count += 1
            if count > MAX_FLOW_STEPS:
                raise ExpressionError(f"Flow has too many steps (more than {MAX_FLOW_STEPS}).")
            cfg = _get(step, "config") or {}
            if _get(step, "function_name") == "LOGICAL_BRANCH" and isinstance(cfg.get("condition"), str):
                cfg["condition"] = sanitize_expression(
                    cfg["condition"], kind=f"flow step '{_get(step, 'step_id', '?')}' condition"
                ).normalized
            for child in ("true_steps", "false_steps", "loop_steps"):
                walk(_get(step, child), depth + 1)

    walk(_get(flow_def, "steps"), 1)
    for var in _get(flow_def, "variables") or []:
        expr = _get(var, "expression")
        if expr:
            norm = sanitize_expression(expr, kind=f"flow variable '{_get(var, 'name', '?')}' expression").normalized
            if isinstance(var, dict):
                var["expression"] = norm
            else:
                var.expression = norm


# ---- UI metadata: layouts, saved views, capabilities ---------------------------------------------------------
# The renderers the frontend knows (frontend/js/layout_factory.js) plus the record detail layout.
KNOWN_LAYOUT_NAMES = frozenset({
    "list", "kanban", "calendar", "split_pane", "gantt", "spatial", "spreadsheet", "hierarchy",
    "inventory", "catalogue", "gallery", "inbox", "detail",
})
_VIEW_ID_RE = re.compile(r"[A-Za-z][A-Za-z0-9_\-]{0,63}")
RESERVED_VIEW_KEYS = frozenset({"view_id", "tab_label", "view_type", "visible_to_roles"})
MAX_UI_CONFIG_BYTES = 64 * 1024
MAX_UI_CONFIG_DEPTH = 12
# keys whose value is a list of field names of the object itself
_FIELD_LIST_KEYS = frozenset({"fields", "columns", "cardFields", "formFields", "editableFields"})


def check_layout_name(name: Any) -> str:
    if not isinstance(name, str) or name not in KNOWN_LAYOUT_NAMES:
        raise ExpressionError(f"Unknown layout {name!r}. Use one of: {', '.join(sorted(KNOWN_LAYOUT_NAMES))}.")
    return name


def check_view_id(view_id: Any) -> str:
    return sanitize_identifier(view_id, what="view id", pattern=_VIEW_ID_RE)


def sanitize_ui_config(config: Any, *, what: str = "configuration") -> Dict[str, Any]:
    """A layout/view configuration is stored verbatim and rendered by the frontend: bound its shape and keep markup out."""
    import json
    if not isinstance(config, dict):
        raise ExpressionError(f"The {what} must be an object.")

    def walk(node: Any, depth: int) -> None:
        if depth > MAX_UI_CONFIG_DEPTH:
            raise ExpressionError(f"The {what} is nested too deeply (more than {MAX_UI_CONFIG_DEPTH} levels).")
        if isinstance(node, dict):
            for k, v in node.items():
                if not isinstance(k, str) or not k or len(k) > 100 or CONTROL_RE.search(k):
                    raise ExpressionError(f"The {what} has an invalid key {k!r}.")
                walk(v, depth + 1)
        elif isinstance(node, list):
            for v in node:
                walk(v, depth + 1)
        elif isinstance(node, str):
            if len(node) > 2000 or CONTROL_RE.search(node):
                raise ExpressionError(f"The {what} contains an overlong or control-character string.")
            if _HTML_TAG_RE.search(node):
                raise ExpressionError(f"The {what} must not contain HTML tags.")
        elif not (node is None or isinstance(node, (bool, int, float))):
            raise ExpressionError(f"The {what} contains an unsupported value of type {type(node).__name__}.")

    walk(config, 1)
    if len(json.dumps(config)) > MAX_UI_CONFIG_BYTES:
        raise ExpressionError(f"The {what} is too large (over {MAX_UI_CONFIG_BYTES // 1024} KB).")
    return config


def check_layout_fields(config: Any, field_names: Iterable[str], *, what: str = "layout") -> None:
    """Lists of plain field names inside a layout must name real fields (dotted paths: the first segment must)."""
    known = set(field_names)
    missing: List[str] = []

    def exists(name: str) -> bool:
        head = name.split(".")[0]
        return head in known or f"{head}Id" in known

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                if k in _FIELD_LIST_KEYS and isinstance(v, list):
                    missing.extend(x for x in v if isinstance(x, str) and not exists(x))
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(config)
    if missing:
        raise ExpressionError(f"The {what} names field(s) that do not exist: {', '.join(sorted(set(missing))[:8])}.")


def sanitize_capabilities(capabilities: Any) -> List[str]:
    if not isinstance(capabilities, list) or len(capabilities) > 50:
        raise ExpressionError("capabilities must be a list of at most 50 names.")
    out: List[str] = []
    for c in capabilities:
        if not isinstance(c, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_\-]{0,63}", c):
            raise ExpressionError(f"Invalid capability name {c!r}.")
        if c not in out:
            out.append(c)
    return out
