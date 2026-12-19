"""
SQL generation for the JSONB ``erp_records`` table.

SECURITY: nothing that originates from a client (tenant id, object name, field
names, operators, filter values) is ever interpolated into SQL text.  Values and
identifiers-as-data are bound as query parameters, and operators are mapped
through a whitelist.  This matters for tenant isolation: the tenant predicate is
part of the same statement as the user's filters, so an injectable filter can
widen the query past the tenant boundary.
"""
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, List, Union

from foundation.core.query_types import AbstractQuery, QueryFilter, LogicalFilter

# client-facing operator -> SQL operator
_OPERATORS = {
    "=": "=", "==": "=",
    "!=": "<>", "<>": "<>",
    ">": ">", "<": "<", ">=": ">=", "<=": "<=",
    "IN": "IN", "LIKE": "LIKE", "ILIKE": "ILIKE",
}
_ORDERING_OPS = {">", "<", ">=", "<="}
_LOGICAL_OPERATORS = {"AND", "OR"}


class ParamBag:
    """Collects positional parameters and hands back their ``$n`` placeholders."""

    def __init__(self, initial: List[Any] = None):
        self.values: List[Any] = list(initial or [])

    def add(self, value: Any) -> int:
        self.values.append(value)
        return len(self.values)


def build_predicate(field_name: Any, operator: str, value: Any, params: ParamBag, strict: bool = True) -> str:
    """
    Builds one parameterized predicate against ``payload`` and appends its
    parameters to ``params``.  ``strict=False`` keeps the legacy behaviour of
    falling back to ``=`` for an unknown operator (used by the flow engine).
    """
    op_key = str(operator or "=").strip().upper()
    sql_op = _OPERATORS.get(op_key)
    if sql_op is None:
        if strict:
            raise ValueError(f"Unsupported filter operator: {operator!r}")
        sql_op = "="

    f = params.add(str(field_name))
    path_text = f"(payload ->> ${f}::text)"
    path_json = f"(payload -> ${f}::text)"

    if sql_op == "IN":
        if not isinstance(value, (list, tuple, set, frozenset)):
            raise ValueError("The IN operator requires a list of values.")
        if not value:
            return "FALSE"  # e.g. a user with no shared records
        v = params.add([str(x) for x in value])
        return f"{path_text} = ANY(${v}::text[])"

    if value is None:
        if sql_op == "=":
            return f"{path_text} IS NULL"
        if sql_op == "<>":
            return f"{path_text} IS NOT NULL"
        raise ValueError(f"Operator {operator!r} cannot be used with a null value.")

    if sql_op in ("LIKE", "ILIKE"):
        v = params.add(str(value))
        return f"{path_text} {sql_op} ${v}::text"

    if isinstance(value, bool):
        if sql_op not in ("=", "<>"):
            raise ValueError(f"Operator {operator!r} cannot be used with a boolean value.")
        v = params.add(value)
        return f"{path_json} {sql_op} to_jsonb(${v}::boolean)"

    if isinstance(value, (int, float, Decimal)):
        v = params.add(Decimal(str(value)))
        if sql_op in _ORDERING_OPS:
            # Only compare JSON numbers; anything else yields NULL (no match)
            return (
                f"(CASE WHEN jsonb_typeof({path_json}) = 'number' "
                f"THEN {path_text}::numeric END) {sql_op} ${v}::numeric"
            )
        return f"{path_json} {sql_op} to_jsonb(${v}::numeric)"

    if isinstance(value, str):
        v = params.add(value)
        return f"{path_text} {sql_op} ${v}::text"

    raise ValueError(f"Unsupported filter value type: {type(value).__name__}")


@dataclass
class CompiledQuery:
    sql: str
    params: List[Any] = field(default_factory=list)


class PostgresJsonbCompiler:
    """Compiles an AbstractQuery into a parameterized query on ``erp_records``."""

    def compile(self, query: AbstractQuery, tenant_id: str) -> CompiledQuery:
        params = ParamBag()
        t = params.add(tenant_id)
        o = params.add(query.object_name)

        # 1. Projection pushdown: build a strict JSONB object inside the database
        if query.fields:
            build_args = []
            for f in query.fields:
                p = params.add(str(f))
                build_args.append(f"${p}::text")
                build_args.append(f"payload -> ${p}::text")
            select_sql = f"jsonb_build_object({', '.join(build_args)}) AS payload"
        else:
            select_sql = "payload"

        # 2. Tenant isolation + object scoping
        sql = (
            f"SELECT {select_sql} FROM erp_records "
            f"WHERE tenant_id = ${t}::text AND object_name = ${o}::text"
        )

        # 3. User/security filters, each wrapped so it can never escape its own parentheses
        for f in query.filters:
            compiled = self._compile_condition(f, params)
            if compiled:
                sql += f" AND ({compiled})"

        if query.limit:
            sql += f" LIMIT {max(0, int(query.limit))}"

        return CompiledQuery(sql=sql, params=params.values)

    def _compile_condition(self, condition: Union[QueryFilter, LogicalFilter], params: ParamBag) -> str:
        if isinstance(condition, LogicalFilter):
            logic = str(condition.operator).upper()
            if logic not in _LOGICAL_OPERATORS:
                raise ValueError(f"Unsupported logical operator: {condition.operator!r}")
            inner = [self._compile_condition(c, params) for c in condition.conditions]
            inner = [s for s in inner if s]
            if not inner:
                return ""
            return "(" + f" {logic} ".join(f"({s})" for s in inner) + ")"

        return build_predicate(condition.field, condition.operator, condition.value, params, strict=True)
