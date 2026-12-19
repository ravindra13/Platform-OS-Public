# api/ai/router.py
import json
import logging
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel

from api.ai.handlers import ToolContext
from api.ai.prompt_manager import PromptManager
from api.ai.registry import BUILDER_RESEARCH_TOOLS, builder_tools, execute_tool, tools_for, to_json_text
from api.dependencies import require_system_caller, services

log = logging.getLogger("ai")
router = APIRouter(prefix="/api/ai", tags=["AI Orchestrator"])

MAX_ITERATIONS = 32            # model round-trips per request
MAX_TOOL_CALLS = 64            # tool executions per request (one round-trip may ask for several)
MAX_HISTORY_MESSAGES = 40
MAX_MESSAGE_CHARS = 8000


class AIPromptRequest(BaseModel):
    prompt: str
    history: Optional[List[Dict[str, Any]]] = []
    current_manifest: Optional[Dict[str, Any]] = None
    current_context: Optional[Dict[str, Any]] = None


def clean_history(history: Optional[List[Dict[str, Any]]]) -> List[Dict[str, str]]:
    """
    The client may only contribute what a user and the assistant actually said. Anything else - a ``system`` message
    that overrides the rules, or a forged ``tool`` result that makes the model believe an action happened - is dropped.
    """
    out: List[Dict[str, str]] = []
    for m in (history or [])[-MAX_HISTORY_MESSAGES:]:
        if isinstance(m, dict) and m.get("role") in ("user", "assistant") and isinstance(m.get("content"), str):
            out.append({"role": m["role"], "content": m["content"][:MAX_MESSAGE_CHARS]})
    return out


async def _chat(messages: List[Any], tools: List[dict]):
    """One model round-trip. A provider failure is a clear 502, not an unexplained 500."""
    try:
        return await services.llm_engine.chat(messages=messages, tools=tools)
    except HTTPException:
        raise
    except Exception as exc:
        log.warning("LLM call failed: %s", exc)
        raise HTTPException(status_code=502, detail=f"The AI service is unavailable right now ({exc.__class__.__name__}). Please try again.")


def _parse_args(raw: Any) -> Any:
    """Tool arguments from the model: a bad JSON string becomes an error the model can see, not a crashed request."""
    if isinstance(raw, dict):
        return raw
    try:
        return json.loads(raw or "{}")
    except (TypeError, ValueError):
        return None


@router.post("/prompt")
async def process_ai_prompt(
    payload: AIPromptRequest,
    x_tenant_id: str = Header(...),
    x_user_id: str = Header(...),
    x_execution_mode: str = Header("USER")
):
    # 1. Prepare secure request context. The mode used from here on is the one the request manager granted.
    req_context, _ = await services.req_manager.prepare_request(
        x_tenant_id, x_user_id, [], initial_mode=x_execution_mode
    )
    mode = req_context.mode
    ctx = ToolContext(req_context=req_context, services=services)

    # 2. Persona and tools follow the mode. (The dispatcher enforces it too: offering is not authorising.)
    if mode == 'SYSTEM':
        system_instruction = PromptManager.load_admin_prompt()
    else:
        system_instruction = (
            "You are a helpful Data Assistant. You help users query and update records, see a record's history and "
            "conversation, and share records. "
            "You CANNOT modify the database schema. If a user asks to add a field or object, "
            "politely decline and state you only manage data."
        )
    active_tools = tools_for(mode)

    # --- CONTEXT INJECTION ---
    if payload.current_context:
        system_instruction += (
            f"\n\nCURRENT UI CONTEXT:\n"
            f"The user is currently viewing the following area of the application: {json.dumps(payload.current_context)}.\n"
            f"If the user says 'this object', 'this record', or 'this page', refer strictly to this context."
        )

    # --- DATE AWARENESS: the model does not know today's date unless we tell it ---
    IST = timezone(timedelta(hours=5, minutes=30))   # India has no daylight saving, so a fixed offset is exact
    now = datetime.now(IST)
    system_instruction += (
        f"\n\nCURRENT DATE AND TIME:\n"
        f"Today is {now.strftime('%A, %d %B %Y')} ({now.strftime('%Y-%m-%d')}), "
        f"{now.strftime('%H:%M')} India Standard Time. "
        f"Work out words like 'today', 'tomorrow' and 'next Friday' from this date. "
        f"If a date is given without a year, use the nearest upcoming occurrence, never a past year. "
        f"Always store dates as YYYY-MM-DD."
    )

    messages: List[Any] = [{"role": "system", "content": system_instruction}]
    messages.extend(clean_history(payload.history))
    messages.append({"role": "user", "content": payload.prompt})

    tool_calls_used = 0
    for _ in range(MAX_ITERATIONS):
        response_message = await _chat(messages, active_tools)

        if not response_message.tool_calls:
            return {"status": "Success", "type": "text_response", "answer": response_message.content}

        messages.append(response_message)

        for tool_call in response_message.tool_calls:
            func_name = tool_call.function.name
            tool_calls_used += 1
            if tool_calls_used > MAX_TOOL_CALLS:
                result: Dict[str, Any] = {"error": f"Too many actions in one request (limit {MAX_TOOL_CALLS}). Stop and summarise what is done."}
            else:
                args = _parse_args(tool_call.function.arguments)
                if args is None:
                    result = {"error": "The tool arguments were not valid JSON. Call the tool again with a JSON object."}
                else:
                    result = await execute_tool(func_name, args, ctx)

            messages.append({
                "role": "tool",
                "tool_call_id": tool_call.id,
                "name": func_name,
                "content": to_json_text(result)
            })

    raise HTTPException(status_code=500, detail=f"The assistant did not finish within {MAX_ITERATIONS} steps. Try a smaller request.")


@router.post("/build-module")
async def generate_module_preview(
    payload: AIPromptRequest,
    x_tenant_id: str = Header(...),
    x_user_id: str = Header(...),
    _: None = Depends(require_system_caller)
):
    # 1. Establish context (requires Admin rights implicitly for this tool)
    req_context, _ = await services.req_manager.prepare_request(
        x_tenant_id, x_user_id, [], initial_mode="SYSTEM"
    )
    ctx = ToolContext(req_context=req_context, services=services)

    system_instruction = PromptManager.load_builder_prompt()

    # --- LIGHTWEIGHT SCHEMA MAP WITH TYPES: stops the model recreating objects that already exist ---
    schema_map: Dict[str, Dict[str, str]] = {}
    for schema in await services.meta_repo.get_all_schemas():
        blueprint = await services.schema_engine.get_object_blueprint(schema.object_name)
        schema_map[schema.object_name] = {
            f_name: (f_def.data_type.value if hasattr(f_def.data_type, 'value') else str(f_def.data_type))
            for f_name, f_def in blueprint.fields.items()
        } if blueprint and hasattr(blueprint, 'fields') else {}

    system_instruction += (
        f"\n\nCRITICAL CONTEXT - EXISTING DATABASE SCHEMA:\n"
        f"Here is the current database schema mapped as ObjectName: [FieldNames].\n"
        f"{json.dumps(schema_map)}\n"
        f"DO NOT recreate these objects. If the user asks to link to or modify an existing concept, "
        f"reference these exact names and fields."
    )

    # STATE INJECTION: if refining an existing draft, feed it to the AI
    if payload.current_manifest:
        system_instruction += (
            "\n\nIMPORTANT: The user is asking to modify an existing draft. "
            "Do not start from scratch. Apply the requested changes to the following manifest "
            "and return the updated complete version via the generate_module_blueprint tool:\n"
            f"{json.dumps(payload.current_manifest)}"
        )

    messages: List[Any] = [
        {"role": "system", "content": system_instruction},
        {"role": "user", "content": payload.prompt}
    ]
    tools = builder_tools()

    for _ in range(MAX_ITERATIONS):
        response_message = await _chat(messages, tools)

        if not response_message.tool_calls:
            return {"status": "Error", "message": "AI failed to generate a module blueprint.", "response": response_message.content}

        messages.append(response_message)
        for tool_call in response_message.tool_calls:
            func_name = tool_call.function.name
            args = _parse_args(tool_call.function.arguments)

            # INTERCEPT THE TERMINATING TOOL CALL: never executed, handed to the frontend for staging/preview
            if func_name == "generate_module_blueprint" and isinstance(args, dict):
                return {"status": "Preview", "type": "module_preview", "manifest": args}

            if args is None:
                result: Dict[str, Any] = {"error": "The tool arguments were not valid JSON."}
            else:
                # research tools only: the builder cannot read data or change anything
                result = await execute_tool(func_name, args, ctx, allowed=list(BUILDER_RESEARCH_TOOLS))
            messages.append({"role": "tool", "tool_call_id": tool_call.id, "name": func_name, "content": to_json_text(result)})

    raise HTTPException(status_code=500, detail=f"The module builder did not finish within {MAX_ITERATIONS} steps.")
