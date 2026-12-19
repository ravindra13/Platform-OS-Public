from typing import List, Dict, Any, Optional, Set, Tuple
from foundation.metadata.metadata_schema_engine import MetadataSchemaEngine
from foundation.core.schema_types import FieldType
from foundation.expressions.expression_evaluator import ExpressionEvaluator


def _cfg(config: Any, key: str):
    if config is None:
        return None
    return config.get(key) if isinstance(config, dict) else getattr(config, key, None)


def _op_value(op: Any) -> Any:
    return op.value if hasattr(op, "value") else op


class RollupSummaryEngine:
    """Recalculates materialized rollup summaries on parent records when child records are modified."""

    def __init__(self, schema_engine: MetadataSchemaEngine, db_adapter: Any):
        self.schema_engine = schema_engine
        self.db_adapter = db_adapter

    async def execute(
        self,
        child_object_name: str,
        child_payloads: List[Dict[str, Any]],
        tenant_id: str,
        user_id: str,
        tx_id: str,
        physical_save_fn,
        previous_payloads: Optional[List[Dict[str, Any]]] = None
    ) -> None:
        """
        ``child_payloads`` are the child records as they are NOW (saved, or just deleted);
        ``previous_payloads`` are what they were before an update. A child that moved to another parent
        affects BOTH parents: the new one gained a row, the old one lost it.
        """
        # # 1. Inspect the child's schema for any Reference (Lookup/Master-Detail) fields
        child_schema = await self.schema_engine.get_object_blueprint(child_object_name)
        if not child_schema:
            return

        reference_fields = {
            f_name: f_def for f_name, f_def in child_schema.fields.items()
            if f_def.data_type == FieldType.REFERENCE and f_def.config
        }
        if not reference_fields:
            return

        # # 2. Check if the targets of those references have Rollup Summary fields
        for ref_field_name, ref_field_def in reference_fields.items():
            target_parent_obj = _cfg(ref_field_def.config, 'target_object')
            if not target_parent_obj:
                continue

            parent_schema = await self.schema_engine.get_object_blueprint(target_parent_obj)
            if not parent_schema:
                continue

            rollup_fields = []
            for p_fname, p_fdef in parent_schema.fields.items():
                if p_fdef.data_type == FieldType.ROLLUP_SUMMARY and p_fdef.config:
                    if _cfg(p_fdef.config, 'child_object') == child_object_name \
                            and _cfg(p_fdef.config, 'relationship_field') == ref_field_name:
                        rollup_fields.append((p_fname, p_fdef))

            if not rollup_fields:
                continue

            # # 3. Which parents are affected: where the children are now AND where they were before
            affected_parent_ids: Set[str] = {p.get(ref_field_name) for p in child_payloads if p.get(ref_field_name)}
            for prev in previous_payloads or []:
                old_parent = prev.get(ref_field_name)
                if old_parent and old_parent not in affected_parent_ids and \
                        any(p.get(ref_field_name) != old_parent for p in child_payloads):
                    affected_parent_ids.add(old_parent)

            # # 4. Calculate new totals and update parents (sorted: a stable lock order avoids deadlocks)
            for parent_id in sorted(affected_parent_ids):
                # Lock the parent row first: concurrent children of one parent are recomputed one after the
                # other, each seeing the previous one's committed rows (otherwise totals silently lose updates).
                lock = getattr(self.db_adapter, "lock_record", None)
                if lock:
                    await lock(target_parent_obj, parent_id, tenant_id, tx_id)

                parent_update_payload = {"Id": parent_id}
                for p_fname, p_fdef in rollup_fields:
                    parent_update_payload[p_fname] = await self._compute(
                        p_fdef, child_object_name, ref_field_name, parent_id, tenant_id, tx_id)

                await physical_save_fn(
                    tx_id=tx_id,
                    tenant_id=tenant_id,
                    actor_id=user_id,
                    object_name=target_parent_obj,
                    payload=parent_update_payload
                )

    async def _compute(self, p_fdef, child_object: str, ref_field: str, parent_id: str, tenant_id: str, tx_id: str):
        op_str = _op_value(_cfg(p_fdef.config, 'operation'))
        target_fld = _cfg(p_fdef.config, 'target_field')
        flt = _cfg(p_fdef.config, 'filter_expression')

        if not flt:
            return await self.db_adapter.calculate_rollup(
                tenant_id=tenant_id, child_object=child_object, parent_field_name=ref_field,
                parent_id=parent_id, operation=op_str, target_field=target_fld, tx_id=tx_id)

        # Filtered rollup: the filter is an expression over the child's own fields, so it is evaluated per child row.
        children = await self.db_adapter.list_child_records(tenant_id, child_object, ref_field, parent_id, tx_id)
        kept = [c for c in children if self._matches(flt, c)]
        if op_str == 'COUNT':
            return float(len(kept))
        nums = [float(c[target_fld]) for c in kept
                if isinstance(c.get(target_fld), (int, float)) and not isinstance(c.get(target_fld), bool)]
        if not nums:
            return 0.0
        return float({'SUM': sum, 'MIN': min, 'MAX': max}[op_str](nums))

    @staticmethod
    def _matches(expression: str, child: Dict[str, Any]) -> bool:
        try:
            return bool(ExpressionEvaluator.evaluate(expression, dict(child)))
        except Exception as exc:
            raise ValueError(f"Rollup filter '{expression}' failed on child '{child.get('Id')}': {exc}")
