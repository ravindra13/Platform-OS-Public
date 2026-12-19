"""
Dependency analysis for metadata deletes.

Deleting a field or an object is only safe when nothing else still points at it.  Everything that can point
at a field is resolved here to concrete ``(object, field)`` pairs:

* formulas and validation rules (including navigation paths such as ``Project.StandardHourlyRate``),
* lookup (reference) filters,
* rollup summaries (child object, relationship field, target field, filter),
* flows (assignments, branch conditions, variable formulas, record steps and their target objects).

The scanner is pure (no I/O): hand it the tenant's schemas.  It is deliberately conservative - when an
expression cannot be parsed it falls back to a textual identifier scan, so a legacy/bad expression can
block a delete but never let one through.
"""
import dataclasses
import re
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from foundation.core.schema_types import FieldType
from foundation.expressions.expression_sanitizer import ExpressionError, sanitize_expression

Schemas = Dict[str, Any]            # object name -> ObjectDefinition
Touch = Tuple[str, str]             # (object name, field name)

_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*")
_FLOW_PATH_RE = re.compile(r"\b(?:Record|Prior)\.([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)")
_RECORD_STEP_LISTS = ("field_mappings", "updates", "filters")


# ---- small helpers ----------------------------------------------------------------------------------
def _cfg(config: Any, key: str, default=None):
    if config is None:
        return default
    if isinstance(config, dict):
        return config.get(key, default)
    return getattr(config, key, default)


def _enum_value(v: Any) -> Any:
    return getattr(v, "value", v)


def _ref_target(field_def: Any) -> Optional[str]:
    if field_def.data_type == FieldType.REFERENCE:
        return _cfg(field_def.config, "target_object")
    return None


def _as_plain(node: Any) -> Any:
    """Dataclass / pydantic / dict graph -> plain dicts and lists."""
    if dataclasses.is_dataclass(node) and not isinstance(node, type):
        return {f.name: _as_plain(getattr(node, f.name)) for f in dataclasses.fields(node)}
    if hasattr(node, "model_dump"):
        return _as_plain(node.model_dump())
    if isinstance(node, dict):
        return {k: _as_plain(v) for k, v in node.items()}
    if isinstance(node, (list, tuple)):
        return [_as_plain(v) for v in node]
    return node


def _identifiers(expr: Any, kind: str) -> Set[str]:
    if not isinstance(expr, str) or not expr.strip():
        return set()
    try:
        return set(sanitize_expression(expr, kind=kind).identifiers)
    except ExpressionError:
        # Conservative fallback for expressions the grammar no longer accepts: anything that looks like a name.
        return set(_IDENT_RE.findall(expr))


def _touched(schemas: Schemas, start: str, path: str) -> List[Touch]:
    """The (object, field) pairs a dotted path walks through, e.g. ``P.Rate`` from ZtC -> (ZtC, PId), (ZtP, Rate)."""
    out: List[Touch] = []
    current = start
    for seg in path.split("."):
        schema = schemas.get(current)
        if schema is None:
            break
        fname = seg if seg in schema.fields else (f"{seg}Id" if f"{seg}Id" in schema.fields else None)
        if fname is None:
            break
        out.append((current, fname))
        target = _ref_target(schema.fields[fname])
        if target is None:
            break
        current = target
    return out


# ---- collecting what each piece of metadata touches ------------------------------------------------
def _expression_touches(schemas: Schemas, start: str, expr: Any, kind: str) -> List[Touch]:
    touches: List[Touch] = []
    for ident in _identifiers(expr, kind):
        touches.extend(_touched(schemas, start, ident))
    return touches


def _flow_touches(schemas: Schemas, flow: Any) -> Tuple[List[Touch], Set[str]]:
    """(object, field) pairs and whole objects a flow depends on."""
    plain = _as_plain(flow)
    owner = plain.get("target_object")
    touches: List[Touch] = []
    objects: Set[str] = set()

    def add_path(start: Optional[str], path: str) -> None:
        if start:
            touches.extend(_touched(schemas, start, path))

    def walk(node: Any, target: Optional[str]) -> None:
        if isinstance(node, dict):
            t = target
            if isinstance(node.get("target_object"), str):
                t = node["target_object"]
                objects.add(t)
            for key in _RECORD_STEP_LISTS:
                for item in node.get(key) or []:
                    if isinstance(item, dict) and isinstance(item.get("field"), str):
                        f = item["field"]
                        if f.startswith(("Record.", "Prior.")):
                            add_path(owner, f.split(".", 1)[1])
                        elif t:
                            touches.append((t, f))
            for key, value in node.items():
                if key in ("target_object",):
                    continue
                walk(value, t)
        elif isinstance(node, list):
            for item in node:
                walk(item, target)
        elif isinstance(node, str):
            for m in _FLOW_PATH_RE.finditer(node):
                add_path(owner, m.group(1))

    walk({k: v for k, v in plain.items() if k not in ("flow_id", "trigger_event", "execution_phase", "active")}, None)
    for var in plain.get("variables") or []:
        touches.extend(_expression_touches(schemas, owner, (var or {}).get("expression"), "flow variable") if owner else [])
        for m in _FLOW_PATH_RE.finditer((var or {}).get("expression") or ""):
            add_path(owner, m.group(1))
    return touches, objects


@dataclasses.dataclass
class _Consumer:
    kind: str                      # "formula", "validation rule", "rollup", "flow", "lookup filter on", "reference"
    owner: str                     # object that owns the consumer
    name: str                      # field / rule id / flow id
    touches: List[Touch]
    objects: Set[str]
    suffix: str = ""

    @property
    def label(self) -> str:
        return f"{self.kind} {self.owner}.{self.name}{self.suffix}"


def _describe_field_users(schemas: Schemas) -> Iterable[_Consumer]:
    """Yields one record per consumer of other metadata: what it touches (fields) and depends on (objects)."""
    for oname, schema in schemas.items():
        for fname, fd in schema.fields.items():
            cfg = fd.config
            if fd.data_type == FieldType.FORMULA:
                yield _Consumer("formula", oname, fname,
                                _expression_touches(schemas, oname, _cfg(cfg, "expression"), "formula"), set())
            elif fd.data_type == FieldType.REFERENCE:
                target = _ref_target(fd)
                flt = _cfg(cfg, "filter_expression")
                if flt:
                    pairs = _expression_touches(schemas, oname, flt, "lookup filter")
                    if target:
                        pairs += _expression_touches(schemas, target, flt, "lookup filter")
                        # filters are written against the target object, optionally prefixed by its name
                        for ident in _identifiers(flt, "lookup filter"):
                            if ident.startswith(target + "."):
                                pairs += _touched(schemas, target, ident[len(target) + 1:])
                    yield _Consumer("lookup filter on", oname, fname, pairs, set())
                if target:
                    yield _Consumer("reference", oname, fname, [], {target}, suffix=f" -> {target}")
            elif fd.data_type == FieldType.ROLLUP_SUMMARY:
                child = _cfg(cfg, "child_object")
                pairs: List[Touch] = []
                if child:
                    rel, tgt = _cfg(cfg, "relationship_field"), _cfg(cfg, "target_field")
                    if rel:
                        pairs.append((child, rel))
                    if tgt:
                        pairs.append((child, tgt))
                    pairs += _expression_touches(schemas, child, _cfg(cfg, "filter_expression"), "rollup filter")
                yield _Consumer("rollup", oname, fname, pairs, {child} if child else set())
        for rule in getattr(schema, "validation_rules", []) or []:
            yield _Consumer("validation rule", oname, rule.rule_id,
                            _expression_touches(schemas, oname, rule.error_condition_expr, "validation rule"), set())
        for flow in getattr(schema, "flows", []) or []:
            fid = flow.get("flow_id") if isinstance(flow, dict) else getattr(flow, "flow_id", "?")
            pairs, objs = _flow_touches(schemas, flow)
            yield _Consumer("flow", oname, fid, pairs, objs)


# ---- public API ---------------------------------------------------------------------------------------
def field_dependents(schemas: Schemas, object_name: str, field_name: str) -> List[str]:
    """Human-readable list of everything that would break if ``object_name.field_name`` were deleted."""
    found: List[str] = []
    target = (object_name, field_name)
    for c in _describe_field_users(schemas):
        if c.kind in ("formula", "rollup", "lookup filter on") and c.owner == object_name and c.name == field_name:
            continue                                   # a field's own definition is not a dependent of itself
        if target in c.touches and c.label not in found:
            found.append(c.label)
    return found


def object_dependents(schemas: Schemas, object_name: str) -> List[str]:
    """Everything OUTSIDE the object that still depends on it (its own contents go away with it)."""
    found: List[str] = []
    for c in _describe_field_users(schemas):
        if c.owner == object_name:
            continue
        if object_name in c.objects or any(p[0] == object_name for p in c.touches):
            if c.label not in found:
                found.append(c.label)
    return found
