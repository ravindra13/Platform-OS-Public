import json
from typing import Optional, List, Any, Dict, Tuple
from foundation.core.schema_types import (
    ObjectDefinition, FieldDefinition, FieldType, ReferenceConfig, ValidationRuleDefinition,
    FlowDefinition, FlowVariableDefinition, FlowStepDefinition, RelationshipType, DeletionBehavior,
    RollupConfig, RollupOperation
)
from foundation.tenancy import require_tenant
from foundation.core.errors import SchemaConflictError

class PostgresSchemaMixin:
    """
    Mixin handling metadata schema persistence.

    Object schemas are per-tenant: every operation below is scoped to the active
    tenant (see foundation.tenancy) and fails closed without one.
    """

    # --- SCHEMA OPERATIONS ---

    def _schema_to_dict(self, schema: ObjectDefinition) -> Dict[str, Any]:
        # Serialize dataclass into JSON dict including validation rules AND flows
        schema_dict = {
            "object_name": schema.object_name,
            "label": schema.label,
            "fields": {
                name: {
                    "field_name": f.field_name,
                    "data_type": f.data_type.value,
                    "required": f.required,
                    "config": self._serialize_config(f.config),
                    "is_system": getattr(f, 'is_system', False)
                } for name, f in schema.fields.items()
            },
            "validation_rules": [
                {
                    "rule_id": r.rule_id,
                    "error_condition_expr": r.error_condition_expr,


                    "error_message": r.error_message
                } for r in getattr(schema, 'validation_rules', [])
            ],
            # GUARANTEE FLOWS ARE SAVED TO JSON
            "flows": [
                {
                    "flow_id": flow.flow_id,
                    "target_object": flow.target_object,
                    "trigger_event": flow.trigger_event,
                    "execution_phase": getattr(flow, 'execution_phase', 'BEFORE_SAVE'),
                    "active": getattr(flow, 'active', True),

                    # --- ADD THIS LINE ---
                    "variables": self._serialize_variables(getattr(flow, 'variables', [])),
                    # USE THE RECURSIVE HELPER HERE
                    "steps": self._serialize_steps(flow.steps)
                } for flow in getattr(schema, 'flows', [])
            ],

            "view_mappings": getattr(schema, 'view_mappings', {}),

            # --- ARCHITECTURAL FIX: Save UI metadata to Postgres ---
            "show_in_nav": getattr(schema, 'show_in_nav', True),
            "saved_views": getattr(schema, 'saved_views', []),
            "capabilities": getattr(schema, 'capabilities', []),
            "enable_rls": getattr(schema, 'enable_rls', True),

        }
        return schema_dict

    async def save_schema(self, schema: ObjectDefinition) -> None:
        schema_dict = self._schema_to_dict(schema)
        tenant_id = require_tenant()
        # Optimistic locking: a schema document is read-modify-written as a whole, so two concurrent edits
        # would silently drop one of them. Every stored document carries a revision; a schema that was
        # LOADED from the database (it has ``_rev``) may only overwrite the revision it was loaded at.
        # A freshly built schema (no ``_rev``: seeding / provisioning) keeps the plain upsert behaviour.
        loaded_rev = getattr(schema, "_rev", None)
        new_rev = (loaded_rev or 0) + 1
        schema_dict["_rev"] = new_rev
        async with self.pool.acquire() as conn:
            if loaded_rev is None:
                await conn.execute("""
                    INSERT INTO erp_schemas (tenant_id, object_name, schema_json)
                    VALUES ($1, $2, $3::jsonb)
                    ON CONFLICT (tenant_id, object_name) DO UPDATE
                    SET schema_json = EXCLUDED.schema_json;
                """, tenant_id, schema.object_name, json.dumps(schema_dict))
            else:
                row = await conn.fetchrow("""
                    UPDATE erp_schemas SET schema_json = $3::jsonb
                    WHERE tenant_id = $1 AND object_name = $2
                      AND COALESCE((schema_json->>'_rev')::int, 0) = $4
                    RETURNING 1;
                """, tenant_id, schema.object_name, json.dumps(schema_dict), loaded_rev)
                if row is None:
                    raise SchemaConflictError(f"Schema '{schema.object_name}' was modified concurrently (or deleted).")
        schema._rev = new_rev
        print(f"[Postgres DB] Saved schema for '{schema.object_name}' (tenant '{tenant_id}')")

    async def create_schema_if_absent(self, schema: ObjectDefinition) -> bool:
        """Atomic create: exactly one of several concurrent creators wins. Returns False if it already exists."""
        tenant_id = require_tenant()
        schema_dict = self._schema_to_dict(schema)
        schema_dict["_rev"] = 1
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow("""
                INSERT INTO erp_schemas (tenant_id, object_name, schema_json)
                VALUES ($1, $2, $3::jsonb)
                ON CONFLICT (tenant_id, object_name) DO NOTHING
                RETURNING 1;
            """, tenant_id, schema.object_name, json.dumps(schema_dict))
        if row is None:
            return False
        schema._rev = 1
        print(f"[Postgres DB] Created schema for '{schema.object_name}' (tenant '{tenant_id}')")
        return True

    async def get_schema(self, object_name: str) -> Optional[ObjectDefinition]:
        tenant_id = require_tenant()
        query = "SELECT schema_json FROM erp_schemas WHERE tenant_id = $1 AND object_name = $2;"
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(query, tenant_id, object_name)

        if not row:
            return None

        return self._deserialize_schema(row["schema_json"])

    def _deserialize_schema(self, raw_schema_json: Any) -> ObjectDefinition:
        schema_dict = json.loads(raw_schema_json) if isinstance(raw_schema_json, str) else raw_schema_json

        fields = {}

        for name, f_data in schema_dict.get("fields", {}).items():
            fields[name] = FieldDefinition(
                field_name=f_data["field_name"],
                data_type=FieldType(f_data["data_type"]),
                required=f_data["required"],
                config=self._deserialize_config(f_data.get("config")),
                is_system=f_data.get("is_system", False)
            )

        validation_rules = [
            ValidationRuleDefinition(
                rule_id=r["rule_id"],
                error_condition_expr=r["error_condition_expr"],
                error_message=r["error_message"]
            ) for r in schema_dict.get("validation_rules", [])
        ]

        # GUARANTEE FLOWS ARE LOADED FROM JSON
        flows = []
        for f_data in schema_dict.get("flows", []):
            
            # USE THE RECURSIVE HELPER HERE
            steps = self._deserialize_steps(f_data.get("steps", []))

            variables = self._deserialize_variables(f_data.get("variables", []))

            flows.append(FlowDefinition(
                flow_id=f_data["flow_id"],
                target_object=f_data["target_object"],
                trigger_event=f_data["trigger_event"],
                execution_phase=f_data.get("execution_phase", "BEFORE_SAVE"),
                active=f_data.get("active", True),
                variables=variables, # <-- ADD THIS LINE
                steps=steps
            ))

        obj_def = ObjectDefinition(
            object_name=schema_dict["object_name"],
            label=schema_dict["label"],
            fields=fields
        )
        obj_def.validation_rules = validation_rules
        obj_def.flows = flows # Attach to the blueprint!

        obj_def.view_mappings = schema_dict.get("view_mappings", {})

        # --- ARCHITECTURAL FIX: Load UI metadata from Postgres ---
        obj_def.show_in_nav = schema_dict.get("show_in_nav", True)
        obj_def.saved_views = schema_dict.get("saved_views", [])
        obj_def.capabilities = schema_dict.get("capabilities", [])

        obj_def.enable_rls = schema_dict.get("enable_rls", True)
        obj_def._rev = int(schema_dict.get("_rev", 0) or 0)   # optimistic-lock revision (see save_schema)

        # ---> ADD THIS DEBUG PRINT <---
        return obj_def

    async def get_all_schemas(self) -> List[ObjectDefinition]:
        """Fetches all object schemas of the active tenant."""
        tenant_id = require_tenant()
        query = "SELECT schema_json FROM erp_schemas WHERE tenant_id = $1;"
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(query, tenant_id)

        return [self._deserialize_schema(row["schema_json"]) for row in rows]

    async def get_all_schemas_across_tenants(self) -> List[Tuple[str, ObjectDefinition]]:
        """
        PLATFORM-LEVEL, not tenant-scoped: every (tenant_id, schema) pair.
        Only for process start-up work such as rebuilding the in-memory
        relationship graph. Never expose this through an API.
        """
        query = "SELECT tenant_id, schema_json FROM erp_schemas ORDER BY tenant_id, object_name;"
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(query)
        return [(row["tenant_id"], self._deserialize_schema(row["schema_json"])) for row in rows]

    async def list_all_schema_names(self) -> List[str]:
        """Names of every object schema registered for the active tenant."""
        tenant_id = require_tenant()
        query = "SELECT object_name FROM erp_schemas WHERE tenant_id = $1;"
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(query, tenant_id)
        return [row["object_name"] for row in rows]


    async def purge_field_residue(self, object_name: str, field_name: str) -> None:
        """A deleted field must not leave values in records or grants in profiles behind."""
        tenant_id = require_tenant()
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    "UPDATE erp_records SET payload = payload - $3::text "
                    "WHERE tenant_id = $1 AND object_name = $2 AND payload ? $3::text;", tenant_id, object_name, field_name)
                await conn.execute(
                    "UPDATE erp_profiles SET payload = jsonb_set(payload, '{field_permissions}', (payload->'field_permissions') - $2::text) "
                    "WHERE tenant_id = $1 AND (payload->'field_permissions') ? $2::text;", tenant_id, f"{object_name}.{field_name}")

    async def delete_schema(self, object_name: str) -> None:
            """
            Executes a transactional wipe of the object's schema definition
            AND all physical records, counters, and audit trails associated with it
            -- for the ACTIVE TENANT ONLY. Other tenants' schemas and data with the
            same object name are never touched.
            """
            tenant_id = require_tenant()
            async with self.pool.acquire() as conn:
                # Wrap in a transaction so if data wipe fails, the schema isn't orphaned
                async with conn.transaction():
                    # 0. Remove the residue that would otherwise outlive the object and be inherited by a
                    #    re-created object of the same name (record ids restart, so stale shares and
                    #    permission grants would silently apply to brand-new records):
                    #    shares on this object's records (unless the same id also belongs to another object)...
                    await conn.execute("""
                        DELETE FROM record_shares s
                        WHERE s.tenant_id = $1
                          AND s.record_id IN (SELECT id FROM erp_records WHERE tenant_id = $1 AND object_name = $2)
                          AND NOT EXISTS (SELECT 1 FROM erp_records o
                                          WHERE o.tenant_id = $1 AND o.id = s.record_id AND o.object_name <> $2);
                    """, tenant_id, object_name)
                    #    ...and every profile's object- and field-level grants for it.
                    await conn.execute("""
                        UPDATE erp_profiles
                        SET payload = jsonb_set(payload, '{object_permissions}', COALESCE((payload->'object_permissions'), '{}'::jsonb) - $2::text)
                        WHERE tenant_id = $1 AND payload->'object_permissions' ? $2::text;
                    """, tenant_id, object_name)
                    await conn.execute("""
                        UPDATE erp_profiles
                        SET payload = jsonb_set(payload, '{field_permissions}', COALESCE((
                            SELECT jsonb_object_agg(k, v) FROM jsonb_each(payload->'field_permissions') AS e(k, v)
                            WHERE left(k, length($2::text) + 1) <> $2::text || '.'), '{}'::jsonb))
                        WHERE tenant_id = $1 AND jsonb_typeof(payload->'field_permissions') = 'object';
                    """, tenant_id, object_name)

                    # 1. Wipe the blueprint definition
                    await conn.execute("DELETE FROM erp_schemas WHERE tenant_id = $1 AND object_name = $2;", tenant_id, object_name)

                    # 2. Wipe the physical JSONB records
                    await conn.execute("DELETE FROM erp_records WHERE tenant_id = $1 AND object_name = $2;", tenant_id, object_name)

                    # 3. Wipe the ID counters (so if recreated, IDs start fresh)
                    await conn.execute("DELETE FROM erp_counters WHERE tenant_id = $1 AND object_name = $2;", tenant_id, object_name)

                    # 4. Wipe the audit ledger history for this object
                    await conn.execute("DELETE FROM erp_audit_ledger WHERE tenant_id = $1 AND object_name = $2;", tenant_id, object_name)

            print(f"[Postgres DB] Successfully wiped schema and physical data footprint for '{object_name}' (tenant '{tenant_id}')")

    # --- SERIALIZATION HELPERS ---
    def _serialize_config(self, config: Any) -> Any:
        if isinstance(config, ReferenceConfig):
            return {
                "__type__": "ReferenceConfig",
                "target_object": config.target_object,
                "relationship_type": config.relationship_type.value,
                "deletion_behavior": config.deletion_behavior.value,
                "filter_expression": config.filter_expression
            }
        if isinstance(config, RollupConfig):
            return {
                "__type__": "RollupConfig",
                "child_object": config.child_object,
                "relationship_field": config.relationship_field,
                "operation": config.operation.value,  # Converts Enum to string
                "target_field": config.target_field,
                "filter_expression": config.filter_expression
            }
        return config

    def _deserialize_config(self, config_dict: Any) -> Any:
        if isinstance(config_dict, dict):
            if config_dict.get("__type__") == "ReferenceConfig":
                return ReferenceConfig(
                    target_object=config_dict["target_object"],
                    relationship_type=RelationshipType(config_dict["relationship_type"]),
                    deletion_behavior=DeletionBehavior(config_dict["deletion_behavior"]),
                    filter_expression=config_dict.get("filter_expression")
                )
            if config_dict.get("__type__") == "RollupConfig":
                return RollupConfig(
                    child_object=config_dict["child_object"],
                    relationship_field=config_dict["relationship_field"],
                    operation=RollupOperation(config_dict["operation"]),  # Converts string back to Enum
                    target_field=config_dict["target_field"],
                    filter_expression=config_dict.get("filter_expression")
                )
        return config_dict

    def _serialize_steps(self, steps: List['FlowStepDefinition']) -> List[Dict[str, Any]]:
        """Recursively serializes nested flow steps into dictionaries for Postgres JSONB."""
        return [
            {
                "step_id": step.step_id,
                "function_name": step.function_name,
                "config": step.config,
                # "run_if": step.run_if,
                "true_steps": self._serialize_steps(getattr(step, 'true_steps', [])),
                "false_steps": self._serialize_steps(getattr(step, 'false_steps', [])),
                "loop_steps": self._serialize_steps(getattr(step, 'loop_steps', []))
            } for step in steps
        ]

    def _deserialize_steps(self, step_dicts: List[Dict[str, Any]]) -> List['FlowStepDefinition']:
        """Recursively hydrates dictionaries from Postgres JSONB into FlowStepDefinition dataclasses."""
        return [
            FlowStepDefinition(
                step_id=s["step_id"],
                function_name=s["function_name"],
                config=s["config"],
                # run_if=s.get("run_if"),
                true_steps=self._deserialize_steps(s.get("true_steps", [])),
                false_steps=self._deserialize_steps(s.get("false_steps", [])),
                loop_steps=self._deserialize_steps(s.get("loop_steps", []))
            ) for s in step_dicts
        ]

    def _serialize_variables(self, variables: List[Any]) -> List[Dict[str, Any]]:
        return [
            {
                "name": getattr(v, 'name', v.get('name') if isinstance(v, dict) else None),
                "data_type": getattr(v, 'data_type', v.get('data_type') if isinstance(v, dict) else None),
                "expression": getattr(v, 'expression', v.get('expression') if isinstance(v, dict) else None),
                "object_name": getattr(v, 'object_name', v.get('object_name') if isinstance(v, dict) else None),
                "is_input": getattr(v, 'is_input', v.get('is_input') if isinstance(v, dict) else False),
                "is_output": getattr(v, 'is_output', v.get('is_output') if isinstance(v, dict) else False)
            } for v in variables
        ]

    def _deserialize_variables(self, var_dicts: List[Dict[str, Any]]) -> List['FlowVariableDefinition']:
        return [
            FlowVariableDefinition(
                name=v.get("name"),
                data_type=v.get("data_type"),
                expression=v.get("expression"),
                object_name=v.get("object_name"),
                is_input=v.get("is_input", False),
                is_output=v.get("is_output", False)
            ) for v in var_dicts
        ]