import contextvars
import datetime
import re
from typing import List, Dict, Any

from runtime.actionpipeline.runtime_types import SaveResult, DeleteResult
from runtime.context.context_models import RequestContext
from runtime.context.bulkification_splitter import BulkificationSplitter
from runtime.actionpipeline.database_transaction import DatabaseTransactionManager
from foundation.metadata.metadata_schema_engine import MetadataSchemaEngine
from foundation.security.security_policy_core import SecurityPolicyCore

# # Import Stage Processors
from runtime.actionpipeline.stages.fk_validator import ForeignKeyValidator
from runtime.actionpipeline.stages.cascade_engine import CascadeDeletionEngine
from runtime.actionpipeline.stages.fls_processor import FieldSecurityProcessor
from runtime.actionpipeline.stages.hook_broadcaster import HookBroadcaster
from runtime.actionpipeline.stages.formula_evaluator import FormulaEvaluatorEngine
# from runtime.actionpipeline.stages.workflow_engine import CrossObjectWorkflowEngine
from runtime.actionpipeline.stages.validation_stage import UserValidationRulesStage
from runtime.actionpipeline.stages.configurable_flow_engine import ConfigurableFlowEngine
from runtime.actionpipeline.stages.id_generator import EnterpriseIDGenerator
from runtime.actionpipeline.stages.flow_executor import ObjectFlowExecutor
from runtime.actionpipeline.stages.rollup_engine import RollupSummaryEngine

from runtime.shared.context_builder import ExpressionContextBuilder
from runtime.events.event_bus import EventBus

# A flow that modifies/creates records re-enters the pipeline, and so does a rollup updating its parent.
# Without a bound, a flow that re-triggers itself (or two flows that create each other's records) recurses
# until the process runs out of memory. Nesting deeper than this is always a configuration mistake.
MAX_SAVE_DEPTH = 8
_save_depth: "contextvars.ContextVar[int]" = contextvars.ContextVar("erp_save_depth", default=0)


class ActionPipelineOrchestrator:
    """
    Lightweight Orchestrator delegating pipeline stages to modular handlers:
    Formula Evaluation, FK Validation, FLS Stripping, DB Writes, Cross-Object Workflows,
    Cascades, and Event Hooks.
    """

    def __init__(
        self,
        schema_engine: MetadataSchemaEngine,
        security_core: SecurityPolicyCore,
        db_manager: DatabaseTransactionManager,
        event_bus: EventBus,
        context_builder: ExpressionContextBuilder
    ):
        self.schema_engine = schema_engine
        self.security_core = security_core
        self.db = db_manager
        self.event_bus = event_bus
        self.context_builder = context_builder

        # Initialize Pipeline Stage Handlers
        self.formula_evaluator = FormulaEvaluatorEngine(schema_engine)
        self.validation_stage = UserValidationRulesStage(schema_engine, context_builder)
        self.fk_validator = ForeignKeyValidator(schema_engine, db_manager.db_adapter)
        self.cascade_engine = CascadeDeletionEngine(schema_engine, db_manager.db_adapter)
        self.fls_processor = FieldSecurityProcessor(security_core)
        self.flow_engine = ConfigurableFlowEngine(db_manager.db_adapter)
        self.hooks = HookBroadcaster()
        self.id_generator = EnterpriseIDGenerator(db_manager.db_adapter)
        self.object_flow_executor = ObjectFlowExecutor(self.flow_engine)
        self.rollup_engine = RollupSummaryEngine(schema_engine, db_manager.db_adapter)

    # --- SAVE MUTATION PIPELINE ---
    async def execute_save(
        self,
        object_name: str,
        payloads: List[Dict[str, Any]],
        context: RequestContext,
        allow_partial_success: bool = False
    ) -> List[SaveResult]:
        results: List[SaveResult] = []
        chunks = BulkificationSplitter.chunk_payloads(payloads, chunk_size=200)

        for chunk_index, chunk in enumerate(chunks):
            print(f"\n[Pipeline] Processing Save Chunk {chunk_index + 1}/{len(chunks)}")
            tx_id = await self.db.begin_transaction(context.user.tenant_id)

            try:
                chunk_results = await self._process_save_chunk(object_name, chunk, context, tx_id)
                failed_records = [r for r in chunk_results if not r.success]
                if failed_records and not allow_partial_success:
                    # Extract the exact validation errors so the router can return them
                    error_messages = " | ".join([err for r in failed_records for err in r.errors])
                    raise Exception(f"Transaction Rolled Back. Details: {error_messages}")

                await self.db.commit(tx_id)
                results.extend(chunk_results)

                # # BROADCAST TO EVENT BUS (POST-COMMIT) - NOW WITH EXCEPTION HANDLING
                successful_records = [r for r in chunk_results if r.success]
                if successful_records:
                    try:
                        self.event_bus.publish(
                            topic="ON_RECORD_SAVE",
                            object_name=object_name,
                            tenant_id=context.user.tenant_id,
                            user_id=context.user.user_id,
                            payload=successful_records
                        )
                    
                        self.hooks.broadcast("AFTER_COMMIT_ASYNC", object_name, successful_records)
                    except Exception as hook_err:
                        print(f"[Pipeline Warning] Post-commit hook failed, but data was saved: {hook_err}")

            except Exception as e:
                await self.db.rollback(tx_id, str(e))
                for p in chunk:
                    results.append(SaveResult(record_id=p.get('Id'), success=False, errors=[str(e)]))
            finally:
                await self.db.ensure_closed(tx_id)      # also covers cancellation, which `except Exception` does not

        return results

    async def _process_save_chunk(
        self,
        object_name: str,
        chunk: List[Dict[str, Any]],
        context: RequestContext,
        tx_id: str
    ) -> List[SaveResult]:
        """Depth-guarded entry point: flows and rollups re-enter here, so the nesting must be bounded."""
        depth = _save_depth.get()
        if depth >= MAX_SAVE_DEPTH:
            raise RuntimeError(
                f"Maximum nested save depth ({MAX_SAVE_DEPTH}) exceeded while saving '{object_name}': "
                f"a flow or rollup is re-triggering itself (directly or through other objects).")
        token = _save_depth.set(depth + 1)
        try:
            return await self._process_save_chunk_inner(object_name, chunk, context, tx_id)
        finally:
            _save_depth.reset(token)

    @staticmethod
    def _sanitize_incoming_payload(object_name: str, blueprint, payload: Dict[str, Any]) -> None:
        """
        Input hygiene on the CLIENT-SUPPLIED keys (runs before the stored record is merged in):
        * keys the object does not declare are refused (they would bypass every type/security check and
          resurface, wrongly typed, if a field of that name is created later);
        * a blank string in a non-text field means "no value": it is stored as null, not as "".
        """
        unknown = sorted(str(k) for k in payload if k not in blueprint.fields)
        if unknown:
            raise ValueError(f"Unknown field(s) on '{object_name}': {', '.join(unknown[:5])}"
                             f"{' (+%d more)' % (len(unknown) - 5) if len(unknown) > 5 else ''}.")
        for fname, fdef in blueprint.fields.items():
            v = payload.get(fname)
            if isinstance(v, str) and v.strip() == "" and fdef.data_type.value != "STRING":
                payload[fname] = None

    async def _process_save_chunk_inner(
        self,
        object_name: str,
        chunk: List[Dict[str, Any]],
        context: RequestContext,
        tx_id: str
    ) -> List[SaveResult]:
        results = []

        # # Stage 1: Object-Level Security Check
        if context.mode == 'USER':
            # Determine required permissions based on payload contents
            requires_create = any('Id' not in p for p in chunk)
            requires_update = any('Id' in p for p in chunk)

            if requires_create:
                if not await self.security_core.has_object_access(context.user.user_id, object_name, 'CREATE'):
                    raise PermissionError(f"User '{context.user.user_id}' lacks CREATE permissions on '{object_name}'")

            if requires_update:
                if not await self.security_core.has_object_access(context.user.user_id, object_name, 'UPDATE'):
                    raise PermissionError(f"User '{context.user.user_id}' lacks UPDATE permissions on '{object_name}'")

        # # Fetch the blueprint ONCE per chunk
        blueprint = await self.schema_engine.get_object_blueprint(object_name)

        # --- NEW: GATHER ALL EXPRESSIONS UPFRONT ---
        all_expressions = []
        if blueprint.validation_rules:
            all_expressions.extend([rule.error_condition_expr for rule in blueprint.validation_rules])

        for field_def in blueprint.fields.values():
            if isinstance(field_def.config, dict) and "expression" in field_def.config:
                all_expressions.append(field_def.config["expression"])
        # -------------------------------------------

        # --- GATHER PLATFORM SYSTEM FIELDS ---
        system_fields = []
        for field_name, field_def in blueprint.fields.items():
            if field_def.data_type.value == 'REFERENCE' and field_def.config:
                rel_type = getattr(field_def.config, 'relationship_type', None)
                if rel_type and rel_type.value == 'MASTER_DETAIL':
                    nav_property_name = field_name[:-2] if field_name.endswith("Id") else field_name
                    system_fields.append(f"{nav_property_name}.OwnerId")

            # # 2. NEW: Gather Lookup Filter dependencies
            # Lookup (REFERENCE) filters only: a rollup's filter refers to the CHILD object's fields and
            # must not be resolved against this object (it made every save of the parent fail).
            filter_expr = getattr(field_def.config, 'filter_expression', None) if field_def.data_type.value == 'REFERENCE' else None
            if filter_expr:
                all_expressions.append(filter_expr)


        # --- NEW: FIND EXTERNAL ID FIELDS ---
        external_id_fields = [
            fname for fname, fdef in blueprint.fields.items() 
            if getattr(fdef, 'is_external_id', False)
        ]

        for payload in chunk:


            # --- NEW: UPSERT RESOLUTION ---
            # If the payload doesn't have an internal 'Id', check if it has an External ID
            if 'Id' not in payload:
                for ext_field in external_id_fields:
                    if ext_field in payload:
                        ext_val = payload[ext_field]
                        # Look it up in the database
                        existing = await self.db.lookup_by_external_id(
                            object_name, ext_field, str(ext_val), context.user.tenant_id, tx_id
                        )
                        if existing:
                            # Attach the internal ID so the rest of the pipeline performs an UPDATE
                            payload['Id'] = existing['Id']
                            print(f"[Migration] UPSERT: Mapped {ext_field} '{ext_val}' to internal Id '{existing['Id']}'")
                            break # Found it, stop searching external fields

                        
            # # Stage 1.5: Enterprise Dual-ID Generation
            record_id = await self.id_generator.generate(object_name, payload)

            # Each record is atomic on its own: if any later stage (validation, a flow, a rollup...) fails, everything
            # this record already wrote - including its audit entry - is undone, so a record reported as failed
            # is never left half-saved in the transaction that other records go on to commit.
            savepoint = await self.db.savepoint(tx_id)
            try:
                # # Fetch existing base record
                existing_record = await self.db.db_adapter.get_record_by_id(object_name, record_id, context.user.tenant_id, tx_id=tx_id)

                # --- ARCHITECTURE PURE: OWNERSHIP TRANSFER GUARDRAIL ---
                if existing_record and 'OwnerId' in payload:
                    old_owner = existing_record.get('OwnerId')
                    new_owner = payload['OwnerId']

                    if old_owner and old_owner != new_owner:
                        if context.mode == 'USER':
                            # # Delegate strictly to the Security Core
                            if not await self.security_core.has_record_access(context.user.user_id, object_name, record_id, 'TRANSFER'):
                                raise PermissionError(f"User '{context.user.user_id}' lacks TRANSFER rights for record '{record_id}'.")

                # --- ARCHITECTURE PURE: STRICT OWNERSHIP ASSIGNMENT ---
                if not existing_record and 'OwnerId' in blueprint.fields:
                    if context.mode == 'USER':
                        # # Force the creator to be the owner, ignoring malicious payload injections
                        payload['OwnerId'] = context.user.user_id
                    elif 'OwnerId' not in payload:
                        # # If System mode creates a record without an owner, default to the system caller
                        payload['OwnerId'] = context.user.user_id

                # --- NEW: ENFORCE RECORD-LEVEL SECURITY (RLS) ON UPDATE ---
                if existing_record and context.mode == 'USER' and getattr(blueprint, 'enable_rls', True):
                    if not await self.security_core.has_record_access(context.user.user_id, object_name, record_id, 'EDIT'):
                        raise PermissionError(f"User '{context.user.user_id}' lacks access to edit record '{record_id}'")

                # --- COMPUTED FIELDS ARE ENGINE-OWNED ---
                # Rollup values are maintained by the rollup engine, which saves in SYSTEM mode.
                # Dependent formulas trust them (e.g. PaymentStatus is derived from AmountPaid), so a
                # client-supplied rollup value would forge the result. USER-mode values are dropped and
                # the stored value is kept by the hydration step below. (Formula fields are always
                # recomputed, so a client-supplied formula value is already overwritten.)
                if context.mode == 'USER':
                    for _fname, _fdef in blueprint.fields.items():
                        if _fdef.data_type.value == 'ROLLUP_SUMMARY':
                            payload.pop(_fname, None)

                # --- INPUT HYGIENE (client keys only; must run before hydration merges the stored record in) ---
                self._sanitize_incoming_payload(object_name, blueprint, payload)

                # --- NEW: ENTERPRISE PAYLOAD HYDRATION ---
                # # If this is a partial update, fill in the missing fields using the existing database record
                # This ensures the MetadataSchemaEngine receives a complete record for validation
                if existing_record:
                    for key, value in existing_record.items():
                        if key not in payload:
                            payload[key] = value

                # Reject malformed values up front, before flows, formulas and context building see them.
                await self.schema_engine.validate_input_types(object_name, payload, blueprint)

                # --- NEW: ELEVATE TO SYSTEM CONTEXT SAFELY ---
                # Clone the context to prevent cross-record race conditions
                system_context = context.switch_mode('SYSTEM')

                hydrated_context = await self.context_builder.build_context(
                    object_name, all_expressions, payload, existing_record, system_context, system_fields=system_fields, tx_id=tx_id
                )



                # --- NEW: MASTER-DETAIL SECURITY INHERITANCE ---
                # Silently copy the Master's OwnerId to the Detail record before saving
                for field_name, field_def in blueprint.fields.items():
                    if field_def.data_type.value == 'REFERENCE' and field_def.config:
                        rel_type = getattr(field_def.config, 'relationship_type', None)
                        if rel_type and rel_type.value == 'MASTER_DETAIL':
                            # Convention over Configuration: "CustomerId" -> "Customer"
                            nav_property_name = field_name[:-2] if field_name.endswith("Id") else field_name

                            parent_record = hydrated_context.get(nav_property_name, {})
                            if parent_record and 'OwnerId' in parent_record:
                                payload['OwnerId'] = parent_record['OwnerId']


                # Create a closure bound to the exact same Postgres connection
                async def transactional_save(object_name, payloads, context, allow_partial_success=False):
                    return await self._process_save_chunk(object_name, payloads, context, tx_id)


                # Stage 5.5: Execute Flows BEFORE Physical Save
                await self.object_flow_executor.execute(
                    blueprint, object_name, payload, existing_record, context,
                    hydrated_context=hydrated_context,
                    execution_phase="BEFORE_SAVE", internal_save_fn=transactional_save
                )

                # --- AUTO-SERIALIZE DATES FOR SCHEMA VALIDATION ---
                for key, val in list(payload.items()):
                    if isinstance(val, datetime.datetime):
                        payload[key] = val.strftime('%Y-%m-%dT%H:%M:%SZ')
                    elif isinstance(val, datetime.date):
                        payload[key] = val.strftime('%Y-%m-%d')


                # Stage 2: Formula & Dynamic Expression Evaluation (Passed Hydrated Context)
                await self.formula_evaluator.evaluate_formulas(object_name, payload, hydrated_context)

                print(f"5. [Pipeline] Final state passed to validation: {payload}")
                print(f"-------------------\n")
                # Stage 3: Schema Payload Validation
                await self.schema_engine.validate_payload(object_name, payload)

                # Stage 3.5: User Validation Rules Check (Passed Hydrated Context)
                await self.validation_stage.validate(object_name, payload, hydrated_context, context)

                # Stage 4: Foreign Key Integrity Check
                await self.fk_validator.validate(object_name, payload, context.user.tenant_id, hydrated_context, tx_id=tx_id)

                # Stage 5: Field-Level Security Stripping
                if context.mode == 'USER':
                    await self.fls_processor.enforce(object_name, payload, context.user.user_id)

                # Stage 6: Before Save Hooks
                self.hooks.broadcast("BEFORE_SAVE", object_name, payload)

                # --- NEW: SYSTEM AUDIT FIELDS INJECTION ---
                current_time = datetime.datetime.now(datetime.timezone.utc).isoformat()
                # If the record is new (doesn't exist in DB yet)
                if not existing_record:
                    payload['CreatedDate'] = current_time
                    payload['CreatedById'] = context.user.user_id
                else:
                    # Preserve existing creation data
                    payload['CreatedDate'] = existing_record.get('CreatedDate')
                    payload['CreatedById'] = existing_record.get('CreatedById')

                # Always stamp modification data
                payload['SystemModstamp'] = current_time
                payload['LastModifiedDate'] = current_time
                payload['LastModifiedById'] = context.user.user_id

                # Stage 7: Physical Storage Write & Temporal Ledger Logging
                await self.db.physical_save(tx_id, context.user.tenant_id, context.user.user_id, object_name, payload)

                # --- ARCHITECTURE FIX: RECURSIVE PARENT CASCADE ---
                # Create a closure that sends the parent back to the TOP of the pipeline
                # in SYSTEM mode so formulas and cross-object flows re-evaluate.
                async def recursive_parent_save(tx_id, tenant_id, actor_id, object_name, payload):
                    # Elevate the context to SYSTEM so rollups bypass user validation blocks
                    cascade_context = context.switch_mode('SYSTEM')

                    # Send it back through the pipeline chunk processor. A failed parent update must fail the
                    # child's save too (its savepoint is rolled back) - never leave parent and child disagreeing.
                    parent_results = await self._process_save_chunk(object_name, [payload], cascade_context, tx_id)
                    failed = [r for r in parent_results if not r.success]
                    if failed:
                        raise RuntimeError(f"Updating rollup on '{object_name}' failed: {'; '.join(failed[0].errors)[:300]}")

                # # NEW Stage 7.25: Execute Materialized Rollup Summaries
                await self.rollup_engine.execute(
                    child_object_name=object_name,
                    child_payloads=[payload],
                    tenant_id=context.user.tenant_id,
                    user_id=context.user.user_id,
                    tx_id=tx_id,
                    physical_save_fn=recursive_parent_save,
                    previous_payloads=[existing_record] if existing_record else None
                )

                # Stage 7.5: Execute Flows AFTER Physical Save (Cross-Object DML)
                # Pass the successfully saved record as the payload
                # Create a closure bound to the exact same Postgres connection
                # async def transactional_save(object_name, payloads, context, allow_partial_success=False):
                #     return await self._process_save_chunk(object_name, payloads, context, tx_id)

                await self.object_flow_executor.execute(
                    blueprint, object_name, payload, existing_record, context,
                    hydrated_context=hydrated_context,
                    execution_phase="AFTER_SAVE",
                    internal_save_fn=transactional_save
                )

                # Stage 8: After Save Hooks
                self.hooks.broadcast("AFTER_SAVE", object_name, payload)

                await self.db.release_savepoint(tx_id, savepoint)
                results.append(SaveResult(record_id=record_id, success=True))

            except Exception as e:
                print(f"[Pipeline Error] Record '{record_id}' save failed: {str(e)[:300]}")
                try:
                    await self.db.rollback_to_savepoint(tx_id, savepoint)
                except Exception as rb_err:       # connection lost: the outer transaction rollback will clean up
                    print(f"[Pipeline Warning] savepoint rollback failed: {rb_err}")
                msg = str(e)
                if "Maximum nested save depth" in msg:
                    # Every level of a loop wraps the previous error in another "Flow failed ...: [...]"; keep just the cause.
                    m = re.search(r"Maximum nested save depth \(\d+\) exceeded while saving '[^']{1,80}'", msg)
                    msg = ("Flow or rollup loop detected - " + (m.group(0) if m else "maximum nested save depth exceeded")
                           + ": a flow or rollup is re-triggering itself.")
                results.append(SaveResult(record_id=record_id, success=False, errors=[msg]))

        return results

    # --- DELETE PIPELINE & CASCADE ENGINE ---
    async def execute_delete(
        self,
        object_name: str,
        record_ids: List[str],
        context: RequestContext
    ) -> List[DeleteResult]:
        results: List[DeleteResult] = []
        tx_id = await self.db.begin_transaction(context.user.tenant_id)

        try:
            if context.mode == 'USER':
                if not await self.security_core.has_object_access(context.user.user_id, object_name, 'DELETE'):
                    raise PermissionError(f"User '{context.user.user_id}' lacks DELETE permissions on '{object_name}'")

            for record_id in record_ids:
                if context.mode == 'USER':
                    if not await self.security_core.has_record_access(context.user.user_id, object_name, record_id, 'EDIT'):
                        raise PermissionError(f"User '{context.user.user_id}' lacks access to delete record '{record_id}'")

                # Remember the record: its parents' rollups must be recomputed once it is gone.
                doomed = await self.db.db_adapter.get_record_by_id(object_name, record_id, context.user.tenant_id, tx_id=tx_id)

                await self.cascade_engine.process_cascades(
                    object_name, record_id, context, tx_id, self.db.physical_save, self.db.physical_delete
                )

                await self.db.physical_delete(tx_id, context.user.tenant_id, context.user.user_id, object_name, record_id)

                if doomed:
                    async def parent_save(tx_id, tenant_id, actor_id, object_name, payload):
                        res = await self._process_save_chunk(object_name, [payload], context.switch_mode('SYSTEM'), tx_id)
                        failed = [r for r in res if not r.success]
                        if failed:
                            raise RuntimeError(f"Updating rollup on '{object_name}' failed: {'; '.join(failed[0].errors)[:300]}")

                    await self.rollup_engine.execute(
                        child_object_name=object_name, child_payloads=[doomed],
                        tenant_id=context.user.tenant_id, user_id=context.user.user_id,
                        tx_id=tx_id, physical_save_fn=parent_save)
                results.append(DeleteResult(record_id=record_id, success=True))

            await self.db.commit(tx_id)

        except Exception as e:
            await self.db.rollback(tx_id, str(e))
            for rid in record_ids:
                results.append(DeleteResult(record_id=rid, success=False, errors=[str(e)]))
        finally:
            await self.db.ensure_closed(tx_id)

        return results
