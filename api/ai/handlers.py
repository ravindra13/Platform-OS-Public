# api/ai/handlers.py
"""
The code each AI tool runs. Every handler has the same shape, ``async def handler(args, ctx) -> dict``, so the registry
(api/ai/registry.py) can bind schema + handler + access level in one place. Handlers raise for a refused or failed action
(ValueError / LookupError / PermissionError); the registry turns that into a clear error result for the model.

Rules these handlers follow:
* the AI path must obey the same rules as the REST path (shared services, not private copies of the logic);
* nothing is reported as done unless it was done (results are read back or checked);
* partial changes are never silent: omitted flags keep their value, partial builds say what is missing.
"""
import dataclasses
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from foundation.core.query_types import AbstractQuery, QueryFilter
from foundation.flow.flow_parser import FlowParser
from foundation.core.schema_types import (
    FieldDefinition, FieldType, ValidationRuleDefinition, FlowDefinition, PicklistConfig, ReferenceConfig,
    RelationshipType, DeletionBehavior, FormulaConfig, RollupConfig, RollupOperation,
)

HISTORY_LIMIT = 50
MESSAGE_LIMIT = 50


@dataclass
class ToolContext:
    """What a handler may use: the caller's request context and the service container."""
    req_context: Any
    services: Any

    @property
    def mode(self) -> str:
        return self.req_context.mode

    @property
    def user_id(self) -> str:
        return self.req_context.user.user_id

    @property
    def tenant_id(self) -> str:
        return self.req_context.user.tenant_id


def _cfg(config: Any, key: str, default=None):
    if config is None:
        return default
    return config.get(key, default) if isinstance(config, dict) else getattr(config, key, default)


def _val(x: Any) -> Any:
    return getattr(x, "value", x)


def _enum(cls, raw: Any, what: str):
    try:
        return cls[str(raw).upper()]
    except KeyError:
        raise ValueError(f"Invalid {what} {raw!r}. Use one of: {', '.join(m.name for m in cls)}.")


def _plain(node: Any) -> Any:
    if dataclasses.is_dataclass(node) and not isinstance(node, type):
        return {f.name: _plain(getattr(node, f.name)) for f in dataclasses.fields(node)}
    if isinstance(node, dict):
        return {k: _plain(v) for k, v in node.items()}
    if isinstance(node, (list, tuple)):
        return [_plain(v) for v in node]
    return _val(node)


class AIToolHandlers:

    # ================================================================================ read: metadata
    @staticmethod
    async def list_metadata_objects(args: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
        s = ctx.services
        accessible = []
        for schema in await s.meta_repo.get_all_schemas():
            if ctx.mode == "SYSTEM" or await s.security_core.has_object_access(ctx.user_id, schema.object_name, "READ"):
                accessible.append({"object_name": schema.object_name, "label": schema.label})
        return {"objects": accessible}

    @staticmethod
    async def get_object_schema(args: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
        """Everything the assistant needs to work with an object correctly: field types AND their configuration."""
        s = ctx.services
        name = args["object_name"]
        blueprint = await s.schema_engine.get_object_blueprint(name)
        # Same answer for "does not exist" and "not yours": do not reveal objects the user cannot see.
        if not blueprint or (ctx.mode != "SYSTEM" and not await s.security_core.has_object_access(ctx.user_id, name, "READ")):
            return {"error": f"Object '{name}' was not found, or you do not have access to it."}

        fields, system_fields = [], []
        for fname, fd in blueprint.fields.items():
            if fd.is_system:
                system_fields.append(fname)
                continue
            if ctx.mode != "SYSTEM" and not await s.security_core.has_field_access(ctx.user_id, name, fname, "READ"):
                continue
            entry: Dict[str, Any] = {"field_name": fname, "data_type": _val(fd.data_type), "required": fd.required}
            c, t = fd.config, fd.data_type
            if t == FieldType.PICKLIST:
                entry["allowed_values"] = list(_cfg(c, "allowed_values", []) or [])
            elif t == FieldType.FORMULA:
                entry["expression"] = _cfg(c, "expression")
                entry["return_type"] = _cfg(c, "return_type")
                if _cfg(c, "decimals") is not None:
                    entry["decimals"] = _cfg(c, "decimals")
            elif t in (FieldType.CURRENCY, FieldType.NUMBER, FieldType.PERCENT):
                from foundation.core import money
                limit = money.field_decimals(t.name, c)
                if limit is not None:
                    entry["decimals"] = limit
                if _cfg(c, "currency_code"):
                    entry["currency_code"] = _cfg(c, "currency_code")
            elif t == FieldType.REFERENCE:
                entry.update(target_object=_cfg(c, "target_object"), relationship_type=_val(_cfg(c, "relationship_type")),
                             deletion_behavior=_val(_cfg(c, "deletion_behavior")), filter_expression=_cfg(c, "filter_expression"))
            elif t == FieldType.ROLLUP_SUMMARY:
                entry.update(child_object=_cfg(c, "child_object"), relationship_field=_cfg(c, "relationship_field"),
                             operation=_val(_cfg(c, "operation")), target_field=_cfg(c, "target_field"),
                             filter_expression=_cfg(c, "filter_expression"))
            fields.append(entry)

        out: Dict[str, Any] = {
            "object_name": name, "label": blueprint.label, "fields": fields,
            "system_fields": system_fields,
            "note": "system_fields are maintained by the platform: never set them. Formula and roll-up values are calculated: never set them either.",
            "validation_rules": [{"rule_id": r.rule_id, "error_condition_expr": r.error_condition_expr, "error_message": r.error_message}
                                 for r in getattr(blueprint, "validation_rules", [])],
            "capabilities": getattr(blueprint, "capabilities", []),
            "view_mappings": getattr(blueprint, "view_mappings", {}),
        }
        if ctx.mode == "SYSTEM":      # automation logic is for administrators
            out["flows"] = [{"flow_id": f.flow_id, "trigger_event": f.trigger_event, "execution_phase": f.execution_phase,
                             "active": f.active, "step_count": len(f.steps or [])} for f in getattr(blueprint, "flows", [])]
            out["flows_note"] = "Use get_flow to read a flow's steps."
        return out

    # ===================================================================================== data
    @staticmethod
    async def execute_data_query(args: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
        filters = [QueryFilter(field=f["field"], operator=f["operator"], value=f["value"]) for f in args.get("filters", []) or []]
        query = AbstractQuery(object_name=args["object_name"], fields=args["fields"], filters=filters)
        result = await ctx.services.query_pipeline.execute_query(query, ctx.req_context)
        records = result.records
        limit = getattr(query, "limit", None) or 100
        out: Dict[str, Any] = {"records": records, "count": len(records), "truncated": len(records) >= limit}
        if out["truncated"]:
            out["note"] = f"Only the first {limit} records are returned; narrow the filters to see others."
        return out

    @staticmethod
    async def save_data_records(args: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
        results = await ctx.services.action_pipeline.execute_save(
            args["object_name"], args["records"], ctx.req_context, allow_partial_success=True)
        formatted = [{"success": r.success, "record_id": r.record_id, "errors": r.errors} for r in results]
        return {"transaction_id": ctx.req_context.transaction_id, "saved": sum(1 for r in formatted if r["success"]),
                "failed": sum(1 for r in formatted if not r["success"]), "results": formatted}

    @staticmethod
    async def delete_records(args: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
        results = await ctx.services.action_pipeline.execute_delete(
            object_name=args["object_name"], record_ids=args["record_ids"], context=ctx.req_context)
        formatted = [{"record_id": r.record_id, "success": r.success, "errors": r.errors} for r in results]
        deleted = sum(1 for r in formatted if r["success"])
        status = "Success" if deleted == len(formatted) else ("PartialSuccess" if deleted else "Error")
        return {"status": status, "deleted": deleted, "failed": len(formatted) - deleted, "results": formatted}

    @staticmethod
    async def get_record_history(args: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
        entries = await ctx.services.audit_service.get_record_history(
            object_name=args["object_name"], record_id=args["record_id"], context=ctx.req_context)
        entries = [_plain(e) for e in entries or []]
        return {"total": len(entries), "entries": entries[-HISTORY_LIMIT:]}

    @staticmethod
    async def list_record_messages(args: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
        msgs = await ctx.services.inbox_service.get_thread_messages(
            parent_object=args["parent_object"], parent_record_id=args["parent_record_id"], context=ctx.req_context)
        msgs = [_plain(m) for m in msgs or []]
        return {"total": len(msgs), "messages": msgs[-MESSAGE_LIMIT:]}

    @staticmethod
    async def post_record_message(args: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
        body = args["body"]
        if not body.strip():
            raise ValueError("The message is empty.")
        saved = await ctx.services.inbox_service.add_message(
            parent_object=args["parent_object"], parent_record_id=args["parent_record_id"],
            message_body=body, context=ctx.req_context)
        return {"status": "Success", "message": _plain(saved)}

    @staticmethod
    async def list_data_jobs(args: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
        return {"jobs": await ctx.services.migration_service.get_recent_jobs(ctx.req_context)}

    @staticmethod
    async def get_data_job(args: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
        try:
            return _plain(await ctx.services.migration_service.get_job_status(args["job_id"], ctx.req_context))
        except ValueError as exc:
            raise LookupError(str(exc))

    @staticmethod
    async def start_full_export(args: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
        return _plain(await ctx.services.migration_service.request_bulk_export(ctx.req_context))

    # ==================================================================================== sharing
    @staticmethod
    async def share_record(args: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
        await ctx.services.identity_admin.share_record(
            args["object_name"], args["record_id"], args["target_user_id"], args.get("access_level", "READ"),
            caller_id=ctx.user_id, tenant_id=ctx.tenant_id)
        return {"status": "Success", "message": f"Record {args['record_id']} shared with {args['target_user_id']} "
                                                f"({str(args.get('access_level', 'READ')).upper()})."}

    @staticmethod
    async def revoke_record_share(args: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
        await ctx.services.identity_admin.revoke_share(args["record_id"], args["target_user_id"], ctx.user_id)
        return {"status": "Success", "message": f"Access to {args['record_id']} revoked for {args['target_user_id']}."}

    # ========================================================================== schema (admin)
    @staticmethod
    async def create_object(args: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
        await ctx.services.schema_engine.create_object(object_name=args["object_name"], label=args["label"])
        return {"status": "Success", "message": f"Object '{args['object_name']}' created successfully."}

    @staticmethod
    def _field_definition(args: Dict[str, Any]) -> FieldDefinition:
        field_enum = _enum(FieldType, args["data_type"], "data_type")
        config = None
        if field_enum == FieldType.PICKLIST:
            config = PicklistConfig(allowed_values=args.get("allowed_values", []))
        elif field_enum == FieldType.REFERENCE:
            if not args.get("target_object"):
                raise ValueError("A REFERENCE field needs target_object.")
            config = ReferenceConfig(
                target_object=args["target_object"],
                relationship_type=_enum(RelationshipType, args.get("relationship_type", "LOOKUP"), "relationship_type"),
                deletion_behavior=_enum(DeletionBehavior, args.get("deletion_behavior", "RESTRICT"), "deletion_behavior"),
                filter_expression=args.get("filter_expression"))
        elif field_enum == FieldType.FORMULA:
            if not args.get("return_type"):
                raise ValueError("A FORMULA field needs return_type (STRING, NUMBER, CURRENCY, DATE or BOOLEAN): "
                                 "without it the result would be stored as text.")
            config = FormulaConfig(expression=args.get("expression", ""), return_type=args["return_type"],
                                   **({"decimals": args["decimals"]} if args.get("decimals") is not None else {}))
        elif field_enum in (FieldType.CURRENCY, FieldType.NUMBER, FieldType.PERCENT):
            settings = {k: args[k] for k in ("decimals", "currency_code") if args.get(k) is not None}
            config = settings or None
        elif field_enum == FieldType.ROLLUP_SUMMARY:
            config = RollupConfig(
                child_object=args.get("child_object"), relationship_field=args.get("relationship_field"),
                operation=_enum(RollupOperation, args.get("operation", "SUM"), "operation"),
                target_field=args.get("target_field"), filter_expression=args.get("filter_expression"))
        return FieldDefinition(field_name=args["field_name"], data_type=field_enum,
                               required=args.get("required", False), config=config)

    @staticmethod
    async def add_field(args: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
        await ctx.services.schema_engine.add_field(args["object_name"], AIToolHandlers._field_definition(args))
        return {"status": "Success", "message": f"Field '{args['field_name']}' appended to '{args['object_name']}'."}

    @staticmethod
    async def update_field(args: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
        engine = ctx.services.schema_engine
        blueprint = await engine.get_object_blueprint(args["object_name"])
        if not blueprint:
            raise LookupError(f"Object '{args['object_name']}' does not exist.")
        fd = blueprint.fields.get(args["field_name"])
        if fd is None:
            raise LookupError(f"Field '{args['field_name']}' does not exist on '{args['object_name']}'.")
        config = None
        if "allowed_values" in args:
            if fd.data_type != FieldType.PICKLIST:
                raise ValueError(f"'{args['field_name']}' is {_val(fd.data_type)}, not a PICKLIST.")
            config = PicklistConfig(allowed_values=args["allowed_values"])
        if "expression" in args or "return_type" in args:
            if fd.data_type != FieldType.FORMULA:
                raise ValueError(f"'{args['field_name']}' is {_val(fd.data_type)}, not a FORMULA.")
            if not (args.get("expression") and args.get("return_type")):
                raise ValueError("Changing a formula needs both expression and return_type.")
            config = FormulaConfig(expression=args["expression"], return_type=args["return_type"])
        if config is None and "required" not in args:
            raise ValueError("Nothing to change: pass required, allowed_values, or expression with return_type.")
        await engine.update_field(args["object_name"], args["field_name"], required=args.get("required"), config=config)
        return {"status": "Success", "message": f"Field '{args['field_name']}' on '{args['object_name']}' updated."}

    @staticmethod
    async def add_validation_rule(args: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
        await ctx.services.schema_engine.add_validation_rule(args["object_name"], ValidationRuleDefinition(
            rule_id=args["rule_id"], error_condition_expr=args["error_condition_expr"], error_message=args["error_message"]))
        return {"status": "Success", "message": f"Validation rule '{args['rule_id']}' added to '{args['object_name']}'."}

    @staticmethod
    async def update_validation_rule(args: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
        await ctx.services.schema_engine.update_validation_rule(
            object_name=args["object_name"], rule_id=args["rule_id"],
            error_condition_expr=args.get("error_condition_expr"), error_message=args.get("error_message"))
        return {"status": "Success", "message": f"Validation rule '{args['rule_id']}' updated."}

    @staticmethod
    async def delete_validation_rule(args: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
        await ctx.services.schema_engine.delete_validation_rule(args["object_name"], args["rule_id"])
        return {"status": "Success", "message": f"Validation rule '{args['rule_id']}' deleted from '{args['object_name']}'."}

    @staticmethod
    async def delete_object(args: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
        await ctx.services.schema_engine.delete_object(args["object_name"])
        return {"status": "Success", "message": f"Object '{args['object_name']}' and all its data deleted."}

    @staticmethod
    async def delete_field(args: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
        await ctx.services.schema_engine.delete_field(args["object_name"], args["field_name"])
        return {"status": "Success", "message": f"Field '{args['field_name']}' removed from '{args['object_name']}'."}

    @staticmethod
    async def update_system_layout(args: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
        await ctx.services.schema_engine.update_system_layout(
            object_name=args["object_name"], layout_name=args["layout_name"], layout_config=args["config"])
        return {"status": "Success", "message": f"System layout '{args['layout_name']}' updated."}

    @staticmethod
    async def create_custom_view(args: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
        await ctx.services.schema_engine.upsert_custom_view(
            object_name=args["object_name"], view_id=args["view_id"], tab_label=args.get("tab_label"),
            view_type=args.get("view_type"), visible_to_roles=args.get("visible_to_roles", []), view_config=args["config"])
        return {"status": "Success", "message": f"Custom view '{args['view_id']}' updated."}

    @staticmethod
    async def update_object_capabilities(args: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
        # The allowed names (record_chat / file_attachments / audit_trail: tabs of the record view) are enforced by the
        # tool's own schema; the engine checks the shape.
        await ctx.services.schema_engine.update_object_capabilities(args["object_name"], args["capabilities"])
        return {"status": "Success", "message": f"Capabilities for {args['object_name']} set to: {', '.join(args['capabilities']) or '(none)'}"}

    # ============================================================================= flows (admin)
    @staticmethod
    async def create_flow(args: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
        flow_def = FlowDefinition(
            flow_id=args["flow_id"], target_object=args["target_object"], trigger_event=args["trigger_event"],
            execution_phase=args.get("execution_phase", "BEFORE_SAVE"),
            variables=FlowParser.parse_variables(args.get("variables", [])),
            steps=FlowParser.parse_steps(args.get("steps", [])), active=args.get("active", True))
        await ctx.services.schema_engine.upsert_flow_definition(args["target_object"], flow_def)
        return {"status": "Success", "message": f"Flow '{args['flow_id']}' deployed" + ("" if flow_def.active else " (switched off).")}

    @staticmethod
    async def _find_flow(ctx: ToolContext, object_name: str, flow_id: str):
        blueprint = await ctx.services.schema_engine.get_object_blueprint(object_name)
        if not blueprint:
            raise LookupError(f"Object '{object_name}' does not exist.")
        for f in getattr(blueprint, "flows", []) or []:
            if f.flow_id == flow_id:
                return f
        raise LookupError(f"Flow '{flow_id}' not found on '{object_name}'.")

    @staticmethod
    async def get_flow(args: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
        return _plain(await AIToolHandlers._find_flow(ctx, args["object_name"], args["flow_id"]))

    @staticmethod
    async def set_flow_active(args: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
        await ctx.services.schema_engine.set_flow_active(args["object_name"], args["flow_id"], args["active"])
        return {"status": "Success", "message": f"Flow '{args['flow_id']}' is now {'on' if args['active'] else 'off'}."}

    @staticmethod
    async def delete_flow(args: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
        await ctx.services.schema_engine.delete_flow(args["object_name"], args["flow_id"])
        return {"status": "Success", "message": f"Flow '{args['flow_id']}' deleted from '{args['object_name']}'."}

    # ========================================================================= security (admin)
    @staticmethod
    async def update_object_permissions(args: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
        """Only the flags passed change; every other flag keeps its current value (it used to reset them to False)."""
        s = ctx.services
        if not await s.schema_engine.get_object_blueprint(args["object_name"]):
            raise LookupError(f"Object '{args['object_name']}' does not exist.")
        profile = await s.sec_repo.get_profile(args["profile_id"])
        if not profile:
            raise LookupError(f"Profile '{args['profile_id']}' not found.")
        existing = profile.object_permissions.get(args["object_name"])
        pick = lambda k: args[k] if k in args else bool(getattr(existing, k, False))
        await s.security_core.update_object_permission(
            profile_id=args["profile_id"], object_name=args["object_name"],
            allow_create=pick("allow_create"), allow_read=pick("allow_read"),
            allow_update=pick("allow_update"), allow_delete=pick("allow_delete"),
            allow_view_all=args.get("allow_view_all"), allow_modify_all=args.get("allow_modify_all"))
        now = (await s.sec_repo.get_profile(args["profile_id"])).object_permissions[args["object_name"]]
        return {"status": "Success", "message": f"Updated permissions for {args['object_name']} on profile {args['profile_id']}.",
                "permissions_now": {k: v for k, v in vars(now).items() if k.startswith("allow_")}}

    @staticmethod
    async def update_field_security(args: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
        s = ctx.services
        blueprint = await s.schema_engine.get_object_blueprint(args["object_name"])
        if not blueprint or args["field_name"] not in blueprint.fields:
            raise LookupError(f"Field '{args['object_name']}.{args['field_name']}' does not exist.")
        await s.security_core.update_field_permission(
            profile_id=args["profile_id"], object_name=args["object_name"], field_name=args["field_name"],
            allow_read=args["allow_read"], allow_update=args["allow_update"])
        return {"status": "Success", "message": f"Updated field access for {args['object_name']}.{args['field_name']} on profile {args['profile_id']}."}

    @staticmethod
    async def get_profile(args: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
        return await ctx.services.identity_admin.get_profile(args["profile_id"])

    @staticmethod
    async def create_profile(args: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
        await ctx.services.identity_admin.create_profile(args["profile_id"], args["profile_name"])
        return {"status": "Success", "message": f"Profile '{args['profile_id']}' created (it has no permissions yet)."}

    @staticmethod
    async def list_users(args: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
        return {"users": await ctx.services.identity_admin.list_users(ctx.tenant_id)}

    @staticmethod
    async def create_user(args: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
        await ctx.services.identity_admin.create_user(args["user_id"], args["profile_id"], ctx.tenant_id, args.get("name"))
        return {"status": "Success", "message": f"User '{args['user_id']}' created with profile '{args['profile_id']}'."}

    @staticmethod
    async def update_user(args: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
        if not (args.get("name") or args.get("profile_id")):
            raise ValueError("Nothing to change: pass name and/or profile_id.")
        await ctx.services.identity_admin.update_user(args["user_id"], ctx.tenant_id, ctx.user_id, args.get("name"), args.get("profile_id"))
        return {"status": "Success", "message": f"User '{args['user_id']}' updated."}

    @staticmethod
    async def delete_user(args: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
        await ctx.services.identity_admin.delete_user(args["user_id"], ctx.user_id, ctx.req_context)
        return {"status": "Success", "message": f"User '{args['user_id']}' has been offboarded."}

    @staticmethod
    async def delete_profile(args: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
        await ctx.services.identity_admin.delete_profile(args["profile_id"], ctx.user_id, ctx.req_context)
        return {"status": "Success", "message": f"Profile '{args['profile_id']}' has been removed."}

    # ================================================================================ batch build
    @staticmethod
    async def deploy_module_blueprint(args: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
        """Builds one object in one call, then READS BACK what exists. Resumable: an existing object is continued, not an error."""
        s = ctx.services
        object_name = args["object_name"]
        failures: List[str] = []

        already_existed = False
        try:
            await s.schema_engine.create_object(object_name=object_name, label=args["label"])
        except ValueError as exc:
            if "already exists" not in str(exc).lower():
                raise
            already_existed = True

        def _rank(f):
            t = str(f.get("data_type", "")).upper()
            return 2 if t == "FORMULA" else 1 if t == "ROLLUP_SUMMARY" else 0
        for field_config in sorted(args.get("fields", []), key=_rank):
            try:
                await s.schema_engine.add_field(object_name, AIToolHandlers._field_definition({**field_config, "object_name": object_name}))
            except Exception as exc:
                failures.append(f"Field '{field_config.get('field_name')}': {exc}")

        for perm in args.get("permissions", []):
            try:
                await AIToolHandlers.update_object_permissions({**perm, "object_name": object_name}, ctx)
            except Exception as exc:
                failures.append(f"Permissions for '{perm.get('profile_id')}': {exc}")

        blueprint = await s.schema_engine.get_object_blueprint(object_name)
        actual = {n: _val(fd.data_type) for n, fd in blueprint.fields.items() if not fd.is_system} if blueprint else {}
        requested = [f.get("field_name") for f in args.get("fields", [])]
        missing = [n for n in requested if n not in actual]
        return {
            "status": "Success" if not failures and not missing else "PartialSuccess",
            "object_name": object_name, "object_already_existed": already_existed,
            "actual_fields": actual, "failed_items": failures, "requested_but_missing_fields": missing,
            "instruction_to_assistant": (
                "Tell the user only what appears in actual_fields. If failed_items or requested_but_missing_fields is not empty, "
                "say plainly what was not created, and offer to re-run with the corrected fields (it continues the same object)."),
        }
