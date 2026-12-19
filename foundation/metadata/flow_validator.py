"""
Definition-time validation of flows.

Expressions inside a flow are sanitised by ``definition_sanitizer.sanitize_flow_expressions``; this module
validates the *structure*: triggers, phases, step functions, step ids, referenced objects and fields,
required fields of created records, variables and condition operators.  Without it a malformed flow is
accepted, then fails (or worse, silently does nothing) on the first save of its object.

Pure (no I/O): the engine loads the schemas a flow refers to and passes them in.
"""
import dataclasses
import re
from typing import Any, Dict, List, Optional, Set

from foundation.core.schema_types import FieldType
from foundation.expressions.expression_sanitizer import ExpressionError

VALID_TRIGGERS = frozenset({"ON_CREATE", "ON_UPDATE", "ON_CREATE_OR_UPDATE", "ON_SAVE"})
UNSUPPORTED_TRIGGERS = frozenset({"ON_DELETE"})          # accepted by older clients but never executed by the pipeline
VALID_PHASES = frozenset({"BEFORE_SAVE", "AFTER_SAVE"})
CONTROL_FUNCTIONS = frozenset({"LOGICAL_BRANCH", "FOR_EACH"})
CONDITION_OPERATORS = frozenset({"==", "!=", ">", "<", ">=", "<=", "IS_NULL", "CONTAINS", "BEGINS_WITH", "IN"})
FETCH_OPERATORS = frozenset({"==", "=", "!=", "<>", ">", "<", ">=", "<=", "IN", "LIKE", "ILIKE"})
VARIABLE_TYPES = frozenset({"RECORD", "RECORD_COLLECTION"} | {t.value for t in FieldType if t not in (FieldType.REFERENCE, FieldType.FORMULA, FieldType.ROLLUP_SUMMARY)})

FLOW_ID_RE = re.compile(r"[A-Za-z][A-Za-z0-9_\-]{0,63}")
STEP_ID_RE = re.compile(r"[A-Za-z][A-Za-z0-9_\-]{0,63}")
VAR_NAME_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,62}")
_NAMESPACES = ("Record", "Prior")


def _g(obj: Any, key: str, default=None):
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def _plain(node: Any) -> Any:
    if dataclasses.is_dataclass(node) and not isinstance(node, type):
        return {f.name: _plain(getattr(node, f.name)) for f in dataclasses.fields(node)}
    if hasattr(node, "model_dump"):
        return _plain(node.model_dump())
    if isinstance(node, dict):
        return {k: _plain(v) for k, v in node.items()}
    if isinstance(node, (list, tuple)):
        return [_plain(v) for v in node]
    return node


def referenced_objects(flow_def: Any) -> Set[str]:
    """Every object a flow's steps point at (so the caller can load their schemas)."""
    found: Set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            t = node.get("target_object")
            if isinstance(t, str) and t:
                found.add(t)
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(_plain(flow_def))
    return found


class _Ctx:
    def __init__(self, flow: Dict[str, Any], schemas: Dict[str, Any], known_functions: Optional[Set[str]]):
        self.flow = flow
        self.owner = flow["target_object"]
        self.schemas = schemas
        # None = unknown which step functions exist (caller did not say): function names are then not judged.
        self.functions = None if known_functions is None else set(known_functions) | CONTROL_FUNCTIONS
        self.variables: Set[str] = set()
        self.step_ids: Set[str] = set()
        self.errors: List[str] = []
        self.phase = flow.get("execution_phase", "BEFORE_SAVE")
        self.scratch: Set[str] = set()          # Record.<name> values a flow computes for later steps (AFTER_SAVE only)

    def err(self, msg: str) -> None:
        self.errors.append(msg)

    # -- field checks ----------------------------------------------------------------------------
    def _schema(self, obj: str, where: str):
        s = self.schemas.get(obj)
        if s is None:
            self.err(f"{where}: object '{obj}' does not exist.")
        return s

    def check_record_path(self, path: str, where: str) -> None:
        """``Record.Status`` / ``Prior.Customer.Email``: the field (and any navigation) must exist."""
        parts = path.split(".")
        if parts[0] not in _NAMESPACES or len(parts) < 2:
            return
        if parts[0] == "Record" and parts[1] in self.scratch:
            return
        current = self.owner
        for i, seg in enumerate(parts[1:]):
            schema = self.schemas.get(current)
            if schema is None:
                return                                  # cannot navigate further; the target object is reported elsewhere
            fname = seg if seg in schema.fields else (f"{seg}Id" if f"{seg}Id" in schema.fields else None)
            if fname is None:
                self.err(f"{where}: unknown field '{seg}' on '{current}' (in '{path}').")
                return
            fd = schema.fields[fname]
            if i < len(parts) - 2:
                cfg = fd.config
                target = (cfg.get("target_object") if isinstance(cfg, dict) else getattr(cfg, "target_object", None)) \
                    if fd.data_type == FieldType.REFERENCE else None
                if not target:
                    self.err(f"{where}: '{seg}' on '{current}' is not a reference, so '{path}' cannot go through it.")
                    return
                current = target

    def check_writable_field(self, obj: str, field: str, where: str) -> None:
        schema = self._schema(obj, where)
        if schema is None:
            return
        fd = schema.fields.get(field)
        if fd is None:
            self.err(f"{where}: unknown field '{field}' on '{obj}'.")
        elif fd.is_system:
            self.err(f"{where}: '{obj}.{field}' is a system field and cannot be set by a flow.")
        elif fd.data_type in (FieldType.FORMULA, FieldType.ROLLUP_SUMMARY):
            self.err(f"{where}: '{obj}.{field}' is computed by the engine and cannot be set by a flow.")

    def check_operand_ref(self, value: Any, where: str) -> None:
        if not isinstance(value, str) or not value:
            self.err(f"{where}: a REFERENCE operand needs a path.")
            return
        root = value.split(".")[0]
        if root in _NAMESPACES:
            self.check_record_path(value, where)
        elif root not in self.variables:
            self.err(f"{where}: '{root}' is not a declared flow variable.")


def _validate_conditions(ctx: _Ctx, cond: Any, where: str) -> None:
    if cond is None or cond == "":
        ctx.err(f"{where}: a branch needs a condition.")
        return
    if isinstance(cond, str):
        # Expression text (already sanitised). Its names must be Record./Prior. paths or declared variables:
        # a bare field name such as ``Amt > 5`` is never resolved by the flow engine and would silently never match.
        from foundation.expressions.expression_sanitizer import sanitize_expression
        try:
            idents = sanitize_expression(cond, kind="flow condition").identifiers
        except ExpressionError as exc:
            ctx.err(f"{where}: {exc}")
            return
        for ident in sorted(idents):
            root = ident.split(".")[0]
            if root in _NAMESPACES:
                ctx.check_record_path(ident, where)
            elif root not in ctx.variables and ident not in ("True", "False", "None"):
                ctx.err(f"{where}: '{ident}' is not Record.<field>, Prior.<field> or a declared flow variable "
                        f"(did you mean 'Record.{ident}'?).")
        return
    items: Any
    if isinstance(cond, dict):
        if "conditions" in cond:
            logic = str(cond.get("condition_logic", "AND")).upper()
            if logic not in ("AND", "OR"):
                ctx.err(f"{where}: condition_logic must be AND or OR, got {cond.get('condition_logic')!r}.")
            items = cond.get("conditions")
        else:
            items = [cond]
    else:
        items = cond
    if not isinstance(items, list):
        ctx.err(f"{where}: conditions must be a list.")
        return
    for i, c in enumerate(items):
        w = f"{where} condition #{i + 1}"
        if isinstance(c, dict) and isinstance(c.get("conditions"), list):
            _validate_conditions(ctx, c, w)
            continue
        if not isinstance(c, dict):
            ctx.err(f"{w}: must be an object.")
            continue
        left = c.get("field") or c.get("left_operand")
        if not isinstance(left, str) or not left:
            ctx.err(f"{w}: needs a 'field'.")
        else:
            root = left.split(".")[0]
            if root in _NAMESPACES:
                ctx.check_record_path(left, w)
            elif root not in ctx.variables:
                ctx.err(f"{w}: '{root}' is not Record, Prior or a declared flow variable.")
        op = c.get("operator", "==")
        if op not in CONDITION_OPERATORS:
            ctx.err(f"{w}: unsupported operator {op!r}. Use one of: {', '.join(sorted(CONDITION_OPERATORS))}.")
        if c.get("rightOperandType") == "REFERENCE":
            ctx.check_operand_ref(c.get("value"), w)
        if op == "IN" and c.get("rightOperandType") != "REFERENCE" and not isinstance(c.get("value"), list):
            ctx.err(f"{w}: the IN operator needs a list value.")


def _validate_step(ctx: _Ctx, step: Dict[str, Any], depth_path: str) -> None:
    sid = step.get("step_id")
    where = f"step '{sid}'" if sid else f"step {depth_path}"
    if not isinstance(sid, str) or not STEP_ID_RE.fullmatch(sid):
        ctx.err(f"{where}: step_id must be letters, digits, '_' or '-', starting with a letter.")
    elif sid in ctx.step_ids:
        ctx.err(f"{where}: duplicate step_id '{sid}'.")
    else:
        ctx.step_ids.add(sid)

    fn = step.get("function_name")
    cfg = step.get("config")
    if not isinstance(fn, str) or not fn:
        ctx.err(f"{where}: needs a function_name.")
        return
    if ctx.functions is not None and fn not in ctx.functions:
        ctx.err(f"{where}: unknown function '{fn}'. Available: {', '.join(sorted(ctx.functions))}.")
        return
    if not isinstance(cfg, dict):
        ctx.err(f"{where}: config must be an object.")
        return

    if fn == "LOGICAL_BRANCH":
        _validate_conditions(ctx, cfg.get("condition"), where)
        for key in ("true_steps", "false_steps"):
            _validate_steps(ctx, step.get(key) or [], f"{depth_path}.{key}")
    elif fn == "FOR_EACH":
        if not cfg.get("list_key") or not cfg.get("item_alias"):
            ctx.err(f"{where}: FOR_EACH needs list_key and item_alias.")
        else:
            ctx.variables.add(str(cfg["item_alias"]))
        loop = step.get("loop_steps") or []
        if not loop:
            ctx.err(f"{where}: FOR_EACH has no loop_steps.")
        _validate_steps(ctx, loop, f"{depth_path}.loop_steps")
    elif fn == "ASSIGN_VARIABLES":
        assignments = cfg.get("assignments")
        if not isinstance(assignments, list) or not assignments:
            ctx.err(f"{where}: ASSIGN_VARIABLES needs at least one assignment.")
            assignments = []
        for a in assignments:
            if not isinstance(a, dict) or not isinstance(a.get("field"), str) or not a["field"]:
                ctx.err(f"{where}: every assignment needs a 'field'.")
                continue
            f = a["field"]
            if f.startswith("Record."):
                rest = f.split(".", 1)[1]
                if "." in rest:
                    ctx.err(f"{where}: cannot assign to a related field ('{f}').")
                elif rest in ctx.schemas.get(ctx.owner).fields:
                    ctx.check_writable_field(ctx.owner, rest, where)
                elif ctx.phase == "AFTER_SAVE":
                    ctx.scratch.add(rest)                # scratch value for later steps / templates
                else:
                    ctx.err(f"{where}: unknown field '{rest}' on '{ctx.owner}' (a BEFORE_SAVE flow can only set real fields; "
                            f"anything else is silently dropped).")
            elif f.startswith("Prior."):
                ctx.err(f"{where}: 'Prior' is read-only.")
            elif not VAR_NAME_RE.fullmatch(f):
                ctx.err(f"{where}: '{f}' is not Record.<field> or a valid variable name.")
            else:
                if f not in ctx.variables:
                    ctx.err(f"{where}: '{f}' is not a declared flow variable (declare it under 'variables').")
            if a.get("rightOperandType") == "REFERENCE":
                ctx.check_operand_ref(a.get("value"), where)
    elif fn in ("CREATE_RECORD", "MODIFY_RECORD"):
        target = cfg.get("target_object")
        if not isinstance(target, str) or not target:
            ctx.err(f"{where}: {fn} needs a target_object.")
            return
        schema = ctx._schema(target, where)
        key = "field_mappings" if fn == "CREATE_RECORD" else "updates"
        rows = cfg.get(key)
        if not isinstance(rows, list) or not rows:
            ctx.err(f"{where}: {fn} needs a non-empty '{key}' list.")
            rows = []
        mapped: Set[str] = set()
        for m in rows:
            if not isinstance(m, dict) or not isinstance(m.get("field"), str):
                ctx.err(f"{where}: every entry of '{key}' needs a 'field'.")
                continue
            mapped.add(m["field"])
            ctx.check_writable_field(target, m["field"], where)
            if m.get("rightOperandType") == "REFERENCE":
                ctx.check_operand_ref(m.get("value"), where)
        if fn == "CREATE_RECORD" and schema is not None:
            missing = sorted(n for n, fd in schema.fields.items()
                             if fd.required and not fd.is_system and fd.data_type not in (FieldType.FORMULA, FieldType.ROLLUP_SUMMARY)
                             and n not in mapped)
            if missing:
                ctx.err(f"{where}: CREATE_RECORD on '{target}' does not set required field(s): {', '.join(missing)}.")
        if fn == "MODIFY_RECORD":
            rid = cfg.get("record_id_expr")
            if not isinstance(rid, str) or not rid.strip():
                ctx.err(f"{where}: MODIFY_RECORD needs record_id_expr (which record to change).")
    elif fn == "FETCH_RECORDS":
        target = cfg.get("target_object")
        if not isinstance(target, str) or not target:
            ctx.err(f"{where}: FETCH_RECORDS needs a target_object.")
            return
        schema = ctx._schema(target, where)
        out = cfg.get("output_variable")
        if not isinstance(out, str) or not VAR_NAME_RE.fullmatch(out):
            ctx.err(f"{where}: FETCH_RECORDS needs a valid output_variable.")
        else:
            ctx.variables.add(out)
        for f in cfg.get("filters") or []:
            if not isinstance(f, dict) or not isinstance(f.get("field"), str):
                ctx.err(f"{where}: every filter needs a 'field'.")
                continue
            if schema is not None and f["field"] not in schema.fields:
                ctx.err(f"{where}: unknown field '{f['field']}' on '{target}'.")
            if f.get("operator", "==") not in FETCH_OPERATORS:
                ctx.err(f"{where}: unsupported filter operator {f.get('operator')!r}.")
            if f.get("rightOperandType") == "REFERENCE":
                ctx.check_operand_ref(f.get("value"), where)
    elif fn in ("SEND_EMAIL", "GENERATE_PDF"):
        if not cfg.get("template_code"):
            ctx.err(f"{where}: {fn} needs a template_code.")
        if fn == "GENERATE_PDF" and cfg.get("output_variable"):
            ctx.variables.add(str(cfg["output_variable"]))


def _validate_steps(ctx: _Ctx, steps: Any, path: str) -> None:
    if not isinstance(steps, list):
        ctx.err(f"steps at {path} must be a list.")
        return
    for i, s in enumerate(steps):
        if not isinstance(s, dict):
            ctx.err(f"step {path}[{i}] must be an object.")
            continue
        _validate_step(ctx, s, f"{path}[{i}]")


def validate_flow_definition(flow_def: Any, schemas: Dict[str, Any], known_functions: Optional[Set[str]]) -> None:
    """Raises ExpressionError listing every structural problem found (not just the first)."""
    flow = _plain(flow_def)
    ctx = _Ctx(flow, schemas, known_functions)

    fid = flow.get("flow_id")
    if not isinstance(fid, str) or not FLOW_ID_RE.fullmatch(fid):
        ctx.err(f"flow_id {fid!r} is invalid: use letters, digits, '_' or '-', starting with a letter (max 64).")
    trig = flow.get("trigger_event")
    if trig in UNSUPPORTED_TRIGGERS:
        ctx.err(f"trigger_event '{trig}' is not supported: the delete pipeline does not run flows.")
    elif trig not in VALID_TRIGGERS:
        ctx.err(f"Unknown trigger_event {trig!r}. Use one of: {', '.join(sorted(VALID_TRIGGERS))}.")
    phase = flow.get("execution_phase", "BEFORE_SAVE")
    if phase not in VALID_PHASES:
        ctx.err(f"Unknown execution_phase {phase!r}. Use one of: {', '.join(sorted(VALID_PHASES))}.")

    seen: Set[str] = set()
    for v in flow.get("variables") or []:
        name = (v or {}).get("name")
        if not isinstance(name, str) or not VAR_NAME_RE.fullmatch(name):
            ctx.err(f"Invalid flow variable name {name!r}.")
            continue
        if name in seen:
            ctx.err(f"Duplicate flow variable '{name}'.")
        seen.add(name)
        if name in _NAMESPACES:
            ctx.err(f"'{name}' is reserved and cannot be a flow variable name.")
        if (v or {}).get("data_type") not in VARIABLE_TYPES:
            ctx.err(f"Flow variable '{name}' has an invalid data_type {(v or {}).get('data_type')!r}.")
        expr = (v or {}).get("expression")
        if isinstance(expr, str):
            for m in re.finditer(r"\b(?:Record|Prior)\.[A-Za-z_][A-Za-z0-9_.]*", expr):
                ctx.check_record_path(m.group(0), f"variable '{name}'")
    ctx.variables |= seen

    def _collect_scratch(nodes: Any) -> None:
        for st in nodes if isinstance(nodes, list) else []:
            if not isinstance(st, dict):
                continue
            for a in ((st.get("config") or {}).get("assignments") or []) if isinstance(st.get("config"), dict) else []:
                f = a.get("field") if isinstance(a, dict) else None
                if isinstance(f, str) and f.startswith("Record.") and "." not in f[7:]:
                    own = schemas.get(ctx.owner)
                    if own is not None and f[7:] not in own.fields and ctx.phase == "AFTER_SAVE":
                        ctx.scratch.add(f[7:])
            for key in ("true_steps", "false_steps", "loop_steps"):
                _collect_scratch(st.get(key))

    steps = flow.get("steps")
    if isinstance(steps, list):
        _collect_scratch(steps)
    if not isinstance(steps, list) or not steps:
        ctx.err("A flow needs at least one step.")
    else:
        _validate_steps(ctx, steps, "steps")

    if ctx.errors:
        shown = ctx.errors[:12]
        more = f" (+{len(ctx.errors) - 12} more)" if len(ctx.errors) > 12 else ""
        raise ExpressionError("Invalid flow: " + " | ".join(shown) + more)
