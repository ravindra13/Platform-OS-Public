import asyncio
import datetime
import functools
import random
from typing import Any, Callable, Dict, Iterable, List, Optional
from foundation.core.schema_types import ( FieldDefinition, ObjectDefinition, FieldType,
                                           ReferenceConfig, ValidationRuleDefinition, FlowDefinition,
                                           RelationshipType, DeletionBehavior )
from foundation.metadata.metadata_repository import MetadataRepository
from foundation.metadata.relationship_mapper import RelationshipGraphMapper, DependencyNode
from foundation.core.errors import SchemaConflictError
from foundation.metadata.dependency_scanner import field_dependents, object_dependents
from foundation.metadata.flow_validator import validate_flow_definition, referenced_objects
from foundation.metadata.type_validator import FieldTypeValidator
from foundation.core.schema_types import RollupConfig
from foundation.expressions.expression_sanitizer import ExpressionError, sanitize_expression
from foundation.metadata.definition_sanitizer import (
    FieldInfo, SchemaView, check_field_name, check_object_name, check_references, detect_formula_cycle,
    RESERVED_VIEW_KEYS, check_layout_fields, check_layout_name, check_view_id, sanitize_capabilities, sanitize_ui_config,
    field_info, find_case_collision, resolve_path, sanitize_filter_expression, sanitize_flow_expressions,
    sanitize_formula_config, sanitize_label, sanitize_picklist_config, sanitize_rule,
)

_MAX_SCHEMA_RETRIES = 8


def _cfg_get(config: Any, key: str):
    if config is None:
        return None
    return config.get(key) if isinstance(config, dict) else getattr(config, key, None)


def _retry_on_conflict(fn):
    """
    Metadata edits are read-modify-write on one JSON document. The storage layer refuses a write that is
    based on a stale revision (SchemaConflictError); the whole edit is simply re-run on fresh data, so
    concurrent edits are serialised instead of silently overwriting each other.
    """
    @functools.wraps(fn)
    async def wrapper(self, *args, **kwargs):
        for attempt in range(_MAX_SCHEMA_RETRIES):
            try:
                return await fn(self, *args, **kwargs)
            except SchemaConflictError:
                if attempt == _MAX_SCHEMA_RETRIES - 1:
                    raise ValueError("The object was modified concurrently by other changes; please retry.")
                await asyncio.sleep(random.uniform(0.005, 0.04) * (attempt + 1))
    return wrapper


class MetadataSchemaEngine:
    def __init__(self, repository: MetadataRepository, graph_mapper: RelationshipGraphMapper,
                 flow_function_names: Optional[Callable[[], Iterable[str]]] = None):
        self.repository = repository
        self.graph_mapper = graph_mapper # Injected dependency
        # Names of the executable flow step functions. Injected by the composition root so that this package
        # does not depend on the flow package; evaluated on every use because plugins register functions late.
        # None = the caller cannot say, so function names are not judged at definition time.
        self._flow_function_names = flow_function_names

    async def bootstrap_relationships(self) -> None:
        """
        Scans every tenant's saved object blueprints at startup and maps their
        REFERENCE fields into that tenant's in-memory relationship graph.
        """
        for tenant_id, schema in await self.repository.get_all_schemas_across_tenants():
            for field_name, field_def in schema.fields.items():
                if field_def.data_type == FieldType.REFERENCE and field_def.config:
                    # Safely extract target_object and deletion_behavior
                    # whether config is a dict or a ReferenceConfig dataclass
                    if isinstance(field_def.config, dict):
                        target_obj = field_def.config.get('target_object')
                        behavior = field_def.config.get('deletion_behavior')
                    else:
                        target_obj = getattr(field_def.config, 'target_object')
                        behavior = getattr(field_def.config, 'deletion_behavior')

                    if target_obj:
                        self.graph_mapper.register_relationship(
                            child_object=schema.object_name,
                            child_field=field_name,
                            target_object=target_obj,
                            behavior=behavior,
                            tenant_id=tenant_id
                        )

        print("[Schema Engine] Relationship Graph Bootstrapped.")

    async def create_object(self, object_name: str, label: str, enable_rls: bool = True, has_owner: bool = True) -> ObjectDefinition:
        check_object_name(object_name)
        label = sanitize_label(label, what="object label")
        existing = await self.repository.get_schema(object_name)
        if existing:
            raise ValueError(f"Object {object_name} already exists in the Foundation.")
        clash = find_case_collision(object_name, await self.repository.list_schemas())
        if clash:
            raise ValueError(f"Object '{object_name}' clashes with existing object '{clash}' (object names are case-insensitive).")

        new_object = ObjectDefinition(
            object_name=object_name,
            label=label,
            # Disable Record-Level Security for foundational master data
            enable_rls=enable_rls
        )
        # 1. The Machine ID (Hidden from users)
        new_object.fields['Id'] = FieldDefinition(
            field_name='Id',
            data_type=FieldType.STRING,
            required=True,
            is_system=True  # <-- ARCHITECTURE FIX: Mark as System!
        )

        # 2. The Human ID (Readable)
        new_object.fields['DisplayId'] = FieldDefinition(
            field_name='DisplayId',
            data_type=FieldType.STRING,
            required=False,
            is_system=True  # <-- ARCHITECTURE FIX: Mark as System!
        )

        # Decoupled structural injection
        if has_owner:
            new_object.fields['OwnerId'] = FieldDefinition(
                field_name='OwnerId',
                data_type=FieldType.REFERENCE,
                config=ReferenceConfig(
                    target_object='User',
                    relationship_type=RelationshipType.LOOKUP,
                    deletion_behavior=DeletionBehavior.RESTRICT
                ),
                required=False,
                is_system=True
            )
        # 2. Standard System Audit Fields
        new_object.fields['CreatedDate'] = FieldDefinition(field_name='CreatedDate', data_type=FieldType.DATETIME, required=False, is_system=True)

        # --- ARCHITECTURE FIX: Define as proper Reference to User ---
        new_object.fields['CreatedById'] = FieldDefinition(
            field_name='CreatedById',
            data_type=FieldType.REFERENCE,
            config=ReferenceConfig(
                target_object='User',
                relationship_type=RelationshipType.LOOKUP,
                deletion_behavior=DeletionBehavior.RESTRICT
            ),
            required=False,
            is_system=True
        )

        new_object.fields['LastModifiedDate'] = FieldDefinition(field_name='LastModifiedDate', data_type=FieldType.DATETIME, required=False, is_system=True)

        # --- ARCHITECTURE FIX: Define as proper Reference to User ---
        new_object.fields['LastModifiedById'] = FieldDefinition(
            field_name='LastModifiedById',
            data_type=FieldType.REFERENCE,
            config=ReferenceConfig(
                target_object='User',
                relationship_type=RelationshipType.LOOKUP,
                deletion_behavior=DeletionBehavior.RESTRICT
            ),
            required=False,
            is_system=True
        )
        new_object.fields['SystemModstamp'] = FieldDefinition(field_name='SystemModstamp', data_type=FieldType.DATETIME, required=False, is_system=True)

        # Atomic: two concurrent creates of the same name cannot both succeed.
        if not await self.repository.create_schema(new_object):
            raise ValueError(f"Object {object_name} already exists in the Foundation.")
        return new_object

    @_retry_on_conflict
    async def add_field(self, object_name: str, field_def: FieldDefinition) -> None:
        schema = await self.repository.get_schema(object_name)
        if not schema:
            raise ValueError(f"Cannot add field. Object {object_name} does not exist.")

        # --- SANITISATION GATE: nothing reaches the repository un-sanitised ---
        check_field_name(field_def.field_name)
        existing = schema.fields.get(field_def.field_name)
        if existing is not None and existing.is_system:
            if existing.data_type == field_def.data_type:
                return  # system field already present (e.g. DisplayId re-added by object creation)
            raise ValueError(f"'{field_def.field_name}' is a system field and cannot be redefined.")
        if existing is None:
            clash = find_case_collision(field_def.field_name, schema.fields.keys())
            if clash:
                raise ValueError(f"Field '{field_def.field_name}' clashes with existing field '{clash}' (field names are case-insensitive).")
            self._check_navigation_clash(schema, field_def)
        elif existing.data_type != field_def.data_type:
            raise ValueError(
                f"Field '{field_def.field_name}' is defined as {existing.data_type.value}; changing the data type of "
                f"an existing field is not supported (existing records would become invalid). Delete the field first.")
        field_def.config = await self._sanitize_field_config(
            object_name, schema, field_def.field_name, field_def.data_type, field_def.config
        )

        if field_def.data_type == FieldType.REFERENCE and isinstance(field_def.config, ReferenceConfig):
            self.graph_mapper.register_relationship(
                child_object=object_name,
                child_field=field_def.field_name,
                target_object=field_def.config.target_object,
                behavior=field_def.config.deletion_behavior
            )

        schema.fields[field_def.field_name] = field_def
        await self.repository.save_schema(schema)
        print(f"[Foundation] Field '{field_def.field_name}' added to '{object_name}'.")

    @staticmethod
    def _check_navigation_clash(schema: ObjectDefinition, field_def: FieldDefinition) -> None:
        """``BuyerId`` (reference) is navigated as ``Buyer`` in expressions, so a plain field ``Buyer`` would be ambiguous."""
        name = field_def.field_name
        if field_def.data_type == FieldType.REFERENCE and name.endswith("Id") and name[:-2] in schema.fields:
            raise ValueError(f"Reference '{name}' would be navigated as '{name[:-2]}', which is already a field of '{schema.object_name}'.")
        other = schema.fields.get(f"{name}Id")
        if other is not None and other.data_type == FieldType.REFERENCE:
            raise ValueError(f"'{name}' clashes with the navigation name of reference field '{name}Id'.")

    async def get_object_blueprint(self, object_name: str) -> Optional[ObjectDefinition]:
        return await self.repository.get_schema(object_name)

    async def validate_input_types(self, object_name: str, payload: Dict[str, Any], schema: Optional[ObjectDefinition] = None) -> None:
        """Early type gate: malformed values are rejected before flows, formulas or context building see them.

        Computed fields (FORMULA / ROLLUP_SUMMARY) are skipped (the engine produces them); Python date objects are
        skipped because the pipeline serialises them later; ``Id`` is validated in validate_payload.
        """
        schema = schema or await self.repository.get_schema(object_name)   # callers that already hold the blueprint pass it in
        if not schema:
            raise ValueError(f"Unknown object: {object_name}")
        for field_name, field_def in schema.fields.items():
            if field_name == "Id" or field_def.data_type in (FieldType.FORMULA, FieldType.ROLLUP_SUMMARY):
                continue
            value = payload.get(field_name)
            if isinstance(value, (datetime.date, datetime.datetime)):
                continue
            FieldTypeValidator.validate(field_name, value, field_def)

    async def validate_payload(self, object_name: str, payload: Dict[str, Any]) -> bool:
        schema = await self.repository.get_schema(object_name)
        if not schema:
            raise ValueError(f"Unknown object: {object_name}")

        for field_name, field_def in schema.fields.items():
            incoming_value = payload.get(field_name)

            # Blank / whitespace-only text counts as missing for required fields.
            if field_def.required and (
                incoming_value is None or (isinstance(incoming_value, str) and incoming_value.strip() == "")
            ):
                raise ValueError(f"Validation Failed: {field_name} is required.")

            if field_name == "Id" and incoming_value is not None:
                FieldTypeValidator.validate_record_id(incoming_value)
                continue

            # 2. Delegate Data Type Constraints
            FieldTypeValidator.validate(field_name, incoming_value, field_def)

        return True

    # Add this method to MetadataSchemaEngine inside foundation/metadata/metadata_schema_engine.py

    @_retry_on_conflict
    async def add_validation_rule(
        self, object_name: str, rule: ValidationRuleDefinition
    ) -> None:
        schema = await self.repository.get_schema(object_name)
        if not schema:
            raise ValueError(f"Object '{object_name}' does not exist.")

        if any(r.rule_id == rule.rule_id for r in schema.validation_rules):
            raise ValueError(f"Validation rule '{rule.rule_id}' already exists on '{object_name}'.")

        # --- SANITISATION GATE: only the normalised condition/message are stored ---
        view = await self._schema_view(object_name)
        rule.rule_id, rule.error_condition_expr, rule.error_message = sanitize_rule(
            rule.rule_id, rule.error_condition_expr, rule.error_message, object_name=object_name, view=view
        )

        schema.validation_rules.append(rule)
        await self.repository.save_schema(schema)
        print(f"[Schema Engine] Added Validation Rule '{rule.rule_id}' to object '{object_name}'")

    @_retry_on_conflict
    async def update_validation_rule(
        self,
        object_name: str,
        rule_id: str,
        error_condition_expr: Optional[str] = None,
        error_message: Optional[str] = None
    ) -> None:
        """Updates an existing validation rule's formula or error message."""
        schema = await self.repository.get_schema(object_name)
        if not schema:
            raise ValueError(f"Object '{object_name}' does not exist.")

        # 1. Locate the specific rule
        target_rule = next((r for r in schema.validation_rules if r.rule_id == rule_id), None)
        if not target_rule:
            raise ValueError(f"Validation rule '{rule_id}' not found on '{object_name}'.")

        # 2. Sanitise the would-be new state first; mutate only if the whole rule is acceptable
        view = await self._schema_view(object_name)
        _, clean_expr, clean_msg = sanitize_rule(
            rule_id,
            error_condition_expr if error_condition_expr is not None else target_rule.error_condition_expr,
            error_message if error_message is not None else target_rule.error_message,
            object_name=object_name, view=view,
        )
        target_rule.error_condition_expr = clean_expr
        target_rule.error_message = clean_msg

        # 3. Save the mutated schema back to the repository
        await self.repository.save_schema(schema)
        print(f"[Schema Engine] Updated Validation Rule '{rule_id}' on '{object_name}'")


    @_retry_on_conflict
    async def delete_validation_rule(self, object_name: str, rule_id: str) -> None:
        schema = await self.repository.get_schema(object_name)
        if not schema:
            raise ValueError(f"Object '{object_name}' does not exist.")
        remaining = [r for r in schema.validation_rules if r.rule_id != rule_id]
        if len(remaining) == len(schema.validation_rules):
            raise ValueError(f"Validation rule '{rule_id}' not found on '{object_name}'.")
        schema.validation_rules = remaining
        await self.repository.save_schema(schema)
        print(f"[Schema Engine] Deleted Validation Rule '{rule_id}' from '{object_name}'")

    @_retry_on_conflict
    async def set_flow_active(self, object_name: str, flow_id: str, active: bool) -> None:
        """Switches a flow on/off. Deliberately does not re-validate the flow, so a legacy flow can still be switched off."""
        schema = await self.repository.get_schema(object_name)
        if not schema:
            raise ValueError(f"Object '{object_name}' does not exist.")
        for f in getattr(schema, "flows", []) or []:
            if (f.get("flow_id") if isinstance(f, dict) else getattr(f, "flow_id", None)) == flow_id:
                if isinstance(f, dict):
                    f["active"] = bool(active)
                else:
                    f.active = bool(active)
                await self.repository.save_schema(schema)
                return
        raise ValueError(f"Flow '{flow_id}' not found on '{object_name}'.")

    @_retry_on_conflict
    async def delete_flow(self, object_name: str, flow_id: str) -> None:
        schema = await self.repository.get_schema(object_name)
        if not schema:
            raise ValueError(f"Object '{object_name}' does not exist.")
        flows = list(getattr(schema, "flows", []) or [])
        remaining = [f for f in flows if (f.get("flow_id") if isinstance(f, dict) else getattr(f, "flow_id", None)) != flow_id]
        if len(remaining) == len(flows):
            raise ValueError(f"Flow '{flow_id}' not found on '{object_name}'.")
        schema.flows = remaining
        await self.repository.save_schema(schema)
        print(f"[Schema Engine] Deleted Flow '{flow_id}' from '{object_name}'")

    # ------------------------------------------------------------------
    # Sanitisation helpers
    # ------------------------------------------------------------------
    async def _schema_view(self, object_name: str, limit: int = 40) -> SchemaView:
        """Fields (and reference targets) of an object and everything it can navigate to."""
        view: SchemaView = {}
        queue = [object_name]
        while queue and len(view) < limit:
            name = queue.pop()
            if name in view:
                continue
            schema = await self.repository.get_schema(name)
            if not schema:
                continue
            view[name] = {fname: field_info(fd) for fname, fd in schema.fields.items()}
            queue.extend(i.target_object for i in view[name].values() if i.target_object)
        return view

    async def _sanitize_field_config(self, object_name: str, schema: ObjectDefinition,
                                     field_name: str, data_type: FieldType, config: Any) -> Any:
        """Returns the sanitised (normalised) config for a field, or raises ExpressionError."""
        if data_type == FieldType.FORMULA:
            cleaned, parsed = sanitize_formula_config(config)
            view = await self._schema_view(object_name)
            view.setdefault(object_name, {})[field_name] = FieldInfo(FieldType.FORMULA)  # allows a clear self-reference error
            check_references(view, object_name, parsed)

            formulas = {}
            for fname, fd in schema.fields.items():
                if fname != field_name and fd.data_type == FieldType.FORMULA and isinstance(fd.config, dict) and "expression" in fd.config:
                    try:
                        formulas[fname] = sanitize_expression(fd.config["expression"], kind="formula")
                    except ExpressionError:
                        continue  # legacy bad formula: surfaced by validate_object_expressions()
            formulas[field_name] = parsed
            detect_formula_cycle(formulas)
            return cleaned

        if data_type == FieldType.PICKLIST:
            return sanitize_picklist_config(config)

        if data_type in (FieldType.CURRENCY, FieldType.NUMBER, FieldType.PERCENT):
            from foundation.core import money
            try:
                return money.check_money_config(data_type.name, config)
            except ValueError as exc:
                raise ExpressionError(str(exc))

        if data_type == FieldType.REFERENCE:
            if not isinstance(config, ReferenceConfig):
                raise ExpressionError("A REFERENCE field needs a target object.")
            check_object_name(config.target_object)
            if config.target_object != object_name and await self.repository.get_schema(config.target_object) is None:
                raise ExpressionError(f"Reference target object '{config.target_object}' does not exist.")
            config.filter_expression = sanitize_filter_expression(config.filter_expression, kind="lookup filter")
            if config.filter_expression:
                # A lookup filter is written against the target object's fields (optionally prefixed with its name)
                # or, for dependent lookups, the owning object's; each name must resolve somewhere.
                parsed = sanitize_expression(config.filter_expression, kind="lookup filter")
                target = config.target_object
                view = await self._schema_view(target)
                for name, extra in ((object_name, await self._schema_view(object_name)),):
                    view.update({k: v for k, v in extra.items() if k not in view})
                problems = []
                for ident in sorted(parsed.identifiers):
                    candidates = [(target, ident[len(target) + 1:] if ident.startswith(target + ".") else ident),
                                  (object_name, ident[len(object_name) + 1:] if ident.startswith(object_name + ".") else ident)]
                    ok = False
                    for start, path in candidates:
                        try:
                            resolve_path(view, start, path); ok = True; break
                        except ExpressionError:
                            continue
                    if not ok:
                        problems.append(f"'{ident}'")
                if problems:
                    raise ExpressionError(f"Lookup filter refers to unknown field(s) {', '.join(problems)} "
                                          f"(not on '{target}' or '{object_name}').")
            return config

        if data_type == FieldType.ROLLUP_SUMMARY:
            if not isinstance(config, RollupConfig):
                raise ExpressionError("A ROLLUP_SUMMARY field needs a rollup configuration.")
            config.filter_expression = sanitize_filter_expression(config.filter_expression, kind="rollup filter")
            child = await self.repository.get_schema(config.child_object)
            if not child:
                raise ExpressionError(f"Rollup child object '{config.child_object}' does not exist.")
            link = child.fields.get(config.relationship_field)
            if not link or link.data_type != FieldType.REFERENCE:
                raise ExpressionError(f"'{config.relationship_field}' on '{config.child_object}' is not a REFERENCE field.")
            if field_info(link).target_object != object_name:
                raise ExpressionError(f"'{config.child_object}.{config.relationship_field}' does not point to '{object_name}'.")
            if config.operation.value != "COUNT":
                if config.target_field not in child.fields:
                    raise ExpressionError(f"Rollup target field '{config.target_field}' does not exist on '{config.child_object}'.")
                tf = child.fields[config.target_field]
                non_numeric = {"STRING", "BOOLEAN", "DATE", "DATETIME", "TIME", "EMAIL", "PHONE", "URL", "GEOLOCATION", "PICKLIST", "REFERENCE"}
                bad = tf.data_type.value in non_numeric
                if tf.data_type == FieldType.FORMULA:
                    rt = str(_cfg_get(tf.config, "return_type") or "").upper()
                    bad = rt in non_numeric - {"STRING"}
                if bad:
                    raise ExpressionError(
                        f"Rollup {config.operation.value} needs a numeric target field, but "
                        f"'{config.child_object}.{config.target_field}' is {tf.data_type.value}.")
            if config.filter_expression:
                parsed_filter = sanitize_expression(config.filter_expression, kind="rollup filter")
                if any("." in ident for ident in parsed_filter.identifiers):
                    raise ExpressionError("A rollup filter can only use fields of the child object itself (no navigation paths).")
                view = await self._schema_view(config.child_object)
                check_references(view, config.child_object, parsed_filter)
            return config

        return config

    async def validate_object_expressions(self, object_name: str) -> List[str]:
        """Re-checks everything already stored on an object. Returns human-readable problems (empty = clean)."""
        schema = await self.repository.get_schema(object_name)
        if not schema:
            return [f"Object '{object_name}' does not exist."]
        problems: List[str] = []
        view = await self._schema_view(object_name)
        formulas = {}
        for fname, fd in schema.fields.items():
            try:
                if fd.data_type == FieldType.FORMULA and isinstance(fd.config, dict) and "expression" in fd.config:
                    _, parsed = sanitize_formula_config(fd.config)
                    check_references(view, object_name, parsed)
                    formulas[fname] = parsed
                elif fd.data_type == FieldType.REFERENCE and isinstance(fd.config, ReferenceConfig):
                    sanitize_filter_expression(fd.config.filter_expression, kind="lookup filter")
                elif fd.data_type == FieldType.ROLLUP_SUMMARY and isinstance(fd.config, RollupConfig):
                    sanitize_filter_expression(fd.config.filter_expression, kind="rollup filter")
            except ExpressionError as exc:
                problems.append(f"{object_name}.{fname}: {exc}")
        try:
            detect_formula_cycle(formulas)
        except ExpressionError as exc:
            problems.append(f"{object_name}: {exc}")
        for rule in schema.validation_rules:
            try:
                sanitize_rule(rule.rule_id, rule.error_condition_expr, rule.error_message, object_name=object_name, view=view)
            except ExpressionError as exc:
                problems.append(f"{object_name} rule {rule.rule_id}: {exc}")
        return problems

    def evaluate_deletion_impact(self, object_name: str) -> List[DependencyNode]:
        dependencies = self.graph_mapper.get_dependencies(object_name)
        if dependencies:
            print(f"[Schema Engine] Evaluated deletion impact for '{object_name}'. Found {len(dependencies)} dependency rule(s).")
        return dependencies

# Make sure to import FlowDefinition at the top:
# from core.schema_types import ..., FlowDefinition
    # async def add_flow_definition(
    #     self, object_name: str, flow_def: 'FlowDefinition'
    # ) -> None:
    #     schema = await self.repository.get_schema(object_name)
    #     if not schema:
    #         raise ValueError(f"Object '{object_name}' does not exist.")
    #
    #     # Ensure the flows array exists (safeguard for older schema versions)
    #     if not hasattr(schema, 'flows'):
    #         schema.flows = []
    #
    #     schema.flows.append(flow_def)
    #     await self.repository.save_schema(schema)
    #     print(f"[Schema Engine] Added Flow '{flow_def.flow_id}' to object '{object_name}'")

    @_retry_on_conflict
    async def upsert_flow_definition(
        self, object_name: str, flow_def: FlowDefinition
    ) -> None:
        """Creates or updates a flow definition on the specified object blueprint."""
        schema = await self.repository.get_schema(object_name)
        if not schema:
            raise ValueError(f"Object '{object_name}' does not exist.")

        sanitize_flow_expressions(flow_def)   # normalises branch conditions / variable formulas in place

        # Structural validation against the live schemas (triggers, functions, fields, required fields, ...).
        schemas = {object_name: schema}
        for ref in referenced_objects(flow_def):
            if ref not in schemas:
                other = await self.repository.get_schema(ref)
                if other is not None:
                    schemas[ref] = other
        known_functions = set(self._flow_function_names()) if self._flow_function_names else None
        validate_flow_definition(flow_def, schemas, known_functions)

        # Ensure the flows array exists
        if not hasattr(schema, 'flows'):
            schema.flows = []

        # 1. Remove the old flow version if it exists
        updated_flows = []
        for f in schema.flows:
            f_id = f.get('flow_id') if isinstance(f, dict) else getattr(f, 'flow_id', None)
            if f_id != flow_def.flow_id:
                updated_flows.append(f)

        # 2. Append the new flow version
        updated_flows.append(flow_def)
        schema.flows = updated_flows

        # 3. Save the mutated schema back to the repository
        await self.repository.save_schema(schema)
        print(f"[Schema Engine] Upserted Flow '{flow_def.flow_id}' on object '{object_name}'")

    async def get_field_type_by_path(self, object_name: str, field_path: str) -> Optional['FieldType']:
        """
        Recursively resolves dot-notation paths (e.g. 'CustomerId.OwnerId.Name')
        to determine the final field's data type.
        """
        parts = field_path.split('.')
        current_obj_name = object_name

        for i, part in enumerate(parts):
            # Fetch the current schema blueprint
            schema = await self.get_object_blueprint(current_obj_name)
            if not schema:
                raise ValueError(f"Object '{current_obj_name}' not found while resolving path '{field_path}'.")

            # Verify the field exists on the current object
            if part not in schema.fields:
                raise ValueError(f"Field '{part}' not found on object '{current_obj_name}'.")

            field_def = schema.fields[part]

            # If this is the final piece of the dot-notation, return its data type
            if i == len(parts) - 1:
                return field_def.data_type

            # If the path continues, this field MUST be a Reference
            if field_def.data_type != FieldType.REFERENCE or not field_def.config:
                raise ValueError(f"Field '{part}' on '{current_obj_name}' is not a reference field. Cannot traverse further.")

            # Traverse to the parent object for the next loop iteration
            # Note: Assuming config is a ReferenceConfig dataclass or dictionary
            if isinstance(field_def.config, dict):
                current_obj_name = field_def.config.get('target_object')
            else:
                current_obj_name = getattr(field_def.config, 'target_object')

        return None

    @_retry_on_conflict
    async def update_field(
        self,
        object_name: str,
        field_name: str,
        required: Optional[bool] = None,
        config: Optional[Any] = None
    ) -> None:
        """Updates an existing field's properties and safely persists the changes."""
        schema = await self.repository.get_schema(object_name)
        if not schema:
            raise ValueError(f"Object '{object_name}' does not exist.")

        if field_name not in schema.fields:
            raise ValueError(f"Field '{field_name}' does not exist on '{object_name}'.")
        field_def = schema.fields[field_name]

        # 1. Update primitive attributes
        if required is not None:
            field_def.required = required

        # 2. Update complex configurations if provided
        if config is not None:
            field_def.config = await self._sanitize_field_config(
                object_name, schema, field_name, field_def.data_type, config
            )
            config = field_def.config

            # If modifying a Reference field, ensure the graph mapper tracks the new relationship
            if field_def.data_type == FieldType.REFERENCE and isinstance(config, ReferenceConfig):
                self.graph_mapper.register_relationship(
                    child_object=object_name,
                    child_field=field_name,
                    target_object=config.target_object,
                    behavior=config.deletion_behavior
                )

        # 3. Save the mutated schema back to the repository
        await self.repository.save_schema(schema)
        print(f"[Schema Engine] Field '{field_name}' updated on '{object_name}'.")

    # async def update_system_layout(
    #     self, object_name: str, layout_name: str, layout_config: Dict[str, Any]
    # ) -> None:
    #     """Updates a default system layout (e.g., list, kanban, detail) in view_mappings."""
    #     schema = await self.repository.get_schema(object_name)
    #     print(f"DEBUG 2A [Engine]: Schema loaded. view_mappings: {getattr(schema, 'view_mappings', 'MISSING')}")
    #     if not schema:
    #         raise ValueError(f"Object '{object_name}' does not exist.")

    #     # Ensure the dictionary exists

    #     if not hasattr(schema, 'view_mappings'):
    #         schema.view_mappings = {}

    #     # Update the layout blueprint
    #     schema.view_mappings[layout_name] = layout_config

    #     print(f"DEBUG 2B [Engine]: Schema mutated. view_mappings keys now: {list(schema.view_mappings.keys())}")
    #     await self.repository.save_schema(schema)
    #     print(f"[Schema Engine] Updated system layout '{layout_name}' on '{object_name}'.")


    @_retry_on_conflict
    async def update_system_layout(
        self, object_name: str, layout_name: str, layout_config: Dict[str, Any]
    ) -> None:
        """Updates a default system layout (e.g., list, kanban, detail) in view_mappings."""
        schema = await self.repository.get_schema(object_name)
        if not schema:
            raise ValueError(f"Object '{object_name}' does not exist.")

        # Sanitisation gate: the layout name must be one the frontend can render, the configuration is bounded and
        # markup-free, and the fields it lists must exist.
        check_layout_name(layout_name)
        sanitize_ui_config(layout_config, what=f"'{layout_name}' layout")
        check_layout_fields(layout_config, schema.fields.keys(), what=f"'{layout_name}' layout")

        # Ensure the dictionary exists
        if not hasattr(schema, 'view_mappings'):
            schema.view_mappings = {}

        # Update the layout blueprint directly
        schema.view_mappings[layout_name] = layout_config

        await self.repository.save_schema(schema)
        print(f"[Schema Engine] Updated system layout '{layout_name}' on '{object_name}'.")

    @_retry_on_conflict
    async def upsert_custom_view(
        self,
        object_name: str,
        view_id: str,
        tab_label: Optional[str],
        view_type: Optional[str],
        visible_to_roles: Optional[List[str]],
        view_config: Dict[str, Any]
    ) -> None:
        """Creates or updates a customized user view in saved_views."""
        schema = await self.repository.get_schema(object_name)


        if not schema:
            raise ValueError(f"Object '{object_name}' does not exist.")

        # Sanitisation gate (the label is rendered into the navigation, the config by the view renderer).
        check_view_id(view_id)
        if view_type is not None:
            check_layout_name(view_type)
        if tab_label is not None:
            tab_label = sanitize_label(tab_label, what="view label")
        if visible_to_roles is not None:
            visible_to_roles = sanitize_capabilities(visible_to_roles)          # same shape: a short list of plain names
        sanitize_ui_config(view_config, what="view configuration")
        clash = sorted(RESERVED_VIEW_KEYS & set(view_config))
        if clash:
            raise ValueError(f"The view configuration may not set {', '.join(clash)}; use the dedicated parameters.")
        check_layout_fields(view_config, schema.fields.keys(), what="view")

        # Ensure the array exists
        if not hasattr(schema, 'saved_views'):
            schema.saved_views = []

        # 1. Look for an existing view
        target_view = next(
            (v for v in schema.saved_views if (isinstance(v, dict) and v.get('view_id') == view_id) or (hasattr(v, 'view_id') and getattr(v, 'view_id') == view_id)),
            None
        )

        if target_view:
            # 2. Update existing view (Handling dicts natively based on JSON blueprint)
            if isinstance(target_view, dict):
                target_view.update(view_config)
                if tab_label: target_view['tab_label'] = tab_label
                if view_type: target_view['view_type'] = view_type
                if visible_to_roles is not None: target_view['visible_to_roles'] = visible_to_roles
        else:
            # 3. Create a brand new view
            new_view = {
                "view_id": view_id,
                "tab_label": tab_label,
                "view_type": view_type,
                "visible_to_roles": visible_to_roles or [],
                **view_config
            }
            schema.saved_views.append(new_view)

        await self.repository.save_schema(schema)
        print(f"[Schema Engine] Upserted custom view '{view_id}' on '{object_name}'.")

    @_retry_on_conflict
    async def update_object_capabilities(self, object_name: str, capabilities: List[str]) -> None:
        """Updates the root-level capabilities (e.g., audit_trail, file_attachments) for an object."""
        schema = await self.repository.get_schema(object_name)
        if not schema:
            raise ValueError(f"Object '{object_name}' does not exist.")

        capabilities = sanitize_capabilities(capabilities)

        # Bind the capabilities array to the root schema object
        schema.capabilities = capabilities
         
        # Save the mutated schema back to the repository
        await self.repository.save_schema(schema)
        print(f"[Schema Engine] Updated capabilities on '{object_name}': {capabilities}")


    @_retry_on_conflict
    async def delete_field(self, object_name: str, field_name: str) -> None:
        """
        Phase-Gated Field Deletion:
        1. Validates field existence and the is_system gate.
        2. Refuses if ANYTHING still depends on the field: formulas (also on other objects, through
           navigation paths), validation rules, lookup filters, rollups, flows.
        3. Cleans up the relationship graph, the stored values and the profile grants of the field.
        """
        schema = await self.repository.get_schema(object_name)
        if not schema:
            raise ValueError(f"Object '{object_name}' does not exist.")

        field_def = schema.fields.get(field_name)
        if not field_def:
            raise ValueError(f"Field '{field_name}' does not exist on '{object_name}'.")
        if field_def.is_system:
            raise ValueError(f"Cannot delete foundational system field: {field_name}.")

        schemas = {s.object_name: s for s in await self.repository.get_all_schemas()}
        schemas[object_name] = schema
        dependents = field_dependents(schemas, object_name, field_name)
        if dependents:
            raise ValueError(
                f"Cannot delete field '{object_name}.{field_name}': it is still used by {'; '.join(dependents)}. "
                f"Remove those dependencies first.")

        if field_def.data_type == FieldType.REFERENCE:
            self.graph_mapper.unregister_relationship(child_object=object_name, child_field=field_name)

        del schema.fields[field_name]
        # Layout / view references would point at a field that no longer exists.
        if isinstance(getattr(schema, "view_mappings", None), dict):
            schema.view_mappings = self._strip_field_from_views(schema.view_mappings, field_name)
        await self.repository.save_schema(schema)
        # Stored values and grants of the removed field must not outlive it (they would reappear, wrongly typed,
        # if a field of the same name is created later).
        await self.repository.purge_field_residue(object_name, field_name)
        print(f"[Schema Engine] Field '{field_name}' successfully deleted from '{object_name}'.")

    @staticmethod
    def _strip_field_from_views(node: Any, field_name: str) -> Any:
        """Removes ``field_name`` from any list of field names inside a view/layout structure."""
        if isinstance(node, dict):
            return {k: MetadataSchemaEngine._strip_field_from_views(v, field_name) for k, v in node.items()}
        if isinstance(node, list):
            return [MetadataSchemaEngine._strip_field_from_views(v, field_name) for v in node if v != field_name]
        return node

    async def delete_object(self, object_name: str) -> None:
        """
        Phase-Gated Object Deletion:
        1. Analyzes incoming dependencies (who relies on this object).
        2. Blocks deletion if protected by RESTRICT referential integrity rules.
        3. Unregisters outgoing dependencies from the Graph.
        4. Executes a physical schema wipe.
        """
        schema = await self.repository.get_schema(object_name)
        if not schema:
            raise ValueError(f"Object '{object_name}' does not exist.")

        # 1. IMPACT ANALYSIS: everything outside the object that still depends on it
        #    (reference fields of ANY deletion behaviour, rollups over it, flows writing to it, ...).
        schemas = {s.object_name: s for s in await self.repository.get_all_schemas()}
        dependents = object_dependents(schemas, object_name)
        if dependents:
            raise ValueError(
                f"Cannot delete object '{object_name}': it is still used by {'; '.join(dependents)}. "
                f"Remove those dependencies first.")

        # 2. Legacy RESTRICT gate (kept: the in-memory graph may know relationships the scan cannot see)
        restrictive_deps = [dep for dep in self.evaluate_deletion_impact(object_name) if dep.behavior == DeletionBehavior.RESTRICT
                            and dep.child_object != object_name]
        if restrictive_deps:
            dep_list = ", ".join([f"{d.child_object}.{d.child_field}" for d in restrictive_deps])
            raise ValueError(
                f"Cannot delete object '{object_name}'. It is protected by RESTRICT dependencies "
                f"from the following fields: {dep_list}. You must delete those fields first.")

        # 3. GRAPH SYNC: Unregister all outgoing relationships (where this object is the child)
        self.graph_mapper.unregister_object(child_object=object_name)

        # 4. PERSIST WIPE
        await self.repository.delete_schema(object_name)
        print(f"[Schema Engine] Object '{object_name}' successfully wiped from system.")
