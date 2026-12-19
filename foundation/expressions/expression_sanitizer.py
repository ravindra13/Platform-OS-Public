# foundation/expressions/expression_sanitizer.py
"""
Single gatekeeper for every expression the platform stores or evaluates
(formula fields, validation rules, lookup/rollup filters, flow conditions).

Why this exists
---------------
The evaluator is a whitelisted AST walker (good: no dynamic code execution), but it used to be
*silently permissive*: any node type it did not know returned ``None`` instead of
failing.  So ``Amount < -5`` evaluated as ``Amount < None`` -> False (a validation
rule that never fires), ``Quantity if x else 0`` returned ``None``, and a typo'd
function arity returned ``None``.  Nothing told the author.

This module:
  * parses with a strict grammar whitelist and rejects everything else loudly,
  * enforces size / depth / literal limits (DoS and JSONB-poison protection),
  * rejects control characters, dunder identifiers and non-boolean rule roots,
  * returns a NORMALISED expression (``ast.unparse``) that is the only thing the
    platform stores, and proves it round-trips to the exact tree that was validated.

The evaluator calls ``sanitize_expression`` too, so even metadata that predates
this module cannot execute anything the grammar does not allow.
"""
import ast
import math
import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Callable, FrozenSet, Optional

# ---- limits ---------------------------------------------------------------
MAX_EXPRESSION_LENGTH = 1000
MAX_NODES = 150
MAX_DEPTH = 24
MAX_STRING_LITERAL = 200
MAX_PATH_SEGMENTS = 6
MAX_SAFE_NUMBER = 9_007_199_254_740_991      # 2**53 - 1, the largest integer JS clients can hold

# name -> (min_args, max_args).  Must stay in sync with ExpressionEvaluator.BUILTIN_FUNCTIONS
# (tests/test_expression_sanitizer.py asserts this).
FUNCTION_ARITY = {
    "UPPER": (1, 1),
    "LOWER": (1, 1),
    "CONTAINS": (2, 2),
    "BEGINS_WITH": (2, 2),
    "IF": (3, 3),
    "NOW": (0, 0),
    "TODAY": (0, 0),
    "IS_NULL": (1, 1),
}
BOOLEAN_FUNCTIONS = frozenset({"CONTAINS", "BEGINS_WITH", "IS_NULL"})

_ALLOWED_BINOPS = (ast.Add, ast.Sub, ast.Mult, ast.Div)
_ALLOWED_CMPOPS = (ast.Eq, ast.NotEq, ast.Gt, ast.Lt, ast.GtE, ast.LtE)
_ALLOWED_BOOLOPS = (ast.And, ast.Or)
_ALLOWED_UNARYOPS = (ast.Not, ast.USub, ast.UAdd)

_IDENT_RE = re.compile(r"^(?!__)[A-Za-z_][A-Za-z0-9_]*$")
# Control characters (code points 0-31 and 127), built from code points so this file holds no raw escapes.
CONTROL_RE = re.compile("[" + chr(0) + "-" + chr(31) + chr(127) + "]")
_CONTROL_RE = CONTROL_RE
_HTML_TAG_RE = re.compile(chr(60) + r"\s*[A-Za-z/!?]")


class ExpressionError(ValueError):
    """Raised when an expression (or a piece of rule metadata) is not acceptable."""


@dataclass(frozen=True, eq=False)
class SanitizedExpression:
    original: str
    normalized: str                      # the ONLY form that should be stored
    identifiers: FrozenSet[str]          # field references, e.g. {'Subtotal', 'Customer.Email'}
    functions: FrozenSet[str]
    tree: ast.Expression                 # the validated tree (read-only)
    boolean_shaped: bool                 # statically known to yield True/False

    @property
    def root(self) -> ast.AST:
        return self.tree.body


# ---- public API -----------------------------------------------------------
def sanitize_expression(expr: Any, *, kind: str = "expression") -> SanitizedExpression:
    """Validate and normalise ``expr``.  Raises ExpressionError with a human-readable reason."""
    if not isinstance(expr, str):
        raise ExpressionError(f"{kind} must be text, got {type(expr).__name__}.")
    return _sanitize_cached(expr, kind)


def require_boolean(s: SanitizedExpression, type_of: Optional[Callable[[str], Any]] = None, *, kind: str = "validation rule") -> None:
    """A validation rule's condition must evaluate to True/False, not to text or a number.

    ``type_of`` optionally maps a field path to its FieldType name so that a bare
    BOOLEAN field (``IsBlocked``) is accepted as a condition.
    """
    if s.boolean_shaped:
        return
    root = s.root
    if type_of and isinstance(root, (ast.Name, ast.Attribute)):
        path = _path(root)
        t = type_of(path)
        if getattr(t, "name", t) == "BOOLEAN":
            return
    raise ExpressionError(
        f"{kind} condition '{s.normalized}' does not evaluate to true/false. "
        "Use a comparison, e.g. \"Amount > 0\", or a BOOLEAN field."
    )


def sanitize_message(text: Any, *, what: str = "message", max_len: int = 300) -> str:
    """User-facing text (validation error messages): trimmed, single-line, tag-free."""
    if not isinstance(text, str):
        raise ExpressionError(f"{what} must be text.")
    cleaned = " ".join(text.split())
    if not cleaned:
        raise ExpressionError(f"{what} must not be empty.")
    if len(cleaned) > max_len:
        raise ExpressionError(f"{what} is too long ({len(cleaned)} > {max_len} characters).")
    if _CONTROL_RE.search(cleaned):
        raise ExpressionError(f"{what} contains control characters.")
    if _HTML_TAG_RE.search(cleaned):
        raise ExpressionError(f"{what} must not contain HTML tags.")
    try:
        cleaned.encode("utf-8")
    except UnicodeEncodeError:
        raise ExpressionError(f"{what} contains invalid unicode.")
    return cleaned


def sanitize_identifier(name: Any, *, what: str, pattern: "re.Pattern") -> str:
    if not isinstance(name, str) or not pattern.fullmatch(name):
        raise ExpressionError(f"Invalid {what} {name!r}: use letters, digits and underscores, starting with a letter.")
    return name


# ---- implementation -------------------------------------------------------
@lru_cache(maxsize=4096)
def _sanitize_cached(expr: str, kind: str) -> SanitizedExpression:
    text = expr.strip()
    if not text:
        raise ExpressionError(f"{kind} is empty.")
    if len(text) > MAX_EXPRESSION_LENGTH:
        raise ExpressionError(f"{kind} is too long ({len(text)} > {MAX_EXPRESSION_LENGTH} characters).")
    if _CONTROL_RE.search(text):
        raise ExpressionError(f"{kind} contains control characters or line breaks.")
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        raise ExpressionError(f"{kind} contains invalid unicode.")

    try:
        tree = ast.parse(text, mode="eval")
    except (SyntaxError, ValueError, RecursionError, MemoryError) as exc:
        raise ExpressionError(f"{kind} '{text[:80]}' is not valid: {getattr(exc, 'msg', exc)}.")

    v = _Validator(kind)
    v.visit(tree.body, 1)

    normalized = ast.unparse(tree)
    # Defence in depth: the text we will store must parse back to EXACTLY the tree we validated.
    if ast.dump(ast.parse(normalized, mode="eval")) != ast.dump(tree):
        raise ExpressionError(f"{kind} could not be normalised safely.")

    return SanitizedExpression(
        original=expr,
        normalized=normalized,
        identifiers=frozenset(v.identifiers),
        functions=frozenset(v.functions),
        tree=tree,
        boolean_shaped=_is_boolean_node(tree.body),
    )


def _path(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f"{_path(node.value)}.{node.attr}"
    return ""


def _is_boolean_node(node: ast.AST) -> bool:
    if isinstance(node, (ast.Compare, ast.BoolOp)):
        return True
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        return True
    if isinstance(node, ast.Constant) and isinstance(node.value, bool):
        return True
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        name = node.func.id.upper()
        if name in BOOLEAN_FUNCTIONS:
            return True
        if name == "IF" and len(node.args) == 3:
            return _is_boolean_node(node.args[1]) and _is_boolean_node(node.args[2])
    return False


class _Validator:
    def __init__(self, kind: str):
        self.kind = kind
        self.nodes = 0
        self.identifiers = set()
        self.functions = set()

    def _fail(self, msg: str):
        raise ExpressionError(f"{self.kind}: {msg}")

    def _ident(self, name: str):
        if not _IDENT_RE.fullmatch(name):
            self._fail(f"'{name}' is not a valid field name (names cannot start with '__').")

    def visit(self, node: ast.AST, depth: int) -> None:
        self.nodes += 1
        if self.nodes > MAX_NODES:
            self._fail(f"too complex (more than {MAX_NODES} elements).")
        if depth > MAX_DEPTH:
            self._fail(f"nested too deeply (more than {MAX_DEPTH} levels).")

        if isinstance(node, ast.Constant):
            self._constant(node)

        elif isinstance(node, ast.Name):
            self._ident(node.id)
            self.identifiers.add(node.id)

        elif isinstance(node, ast.Attribute):
            parts, cur = [], node
            while isinstance(cur, ast.Attribute):
                parts.append(cur.attr)
                cur = cur.value
            if not isinstance(cur, ast.Name):
                self._fail("a dotted field path must start with a field name (e.g. Customer.Email).")
            parts.append(cur.id)
            if len(parts) > MAX_PATH_SEGMENTS:
                self._fail(f"field path is too long (more than {MAX_PATH_SEGMENTS} levels).")
            for p in parts:
                self._ident(p)
            self.identifiers.add(".".join(reversed(parts)))
            self.nodes += len(parts)

        elif isinstance(node, ast.BinOp):
            if not isinstance(node.op, _ALLOWED_BINOPS):
                self._fail(f"operator '{type(node.op).__name__}' is not supported (use + - * /).")
            if isinstance(node.op, ast.Mult) and any(
                isinstance(s, ast.Constant) and isinstance(s.value, str) for s in (node.left, node.right)
            ):
                self._fail("text cannot be multiplied.")
            self.visit(node.left, depth + 1)
            self.visit(node.right, depth + 1)

        elif isinstance(node, ast.UnaryOp):
            if not isinstance(node.op, _ALLOWED_UNARYOPS):
                self._fail(f"operator '{type(node.op).__name__}' is not supported.")
            self.visit(node.operand, depth + 1)

        elif isinstance(node, ast.BoolOp):
            if not isinstance(node.op, _ALLOWED_BOOLOPS):
                self._fail("only 'and' / 'or' are supported.")
            for v in node.values:
                self.visit(v, depth + 1)

        elif isinstance(node, ast.Compare):
            for op in node.ops:
                if not isinstance(op, _ALLOWED_CMPOPS):
                    self._fail(f"comparison '{type(op).__name__}' is not supported (use == != > < >= <=).")
            self.visit(node.left, depth + 1)
            for c in node.comparators:
                self.visit(c, depth + 1)

        elif isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name):
                self._fail("only built-in functions can be called.")
            name = node.func.id.upper()
            if name not in FUNCTION_ARITY:
                self._fail(f"unknown function '{node.func.id}'. Available: {', '.join(sorted(FUNCTION_ARITY))}.")
            if node.keywords or any(isinstance(a, ast.Starred) for a in node.args):
                self._fail(f"{name}() does not accept named or starred arguments.")
            lo, hi = FUNCTION_ARITY[name]
            if not lo <= len(node.args) <= hi:
                want = str(lo) if lo == hi else f"{lo}-{hi}"
                self._fail(f"{name}() takes {want} argument(s), got {len(node.args)}.")
            node.func.id = name                      # normalise case: if(...) -> IF(...)
            self.functions.add(name)
            for a in node.args:
                self.visit(a, depth + 1)

        elif isinstance(node, ast.IfExp):
            self._fail("'a if cond else b' is not supported; use IF(cond, a, b).")

        else:
            self._fail(f"'{type(node).__name__}' syntax is not supported.")

    def _constant(self, node: ast.Constant) -> None:
        v = node.value
        if v is None or isinstance(v, bool):
            return
        if isinstance(v, str):
            if len(v) > MAX_STRING_LITERAL:
                self._fail(f"text literal is too long (more than {MAX_STRING_LITERAL} characters).")
            if _CONTROL_RE.search(v):
                self._fail("text literal contains control characters.")
            return
        if isinstance(v, (int, float)) and not isinstance(v, complex):
            if isinstance(v, float) and not math.isfinite(v):
                self._fail("numbers must be finite.")
            if abs(v) > MAX_SAFE_NUMBER:
                self._fail(f"number {v!r} is too large (limit {MAX_SAFE_NUMBER}).")
            return
        self._fail(f"literal of type '{type(v).__name__}' is not supported.")
