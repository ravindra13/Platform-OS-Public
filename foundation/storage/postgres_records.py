import json
from typing import Any, Dict, List, Optional
from foundation.storage.sql_compiler import PostgresJsonbCompiler, ParamBag, build_predicate
from foundation.core.query_types import AbstractQuery
from foundation.core.temporal_types import LedgerEntry
from foundation.tenancy import require_tenant

class PostgresRecordsMixin:
    """Mixin handling CRUD operations and queries for ERP records."""

    # --- SEQUENCE GENERATOR ---

    async def get_next_sequence(self, object_name: str, tx_id: Optional[str] = None, tenant_id: Optional[str] = None) -> int:
        """
        Atomically increments and returns the next sequence number for an object
        *within a tenant*. Creates the counter starting at 1 if it doesn't exist.
        Counters are per-tenant so one tenant's activity is never observable (or
        contended) by another.
        """
        tenant_id = require_tenant(tenant_id)
        query = """
            INSERT INTO erp_counters (tenant_id, object_name, current_value)
            VALUES ($1, $2, 1)
            ON CONFLICT (tenant_id, object_name) DO UPDATE
            SET current_value = erp_counters.current_value + 1
            RETURNING current_value;
        """

        conn = self.active_transactions.get(tx_id) if tx_id else None
        if conn:
            sequence_val = await conn.fetchval(query, tenant_id, object_name)
        else:
            async with self._autonomous() as c:       # the counter must not roll back with (or be locked by) the caller's transaction
                sequence_val = await c.fetchval(query, tenant_id, object_name)

        return sequence_val
    # --- RECORD CRUD OPERATIONS ---

    async def insert_record(self, object_name: str, payload: Dict[str, Any], tenant_id: str, tx_id: Optional[str] = None) -> Dict[str, Any]:
        tenant_id = require_tenant(tenant_id)
        record_id = payload.get("Id")
        if not record_id:
            raise ValueError("Cannot insert record without an 'Id'.")

        query = """
            INSERT INTO erp_records (id, object_name, tenant_id, payload)
            VALUES ($1, $2, $3, $4::jsonb);
        """

        conn = self.active_transactions.get(tx_id) if tx_id else None
        if conn:
            await conn.execute(query, record_id, object_name, tenant_id, json.dumps(payload))
        else:
            async with self._conn() as c:
                await c.execute(query, record_id, object_name, tenant_id, json.dumps(payload))

        print(f"[Postgres DB] Inserted record '{record_id}' into '{object_name}' for Tenant '{tenant_id}'")
        return dict(payload)

    async def get_record_by_id(self, object_name: str, record_id: str, tenant_id: str, tx_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        tenant_id = require_tenant(tenant_id)
        query = """
            SELECT payload FROM erp_records
            WHERE tenant_id = $1 AND object_name = $2 AND id = $3;
        """

        conn = self.active_transactions.get(tx_id) if tx_id else None
        if conn:
            row = await conn.fetchrow(query, tenant_id, object_name, record_id)
        else:
            async with self._conn() as c:
                row = await c.fetchrow(query, tenant_id, object_name, record_id)

        if row:
            return json.loads(row["payload"])
        return None

    async def update_record(self, object_name: str, record_id: str, payload: Dict[str, Any], tenant_id: str, tx_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        tenant_id = require_tenant(tenant_id)
        # Pass tx_id to ensure we read from the active transaction context
        existing = await self.get_record_by_id(object_name, record_id, tenant_id, tx_id=tx_id)
        if not existing:
            return None

        # Merge updates with existing record
        updated_payload = {**existing, **payload}

        query = """
            UPDATE erp_records
            SET payload = $1::jsonb
            WHERE tenant_id = $2 AND object_name = $3 AND id = $4;
        """

        conn = self.active_transactions.get(tx_id) if tx_id else None
        if conn:
            await conn.execute(query, json.dumps(updated_payload), tenant_id, object_name, record_id)
        else:
            async with self._conn() as c:
                await c.execute(query, json.dumps(updated_payload), tenant_id, object_name, record_id)

        print(f"[Postgres DB] Updated record '{record_id}' in '{object_name}' for Tenant '{tenant_id}'")
        return updated_payload

    async def query_records(self, object_name: str, filters: Any, tenant_id: str, tx_id: Optional[str] = None, limit: Optional[int] = None, logic: str = "AND") -> List[Dict[str, Any]]:
        """
        Flow-engine / cascade query. ``filters`` is either a list of
        ``{"field", "operator", "value"}`` conditions or a ``{field: value}``
        equality dict. Every part is bound as a parameter (see sql_compiler).
        """
        tenant_id = require_tenant(tenant_id)
        params = ParamBag([object_name, tenant_id])
        base_query = "SELECT id, payload FROM erp_records WHERE object_name = $1::text AND tenant_id = $2::text"

        conditions = []
        if isinstance(filters, list):
            conditions = [
                (c.get("field"), c.get("operator", "=="), c.get("value")) for c in filters
            ]
        elif isinstance(filters, dict):
            conditions = [(field, "=", val) for field, val in filters.items()]

        where_clauses = []
        for field, op, val in conditions:
            if field == "id":
                p = params.add(str(val))
                where_clauses.append(f"id = ${p}::text")
            else:
                # strict=False keeps the legacy "unknown operator -> equals" behaviour
                where_clauses.append(build_predicate(field, op, val, params, strict=False))

        if where_clauses:
            join_operator = " OR " if str(logic).upper() == "OR" else " AND "
            # Parenthesised so user conditions can never widen the tenant/object predicate
            base_query += " AND (" + join_operator.join(f"({c})" for c in where_clauses) + ")"

        if limit:
            base_query += f" LIMIT {int(limit)}"

        conn = self.active_transactions.get(tx_id) if tx_id else None
        if conn:
            records = await conn.fetch(base_query, *params.values)
        else:
            async with self._conn() as c:
                records = await c.fetch(base_query, *params.values)

        parsed_results = []
        for r in records:
            raw_payload = r["payload"]
            payload_dict = json.loads(raw_payload) if isinstance(raw_payload, str) else (raw_payload or {})
            parsed_results.append({"id": r["id"], **payload_dict})

        return parsed_results

    async def delete_record(self, object_name: str, record_id: str, tenant_id: str, tx_id: Optional[str] = None) -> bool:
        tenant_id = require_tenant(tenant_id)
        query = """
            DELETE FROM erp_records
            WHERE tenant_id = $1 AND object_name = $2 AND id = $3;
        """

        conn = self.active_transactions.get(tx_id) if tx_id else None
        if conn:
            result = await conn.execute(query, tenant_id, object_name, record_id)
        else:
            async with self._conn() as c:
                result = await c.execute(query, tenant_id, object_name, record_id)

        deleted_count = int(result.split(" ")[1]) if " " in result else 0
        if deleted_count > 0:
            print(f"[Postgres DB] Deleted record '{record_id}' from '{object_name}' for Tenant '{tenant_id}'")
            return True
        return False

    async def execute_abstract_query(self, query: 'AbstractQuery', tenant_id: str, tx_id: Optional[str] = None) -> list[dict]:
        """Compiles and executes an abstract query inside the storage layer."""
        tenant_id = require_tenant(tenant_id)
        compiled = PostgresJsonbCompiler().compile(query, tenant_id)
        print(f"[Postgres Adapter] Executing SQL: {compiled.sql}")

        conn = self.active_transactions.get(tx_id) if tx_id else None
        if conn:
            rows = await conn.fetch(compiled.sql, *compiled.params)
        else:
            async with self._conn() as c:
                rows = await c.fetch(compiled.sql, *compiled.params)

        results = []
        for row in rows:
            row_dict = dict(row)
            if "payload" in row_dict:
                if isinstance(row_dict["payload"], str):
                    results.append(json.loads(row_dict["payload"]))
                else:
                    results.append(row_dict["payload"])
            else:
                results.append(row_dict)

        return results

    async def calculate_rollup(
        self,
        tenant_id: str,
        child_object: str,
        parent_field_name: str,
        parent_id: str,
        operation: str,
        target_field: Optional[str] = None,
        tx_id: Optional[str] = None
    ) -> float:
        """
        Executes a dynamic JSONB aggregation query directly in PostgreSQL.
        """
        tenant_id = require_tenant(tenant_id)
        base_query = """
            FROM erp_records
            WHERE tenant_id = $1
              AND object_name = $2
              AND payload->>$3::text = $4::text
        """
        params: List[Any] = [tenant_id, child_object, parent_field_name, str(parent_id)]

        if operation == 'COUNT':
            select_clause = "SELECT COUNT(id)"
        elif operation in ['SUM', 'MIN', 'MAX']:
            if not target_field:
                raise ValueError(f"Rollup operation {operation} requires a target_field.")
            params.append(target_field)
            # Only JSON numbers take part: a blank / text value in a child must never abort the parent's rollup
            # with a database cast error.
            select_clause = (f"SELECT {operation}(CASE WHEN jsonb_typeof(payload->$5::text) = 'number' "
                             f"THEN (payload->>$5::text)::numeric END)")
        else:
            raise ValueError(f"Unsupported rollup operation: {operation}")

        query = f"{select_clause} {base_query};"

        conn = self.active_transactions.get(tx_id) if tx_id else None
        if conn:
            result = await conn.fetchval(query, *params)
        else:
            async with self._conn() as c:
                result = await c.fetchval(query, *params)

        return float(result) if result is not None else 0.0

    async def lock_record(self, object_name: str, record_id: str, tenant_id: str, tx_id: Optional[str] = None) -> None:
        """Row lock (SELECT ... FOR UPDATE): serialises concurrent rollup recomputations of the same parent."""
        tenant_id = require_tenant(tenant_id)
        query = "SELECT 1 FROM erp_records WHERE tenant_id = $1 AND object_name = $2 AND id = $3 FOR UPDATE;"
        conn = self.active_transactions.get(tx_id) if tx_id else None
        if conn:
            await conn.fetchval(query, tenant_id, object_name, record_id)

    async def list_child_records(self, tenant_id: str, child_object: str, parent_field_name: str, parent_id: str,
                                 tx_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """Every child payload of one parent (used by filtered rollups, which are evaluated per row)."""
        tenant_id = require_tenant(tenant_id)
        query = ("SELECT payload FROM erp_records WHERE tenant_id = $1 AND object_name = $2 "
                 "AND payload->>$3::text = $4::text;")
        args = (tenant_id, child_object, parent_field_name, str(parent_id))
        conn = self.active_transactions.get(tx_id) if tx_id else None
        if conn:
            rows = await conn.fetch(query, *args)
        else:
            async with self._conn() as c:
                rows = await c.fetch(query, *args)
        out = []
        for r in rows:
            p = r["payload"]
            out.append(json.loads(p) if isinstance(p, str) else dict(p))
        return out

    async def insert_ledger_entry(self, entry: 'LedgerEntry', tx_id: Optional[str] = None) -> None:
        """Persists an audit ledger entry to Postgres."""
        from dataclasses import asdict # <-- Import this at the top of the method or file
        import json

        require_tenant(entry.tenant_id)

        query = """
            INSERT INTO erp_audit_ledger
            (tenant_id, transaction_id, object_name, record_id, actor_id, action, timestamp, deltas)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
        """

        # # Architecturally pure serialization
        deltas_json = json.dumps([asdict(d) for d in entry.deltas]) if entry.deltas else "[]"

        naive_timestamp = entry.timestamp.replace(tzinfo=None)

        conn = self.active_transactions.get(tx_id) if tx_id else None
        if conn:
            await conn.execute(query, entry.tenant_id, entry.transaction_id, entry.object_name,
                               entry.record_id, entry.actor_id, entry.action, naive_timestamp, deltas_json)
        else:
            async with self._conn() as c:
                await c.execute(query, entry.tenant_id, entry.transaction_id, entry.object_name,
                                entry.record_id, entry.actor_id, entry.action, naive_timestamp, deltas_json)

    async def get_ledger_entries(self, tenant_id: str, record_id: str, tx_id: Optional[str] = None) -> List['LedgerEntry']:
        """Retrieves audit history for a specific record."""
        from foundation.core.temporal_types import LedgerEntry, AuditDelta

        tenant_id = require_tenant(tenant_id)
        query = """
            SELECT tenant_id, transaction_id, object_name, record_id, actor_id, action, timestamp, deltas
            FROM erp_audit_ledger
            WHERE tenant_id = $1 AND record_id = $2
            ORDER BY timestamp ASC;
        """

        conn = self.active_transactions.get(tx_id) if tx_id else None
        if conn:
            rows = await conn.fetch(query, tenant_id, record_id)
        else:
            async with self._conn() as c:
                rows = await c.fetch(query, tenant_id, record_id)

        history = []
        for row in rows:
            deltas_data = json.loads(row['deltas']) if row['deltas'] else []
            deltas = [AuditDelta(**d) for d in deltas_data]
            history.append(LedgerEntry(
                transaction_id=row['transaction_id'],
                tenant_id=row['tenant_id'],
                object_name=row['object_name'],
                record_id=row['record_id'],
                actor_id=row['actor_id'],
                action=row['action'],
                timestamp=row['timestamp'],
                deltas=deltas
            ))
        return history


    async def get_record_by_external_id(self, object_name: str, external_field: str, external_id: str, tenant_id: str, tx_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """Queries a record securely using a JSONB field path."""
        tenant_id = require_tenant(tenant_id)
        query = """
            SELECT payload FROM erp_records
            WHERE tenant_id = $1 AND object_name = $2 AND payload->>$3::text = $4::text;
        """

        conn = self.active_transactions.get(tx_id) if tx_id else None
        if conn:
            row = await conn.fetchrow(query, tenant_id, object_name, external_field, external_id)
        else:
            async with self._conn() as c:
                row = await c.fetchrow(query, tenant_id, object_name, external_field, external_id)

        if row:
            return json.loads(row["payload"])
        return None
