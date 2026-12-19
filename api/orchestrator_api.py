import copy
from typing import Dict, Any, List
from fastapi import APIRouter, HTTPException, Depends
from api.dependencies import services, require_system_caller
from foundation.core.schema_types import (
    FieldType, FieldDefinition, ReferenceConfig,
    RelationshipType, DeletionBehavior, PicklistConfig, ValidationRuleDefinition,
    FormulaConfig, RollupConfig, RollupOperation, FlowDefinition, FlowStepDefinition
)
from foundation.core.security_types import ObjectPermission, FieldPermission

from foundation.flow.flow_parser import FlowParser
from foundation.expressions.expression_sanitizer import ExpressionError
from foundation.metadata.definition_sanitizer import (
    check_field_name, check_object_name, sanitize_formula_config, sanitize_label, sanitize_picklist_config,
)

# This router now handles traditional package imports
router = APIRouter(prefix="/orchestrate", tags=["App Deployment"])

async def _deploy_manifest_body(app_data: Dict[str, Any]) -> Dict[str, Any]:
    admin_profile = await services.sec_repo.get_profile('PROF-ADMIN')
    created_objects = []
    deployment_errors = [] 

    # --- PASS 1: Base Objects and Primitives ---
    for obj in app_data.get("objects", []):
        object_name = obj["object_name"]
        
        try:
            await services.schema_engine.create_object(object_name, obj.get("label", object_name))
            # The administrator profile must be able to see and fix every record of a new object.
            admin_profile.object_permissions[object_name] = ObjectPermission(
                allow_create=True, allow_read=True, allow_update=True, allow_delete=True,
                allow_view_all=True, allow_modify_all=True
            )
            created_objects.append(object_name)
        except ValueError as e:
            if "already exists" not in str(e).lower():
                deployment_errors.append(f"Failed to create object '{object_name}': {str(e)}")

        for field in obj.get("fields", []):
            field_name = field["field_name"]
            try:
                field_type = FieldType[field["data_type"].upper()]
            except KeyError:
                deployment_errors.append(f"Invalid data type '{field['data_type']}' on {object_name}.{field_name}")
                continue
                
            # Relationships/rollups are pass 2; formulas are pass 2b, once every field they may
            # reference exists, so the schema engine can verify those references.
            if field_type in (FieldType.REFERENCE, FieldType.ROLLUP_SUMMARY, FieldType.FORMULA):
                continue
                
            config = None
            if field_type == FieldType.PICKLIST:
                config = PicklistConfig(allowed_values=field.get("allowed_values", []))
            elif field_type in (FieldType.CURRENCY, FieldType.NUMBER, FieldType.PERCENT):
                settings = {k: field[k] for k in ("decimals", "currency_code") if field.get(k) is not None}
                config = settings or None

            field_def = FieldDefinition(field_name=field_name, data_type=field_type, required=field.get("required", False), config=config)
            
            try:
                await services.schema_engine.add_field(object_name, field_def)
                admin_profile.field_permissions[f"{object_name}.{field_name}"] = FieldPermission(allow_read=True, allow_update=True)
            except Exception as e:
                # Safely ignore if the field already exists during a merge deployment
                if "already exists" not in str(e).lower() and "duplicate" not in str(e).lower():
                    deployment_errors.append(f"Failed to add field '{field_name}' to '{object_name}': {str(e)}")


    # --- PASS 2: Reference (lookup / master-detail) fields ---
    for obj in app_data.get("objects", []):
        object_name = obj["object_name"]
        for field in obj.get("fields", []):
            try:
                field_type = FieldType[field["data_type"].upper()]
            except KeyError:
                continue
            if field_type != FieldType.REFERENCE:
                continue

            config = ReferenceConfig(
                target_object=field["target_object"],
                relationship_type=RelationshipType[field.get("relationship_type", "LOOKUP").upper()],
                deletion_behavior=DeletionBehavior[field.get("deletion_behavior", "RESTRICT").upper()]
            )
            field_def = FieldDefinition(field_name=field["field_name"], data_type=field_type, required=field.get("required", False), config=config)

            try:
                await services.schema_engine.add_field(object_name, field_def)
                admin_profile.field_permissions[f"{object_name}.{field['field_name']}"] = FieldPermission(allow_read=True, allow_update=True)
            except Exception as e:
                if "already exists" not in str(e).lower() and "duplicate" not in str(e).lower():
                    deployment_errors.append(f"Failed to add relationship '{field['field_name']}' to '{object_name}': {str(e)}")

    # --- PASS 2b: Computed fields (rollups and formulas) ---
    # These verify what they reference, and they reference each other: a rollup may sum a child's formula
    # (QuoteLine.Amount) while a parent formula uses that rollup (Quote.GSTAmount uses Subtotal). So they
    # are resolved together, retrying until no further progress is made; whatever is left is genuinely invalid.
    pending = []
    for obj in app_data.get("objects", []):
        for field in obj.get("fields", []):
            try:
                field_type = FieldType[field["data_type"].upper()]
            except KeyError:
                continue
            if field_type in (FieldType.ROLLUP_SUMMARY, FieldType.FORMULA):
                pending.append((obj["object_name"], field, field_type))

    def build_computed_config(field, field_type):
        if field_type == FieldType.ROLLUP_SUMMARY:
            return RollupConfig(
                child_object=field["child_object"],
                relationship_field=field["relationship_field"],
                operation=RollupOperation[field.get("operation", "SUM").upper()],
                target_field=field.get("target_field"),
                filter_expression=field.get("filter_expression")
            )
        extra = {"decimals": field["decimals"]} if field.get("decimals") is not None else {}
        return FormulaConfig(expression=field.get("expression", ""), return_type=field.get("return_type", "STRING"), **extra)

    while pending:
        still_pending, reasons = [], {}
        for object_name, field, field_type in pending:
            try:
                field_def = FieldDefinition(
                    field_name=field["field_name"], data_type=field_type,
                    required=field.get("required", False), config=build_computed_config(field, field_type)
                )
                await services.schema_engine.add_field(object_name, field_def)
                admin_profile.field_permissions[f"{object_name}.{field['field_name']}"] = FieldPermission(allow_read=True, allow_update=True)
            except Exception as e:
                still_pending.append((object_name, field, field_type))
                reasons[(object_name, field["field_name"])] = str(e)
        if len(still_pending) == len(pending):   # no progress: these are genuinely invalid
            for object_name, field, field_type in still_pending:
                deployment_errors.append(
                    f"Failed to add {field_type.value.lower()} '{field['field_name']}' to '{object_name}': "
                    f"{reasons[(object_name, field['field_name'])]}"
                )
            break
        pending = still_pending

    # --- PASS 3: Attach Logic and Views ---
    for obj in app_data.get("objects", []):
        object_name = obj["object_name"]
        
        # Validation Rules
        validation_rules = obj.get("validationRules") or obj.get("validation_rules", [])
        for rule in validation_rules:
            rule_def = ValidationRuleDefinition(rule_id=rule["rule_id"], error_condition_expr=rule["error_condition_expr"], error_message=rule["error_message"])
            try:
                await services.schema_engine.add_validation_rule(object_name, rule_def)
            except Exception as e:
                if "already exists" not in str(e).lower():
                    deployment_errors.append(f"Failed to add validation rule '{rule['rule_id']}' to '{object_name}': {str(e)}")
            
        # Flows (Upsert behavior is already handled by the schema engine)
        for flow in obj.get("flows", []):
            try:
                steps = FlowParser.parse_steps(flow.get("steps", []))
                variables = FlowParser.parse_variables(flow.get("variables", []))
                
                flow_def = FlowDefinition(
                    flow_id=flow["flow_id"],
                    target_object=object_name,
                    trigger_event=flow["trigger_event"],
                    execution_phase=flow.get("execution_phase", "BEFORE_SAVE"),
                    variables=variables,
                    steps=steps,
                    active=flow.get("active", True)
                )
                await services.schema_engine.upsert_flow_definition(object_name, flow_def)
            except Exception as e:
                deployment_errors.append(f"Failed to attach flow '{flow.get('flow_id')}' to '{object_name}': {str(e)}")

        # Views & Capabilities (MERGE instead of OVERWRITE)
        schema = await services.schema_engine.get_object_blueprint(object_name)
        if schema:
            # 1. Merge View Mappings
            new_views = obj.get("view_mappings", {})
            if not schema.view_mappings:
                schema.view_mappings = {}
            for view_type, view_config in new_views.items():
                schema.view_mappings[view_type] = view_config
            
            # 2. Merge Capabilities (Avoid duplicates)
            existing_caps = set(schema.capabilities or [])
            new_caps = set(obj.get("capabilities", []))
            schema.capabilities = list(existing_caps | new_caps)

            # 3. Preserve Navigation State if not explicitly provided
            if "show_in_nav" in obj:
                schema.show_in_nav = obj.get("show_in_nav")

            # 4. Handle Saved Views gracefully
            if "saved_views" in obj:
                schema.saved_views = obj.get("saved_views")

            await services.schema_engine.repository.save_schema(schema)

    if deployment_errors:
        raise ValueError(f"Deployment failed: {deployment_errors}")

    await services.sec_repo.save_profile(admin_profile)
    return {"status": "Success", "deployed_objects": created_objects}


# ---------------------------------------------------------------------------------------------------------
# All-or-nothing deployment
# ---------------------------------------------------------------------------------------------------------
async def validate_manifest(app_data: Any) -> List[str]:
    """Structural validation of the WHOLE manifest before anything is changed. Returns every problem found."""
    problems: List[str] = []
    if not isinstance(app_data, dict):
        return ["The manifest must be a JSON object."]
    objects = app_data.get("objects", [])
    if not isinstance(objects, list):
        return ["'objects' must be a list."]

    existing = set(await services.schema_engine.repository.list_schemas())
    manifest_names: List[str] = []
    for i, obj in enumerate(objects):
        if not isinstance(obj, dict) or not isinstance(obj.get("object_name"), str):
            problems.append(f"objects[{i}]: needs an 'object_name'.")
            continue
        manifest_names.append(obj["object_name"])
    names = existing | set(manifest_names)

    seen_objects: set = set()
    for i, obj in enumerate(objects):
        if not isinstance(obj, dict) or not isinstance(obj.get("object_name"), str):
            continue
        oname = obj["object_name"]
        try:
            check_object_name(oname)
            if obj.get("label") is not None:
                sanitize_label(obj["label"], what="object label")
        except ExpressionError as exc:
            problems.append(f"object '{oname}': {exc}")
        if oname in seen_objects:
            problems.append(f"object '{oname}' appears more than once in the manifest.")
        seen_objects.add(oname)

        fields = obj.get("fields", [])
        if not isinstance(fields, list):
            problems.append(f"object '{oname}': 'fields' must be a list.")
            continue
        seen_fields: set = set()
        for j, f in enumerate(fields):
            if not isinstance(f, dict):
                problems.append(f"{oname}.fields[{j}]: must be an object.")
                continue
            fname, dtype = f.get("field_name"), f.get("data_type")
            where = f"{oname}.{fname}"
            try:
                check_field_name(fname)
            except ExpressionError as exc:
                problems.append(f"{oname}.fields[{j}]: {exc}")
                continue
            if fname in seen_fields:
                problems.append(f"{where}: defined twice.")
            seen_fields.add(fname)
            if not isinstance(dtype, str) or dtype.upper() not in FieldType.__members__:
                problems.append(f"{where}: invalid data type {dtype!r}.")
                continue
            ft = FieldType[dtype.upper()]
            try:
                if ft == FieldType.PICKLIST:
                    sanitize_picklist_config({"allowed_values": f.get("allowed_values")})
                elif ft == FieldType.FORMULA:
                    sanitize_formula_config({"expression": f.get("expression", ""), "return_type": f.get("return_type"),
                                             "decimals": f.get("decimals")})
                elif ft in (FieldType.CURRENCY, FieldType.NUMBER, FieldType.PERCENT):
                    from foundation.core import money
                    settings = {k: f[k] for k in ("decimals", "currency_code") if f.get(k) is not None}
                    try:
                        money.check_money_config(ft.name, settings or None)
                    except ValueError as exc:
                        problems.append(f"{where}: {exc}")
                elif ft == FieldType.REFERENCE:
                    tgt = f.get("target_object")
                    if tgt not in names:
                        problems.append(f"{where}: references unknown object {tgt!r}.")
                    if str(f.get("relationship_type", "LOOKUP")).upper() not in RelationshipType.__members__:
                        problems.append(f"{where}: invalid relationship_type {f.get('relationship_type')!r}.")
                    if str(f.get("deletion_behavior", "RESTRICT")).upper() not in DeletionBehavior.__members__:
                        problems.append(f"{where}: invalid deletion_behavior {f.get('deletion_behavior')!r}.")
                elif ft == FieldType.ROLLUP_SUMMARY:
                    for key in ("child_object", "relationship_field"):
                        if not f.get(key):
                            problems.append(f"{where}: a rollup needs '{key}'.")
                    if str(f.get("operation", "SUM")).upper() not in RollupOperation.__members__:
                        problems.append(f"{where}: invalid rollup operation {f.get('operation')!r}.")
                    if f.get("child_object") and f["child_object"] not in names:
                        problems.append(f"{where}: rollup child object {f['child_object']!r} does not exist.")
            except ExpressionError as exc:
                problems.append(f"{where}: {exc}")
    return problems


async def _snapshot(object_names: List[str]) -> Dict[str, Any]:
    """Current definition (deep copy) of every object the manifest touches; None = does not exist yet."""
    repo = services.schema_engine.repository
    return {n: copy.deepcopy(await repo.get_schema(n)) for n in object_names}


async def _restore(snapshots: Dict[str, Any]) -> None:
    """Compensating rollback: put every touched object back exactly as it was before the failed deployment."""
    repo = services.schema_engine.repository
    graph = services.schema_engine.graph_mapper
    for name, before in snapshots.items():
        try:
            current = await repo.get_schema(name)
            if before is None:
                if current is not None:
                    graph.unregister_object(child_object=name)
                    await repo.delete_schema(name)
                continue
            if current is not None:
                before._rev = getattr(current, "_rev", 0)          # pass the optimistic lock: we are the newest writer
            await repo.save_schema(before)
            graph.unregister_object(child_object=name)
            for fname, fd in before.fields.items():
                if fd.data_type == FieldType.REFERENCE and fd.config:
                    cfg = fd.config
                    graph.register_relationship(
                        child_object=name, child_field=fname,
                        target_object=cfg.get("target_object") if isinstance(cfg, dict) else cfg.target_object,
                        behavior=cfg.get("deletion_behavior") if isinstance(cfg, dict) else cfg.deletion_behavior)
        except Exception as exc:                                    # keep restoring the others
            print(f"[Deploy] WARNING: could not restore '{name}' after a failed deployment: {exc}")


async def deploy_manifest(app_data: Dict[str, Any]) -> Dict[str, Any]:
    """
    Deploys a manifest all-or-nothing: the whole manifest is validated first (nothing is touched if it is
    malformed), and if anything still fails during deployment every object it touched is restored.
    """
    problems = await validate_manifest(app_data)
    if problems:
        shown = problems[:15]
        raise ValueError("Manifest rejected, nothing was deployed: " + " | ".join(shown)
                         + (f" (+{len(problems) - 15} more)" if len(problems) > 15 else ""))
    names = [o["object_name"] for o in app_data.get("objects", [])]
    snapshots = await _snapshot(names)
    try:
        return await _deploy_manifest_body(app_data)
    except BaseException:
        await _restore(snapshots)
        raise

@router.post("/import")
async def import_app_from_api(app_data: Dict[str, Any], _: None = Depends(require_system_caller)):
    """Standard endpoint for importing managed packages without AI."""
    try:
        res = await deploy_manifest(app_data)
        return {"status": "Success", "message": "App deployed successfully.", "details": res}
    except Exception as err:
        raise HTTPException(status_code=400, detail=str(err))