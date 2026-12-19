# api/ai/registry.py
"""
The single source of truth for AI tools.

Each tool is bound ONCE: schema (what the model sees) + handler (what runs) + access level. The tool lists offered to the
model and the dispatcher are both derived from this table, so they cannot drift apart (they had: a handler that was never
reachable, and a dispatcher that ran any tool the model named regardless of the caller's mode).

``execute_tool`` is the only way a tool call is run. It:
  1. refuses unknown tools,
  2. refuses admin tools unless the request runs in SYSTEM mode - whatever the model was offered,
  3. validates the arguments against the tool's own schema (types, enums, required, nested),
  4. runs the handler and turns every outcome into a JSON-safe result the model can act on.
"""
import dataclasses
import datetime
import enum
import json
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, List, Optional, Union

from api.ai.handlers import AIToolHandlers as H, ToolContext
from api.ai.tools import tools_admin as A, tools_builder as B, tools_data as D, tools_extra as X, tools_read as R
from foundation.expressions.expression_sanitizer import ExpressionError

MAX_RESULT_CHARS = 30_000
SYSTEM = "SYSTEM"


@dataclass(frozen=True)
class ToolSpec:
    name: str
    schema: Union[dict, Callable[[], dict]]          # callable for tools whose schema depends on installed plugins
    handler: Callable[[Dict[str, Any], ToolContext], Awaitable[Dict[str, Any]]]
    admin_only: bool = False

    def definition(self) -> dict:
        return self.schema() if callable(self.schema) else self.schema


def _spec(handler, schema, admin=False) -> ToolSpec:
    fn = schema() if callable(schema) else schema
    return ToolSpec(fn["function"]["name"], schema, handler, admin)


def _build() -> Dict[str, ToolSpec]:
    specs = [
        # -- any user (record-level security is enforced by the services each handler calls)
        _spec(H.list_metadata_objects, R.LIST_METADATA_OBJECTS_TOOL),
        _spec(H.get_object_schema, R.GET_OBJECT_SCHEMA_TOOL),
        _spec(H.execute_data_query, D.EXECUTE_DATA_QUERY_TOOL),
        _spec(H.save_data_records, D.SAVE_DATA_RECORDS_TOOL),
        _spec(H.delete_records, D.DELETE_RECORDS_TOOL),
        _spec(H.share_record, X.SHARE_RECORD_TOOL),
        _spec(H.revoke_record_share, D.REVOKE_RECORD_SHARE_TOOL),
        _spec(H.get_record_history, X.GET_RECORD_HISTORY_TOOL),
        _spec(H.list_record_messages, X.LIST_RECORD_MESSAGES_TOOL),
        _spec(H.post_record_message, X.POST_RECORD_MESSAGE_TOOL),
        _spec(H.list_data_jobs, X.LIST_DATA_JOBS_TOOL),
        _spec(H.get_data_job, X.GET_DATA_JOB_TOOL),
        # -- administrators only
        _spec(H.create_object, A.CREATE_OBJECT_TOOL, True),
        _spec(H.add_field, A.ADD_FIELD_TOOL, True),
        _spec(H.update_field, X.UPDATE_FIELD_TOOL, True),
        _spec(H.delete_field, A.DELETE_FIELD_TOOL, True),
        _spec(H.delete_object, A.DELETE_OBJECT_TOOL, True),
        _spec(H.add_validation_rule, A.ADD_VALIDATION_RULE_TOOL, True),
        _spec(H.update_validation_rule, A.UPDATE_VALIDATION_RULE_TOOL, True),
        _spec(H.delete_validation_rule, X.DELETE_VALIDATION_RULE_TOOL, True),
        _spec(H.create_flow, A.get_create_flow_tool, True),
        _spec(H.get_flow, X.GET_FLOW_TOOL, True),
        _spec(H.set_flow_active, X.SET_FLOW_ACTIVE_TOOL, True),
        _spec(H.delete_flow, X.DELETE_FLOW_TOOL, True),
        _spec(H.update_system_layout, A.UPDATE_SYSTEM_LAYOUT_TOOL, True),
        _spec(H.create_custom_view, A.CREATE_CUSTOM_VIEW_TOOL, True),
        _spec(H.update_object_capabilities, A.UPDATE_OBJECT_CAPABILITIES_TOOL, True),
        _spec(H.update_object_permissions, A.UPDATE_OBJECT_PERMISSIONS_TOOL, True),
        _spec(H.update_field_security, A.UPDATE_FIELD_SECURITY_TOOL, True),
        _spec(H.get_profile, X.GET_PROFILE_TOOL, True),
        _spec(H.create_profile, X.CREATE_PROFILE_TOOL, True),
        _spec(H.delete_profile, A.DELETE_PROFILE_TOOL, True),
        _spec(H.list_users, X.LIST_USERS_TOOL, True),
        _spec(H.create_user, X.CREATE_USER_TOOL, True),
        _spec(H.update_user, X.UPDATE_USER_TOOL, True),
        _spec(H.delete_user, A.DELETE_USER_TOOL, True),
        _spec(H.deploy_module_blueprint, A.DEPLOY_MODULE_BLUEPRINT_TOOL, True),
        _spec(H.start_full_export, X.START_FULL_EXPORT_TOOL, True),
    ]
    return {s.name: s for s in specs}


TOOLS: Dict[str, ToolSpec] = _build()
# The module builder's research tools: read-only, no data and no changes.
BUILDER_RESEARCH_TOOLS = ("list_metadata_objects", "get_object_schema")


def tools_for(mode: str) -> List[dict]:
    """The tool definitions to offer the model for a request running in ``mode`` (rebuilt per call: plugins register late)."""
    return [t.definition() for t in TOOLS.values() if not t.admin_only or mode == SYSTEM]


def user_tools() -> List[dict]:
    return tools_for("USER")


def admin_tools() -> List[dict]:
    return tools_for(SYSTEM)


def builder_tools() -> List[dict]:
    return [TOOLS[n].definition() for n in BUILDER_RESEARCH_TOOLS] + [B.MODULE_BUILDER_TOOL]


# --------------------------------------------------------------------------------------- argument validation
_TYPES = {
    "string": lambda v: isinstance(v, str),
    "boolean": lambda v: isinstance(v, bool),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "array": lambda v: isinstance(v, list),
    "object": lambda v: isinstance(v, dict),
}


def _check(value: Any, schema: Any, path: str, errors: List[str]) -> None:
    if not isinstance(schema, dict) or "$ref" in schema:      # untyped ({}) or a reference we do not resolve: accept
        return
    t = schema.get("type")
    if t in _TYPES and not _TYPES[t](value):
        errors.append(f"{path or 'arguments'} must be {'an' if t in ('array', 'object', 'integer') else 'a'} {t}")
        return
    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{path} must be one of {', '.join(map(str, schema['enum']))} (got {value!r})")
        return
    if t == "object":
        for req in schema.get("required", []):
            if req not in value:
                errors.append(f"{(path + '.') if path else ''}{req} is required")
        for key, sub in (schema.get("properties") or {}).items():
            if key in value:
                _check(value[key], sub, f"{(path + '.') if path else ''}{key}", errors)
    elif t == "array" and "items" in schema:
        for i, item in enumerate(value[:200]):
            _check(item, schema["items"], f"{path}[{i}]", errors)


def validate_args(schema: dict, args: Any) -> Optional[str]:
    """None if valid, else one readable sentence listing what is wrong (so the model can correct itself)."""
    errors: List[str] = []
    params = schema["function"]["parameters"]
    if not isinstance(args, dict):
        return "The arguments must be a JSON object."
    _check(args, params, "", errors)
    return "; ".join(errors[:6]) + (f" (+{len(errors) - 6} more)" if len(errors) > 6 else "") if errors else None


# -------------------------------------------------------------------------------------------- serialisation
def _json_default(o: Any) -> Any:
    if dataclasses.is_dataclass(o) and not isinstance(o, type):
        return dataclasses.asdict(o)
    if isinstance(o, enum.Enum):
        return o.value
    if isinstance(o, (datetime.datetime, datetime.date)):
        return o.isoformat()
    if isinstance(o, (set, frozenset, tuple)):
        return list(o)
    return str(o)


def to_json_text(result: Any) -> str:
    """JSON text for the model; never raises, never unbounded."""
    text = json.dumps(result, default=_json_default)
    if len(text) > MAX_RESULT_CHARS:
        return json.dumps({"error": f"The result was too large to show ({len(text)} characters). Ask for less: fewer fields, tighter filters."})
    return text


# ---------------------------------------------------------------------------------------------- dispatcher
async def execute_tool(name: str, args: Any, ctx: ToolContext, *, allowed: Optional[List[str]] = None) -> Dict[str, Any]:
    """Runs one tool call and ALWAYS returns a dict the model can read (an ``error`` key on any failure)."""
    spec = TOOLS.get(name)
    if spec is None or (allowed is not None and name not in allowed):
        return {"error": f"Unknown tool '{name}'."}
    if spec.admin_only and ctx.mode != SYSTEM:
        return {"error": f"Tool '{name}' is not available to you: it needs administrator access."}
    problem = validate_args(spec.definition(), args)
    if problem:
        return {"error": f"Invalid arguments for '{name}': {problem}."}
    try:
        result = await spec.handler(args, ctx)
    except PermissionError as exc:
        return {"error": f"Permission denied: {exc}"}
    except KeyError as exc:                                        # a missing value inside the handler: a defect, not a refusal
        return {"error": "The action failed.", "details": f"Missing value {exc}"}
    except (LookupError, ValueError, ExpressionError) as exc:      # refused or invalid: the message is meant to be read
        return {"error": str(exc) or exc.__class__.__name__}
    except Exception as exc:                                       # unexpected: do not crash the conversation
        return {"error": "The action failed.", "details": f"{exc.__class__.__name__}: {str(exc)[:300]}"}
    return json.loads(to_json_text(result))
