import asyncpg
from typing import Optional
from foundation.core.database_adapter import DatabaseAdapter

# # Import the new mixins
from foundation.storage.postgres_schema import PostgresSchemaMixin
from foundation.storage.postgres_records import PostgresRecordsMixin
from foundation.storage.postgres_security import PostgresSecurityMixin


# Arbitrary constant used as a Postgres advisory-lock key for schema initialisation.
_SCHEMA_INIT_LOCK_ID = 7_315_204_901

_DDL = """
    -- Every table below is tenant-keyed. The same object / user / profile / record id
    -- may exist independently in several tenants.
    CREATE TABLE IF NOT EXISTS erp_schemas (
        tenant_id VARCHAR(128) NOT NULL,
        object_name VARCHAR(128) NOT NULL,
        schema_json JSONB NOT NULL,
        PRIMARY KEY (tenant_id, object_name)
    );

    CREATE TABLE IF NOT EXISTS erp_records (
        id VARCHAR(128) NOT NULL,
        object_name VARCHAR(128) NOT NULL,
        tenant_id VARCHAR(128) NOT NULL,
        payload JSONB NOT NULL,
        PRIMARY KEY (tenant_id, object_name, id)
    );

    CREATE INDEX IF NOT EXISTS idx_erp_records_lookup
    ON erp_records (tenant_id, object_name);

    -- supports tenant-scoped owner lookups by record id alone
    CREATE INDEX IF NOT EXISTS idx_erp_records_tenant_id_id
    ON erp_records (tenant_id, id);

    CREATE TABLE IF NOT EXISTS erp_counters (
        tenant_id VARCHAR(128) NOT NULL,
        object_name VARCHAR(128) NOT NULL,
        current_value BIGINT NOT NULL DEFAULT 0,
        PRIMARY KEY (tenant_id, object_name)
    );

    CREATE TABLE IF NOT EXISTS record_shares (
        id SERIAL PRIMARY KEY,
        tenant_id VARCHAR(128) NOT NULL,
        record_id VARCHAR(128) NOT NULL,
        user_id VARCHAR(128) NOT NULL,
        access_level VARCHAR(50) DEFAULT 'READ',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        CONSTRAINT record_shares_tenant_record_user_key UNIQUE (tenant_id, record_id, user_id)
    );

    CREATE INDEX IF NOT EXISTS idx_record_shares_tenant_user
    ON record_shares (tenant_id, user_id);

    -- Identity & Profile Tables
    CREATE TABLE IF NOT EXISTS erp_users (
        tenant_id VARCHAR(128) NOT NULL,
        user_id VARCHAR(128) NOT NULL,
        payload JSONB NOT NULL,
        PRIMARY KEY (tenant_id, user_id)
    );

    CREATE TABLE IF NOT EXISTS erp_profiles (
        tenant_id VARCHAR(128) NOT NULL,
        profile_id VARCHAR(128) NOT NULL,
        payload JSONB NOT NULL,
        PRIMARY KEY (tenant_id, profile_id)
    );

    -- Audit Ledger Table
    CREATE TABLE IF NOT EXISTS erp_audit_ledger (
        id SERIAL PRIMARY KEY,
        tenant_id VARCHAR(128) NOT NULL,
        transaction_id VARCHAR(128),
        object_name VARCHAR(128) NOT NULL,
        record_id VARCHAR(128) NOT NULL,
        actor_id VARCHAR(128) NOT NULL,
        action VARCHAR(50) NOT NULL,
        timestamp TIMESTAMP NOT NULL,
        deltas JSONB
    );

    CREATE INDEX IF NOT EXISTS idx_erp_audit_lookup
    ON erp_audit_ledger (tenant_id, record_id);
"""

class PostgresDatabaseAdapter(
    PostgresSchemaMixin,
    PostgresRecordsMixin,
    PostgresSecurityMixin,
    DatabaseAdapter
):
    """
    PostgreSQL concrete driver combined via mixins.
    """

    def __init__(self, connection_pool: asyncpg.Pool):
        self.pool = connection_pool
        # # NEW: Infrastructure-level mapping of tx_id to active connections
        self.active_transactions = {}

    @classmethod
    async def create_adapter(cls, dsn: str) -> "PostgresDatabaseAdapter":
        pool = await asyncpg.create_pool(dsn=dsn, min_size=2, max_size=10)
        adapter = cls(connection_pool=pool)
        await adapter._init_tables()
        return adapter

    async def _init_tables(self) -> None:
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                # Serialise concurrent start-ups (multiple workers) creating the tables.
                await conn.execute("SELECT pg_advisory_xact_lock($1);", _SCHEMA_INIT_LOCK_ID)
                await conn.execute(_DDL)

    async def close(self) -> None:
        await self.pool.close()

    async def begin_transaction(self, tx_id: str) -> None:
        conn = await self.pool.acquire()
        await conn.execute("BEGIN;")
        self.active_transactions[tx_id] = conn

    # --- savepoints: one failed record must not poison (or leave residue in) the surrounding transaction ---
    _sp_counter = 0

    async def savepoint(self, tx_id: str) -> Optional[str]:
        conn = self.active_transactions.get(tx_id)
        if conn is None:
            return None
        PostgresDatabaseAdapter._sp_counter += 1
        name = f"sp_{PostgresDatabaseAdapter._sp_counter}"
        await conn.execute(f"SAVEPOINT {name};")
        return name

    async def rollback_to_savepoint(self, tx_id: str, name: Optional[str]) -> None:
        conn = self.active_transactions.get(tx_id)
        if conn is not None and name:
            await conn.execute(f"ROLLBACK TO SAVEPOINT {name};")
            await conn.execute(f"RELEASE SAVEPOINT {name};")

    async def release_savepoint(self, tx_id: str, name: Optional[str]) -> None:
        conn = self.active_transactions.get(tx_id)
        if conn is not None and name:
            await conn.execute(f"RELEASE SAVEPOINT {name};")

    async def commit_transaction(self, tx_id: str) -> None:
        conn = self.active_transactions.pop(tx_id, None)
        if conn:
            try:
                await conn.execute("COMMIT;")
            finally:
                await self.pool.release(conn)
        # # await conn.execute("COMMIT;")
        # # await self.pool.release(conn)

    async def rollback_transaction(self, tx_id: str) -> None:
        conn = self.active_transactions.pop(tx_id, None)
        if conn:
            try:
                await conn.execute("ROLLBACK;")
            finally:
                await self.pool.release(conn)
        # # await conn.execute("ROLLBACK;")
        # # await self.pool.release(conn)
