import asyncio
import contextvars
import os
import time
from contextlib import asynccontextmanager
from typing import Optional

import asyncpg
from foundation.core.errors import PoolExhaustedError
from foundation.core.database_adapter import DatabaseAdapter

# # Import the new mixins
from foundation.storage.postgres_schema import PostgresSchemaMixin
from foundation.storage.postgres_records import PostgresRecordsMixin
from foundation.storage.postgres_security import PostgresSecurityMixin


# Connection pool sizing and waiting (override with DB_POOL_MAX / DB_ACQUIRE_TIMEOUT).
DEFAULT_POOL_MAX = 20
DEFAULT_ACQUIRE_TIMEOUT = 30.0
MAX_TRANSACTION_AGE = 120.0          # seconds after which an unfinished transaction is treated as abandoned

# The transaction (if any) the running task is inside. Helpers that do not know about transactions use it to share
# the transaction's connection instead of acquiring another one.
_current_tx: "contextvars.ContextVar[Optional[str]]" = contextvars.ContextVar("erp_current_tx", default=None)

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

    def __init__(self, connection_pool: asyncpg.Pool, max_size: Optional[int] = None, acquire_timeout: Optional[float] = None):
        self.pool = connection_pool
        # Infrastructure-level mapping of tx_id to the connection (and asyncpg transaction) that carries it
        self.active_transactions = {}
        self._xacts = {}
        self._tx_started = {}
        self._acquire_timeout = DEFAULT_ACQUIRE_TIMEOUT if acquire_timeout is None else acquire_timeout
        # Admission control: at most half of the pool may be held by open transactions. A transaction can still need a
        # connection of its own for a moment (the autonomous ID counter, a helper that does not know the transaction),
        # and those must always be obtainable, otherwise transactions wait for each other forever.
        self._tx_slots = asyncio.Semaphore(max(1, (max_size or DEFAULT_POOL_MAX) // 2))
        self._slot_held = set()

    @classmethod
    async def create_adapter(cls, dsn: str) -> "PostgresDatabaseAdapter":
        pool_max = int(os.environ.get("DB_POOL_MAX", DEFAULT_POOL_MAX))
        timeout = float(os.environ.get("DB_ACQUIRE_TIMEOUT", DEFAULT_ACQUIRE_TIMEOUT))
        pool = await asyncpg.create_pool(dsn=dsn, min_size=2, max_size=pool_max)
        adapter = cls(connection_pool=pool, max_size=pool_max, acquire_timeout=timeout)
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

    # --- connections ---------------------------------------------------------------------------------------------
    async def _acquire(self):
        """A connection from the pool, or a clear error: never an unbounded wait."""
        try:
            return await self.pool.acquire(timeout=self._acquire_timeout)
        except asyncio.TimeoutError:
            raise PoolExhaustedError(
                f"The database is busy: no connection became free within {self._acquire_timeout:g}s. Please retry.")

    @asynccontextmanager
    async def _conn(self):
        """
        The connection for the current piece of work.

        Inside a transaction this is THAT TRANSACTION'S connection: reads (security, schema, lookups) join it instead of
        taking a second connection while the first is held. That "hold one, wait for another" pattern is what made the
        pool lock up once as many requests were open as the pool had connections. Outside a transaction it is a short-lived
        pooled connection.
        """
        tx_id = _current_tx.get()
        held = self.active_transactions.get(tx_id) if tx_id else None
        if held is not None:
            yield held
            return
        conn = await self._acquire()
        try:
            yield conn
        finally:
            await self.pool.release(conn)

    @asynccontextmanager
    async def _autonomous(self):
        """A connection of its own even inside a transaction (the ID counter must not roll back with the transaction)."""
        conn = await self._acquire()
        try:
            yield conn
        finally:
            await self.pool.release(conn)

    # --- transactions --------------------------------------------------------------------------------------------
    async def _take_slot(self, tx_id: str) -> None:
        deadline = time.monotonic() + self._acquire_timeout
        while True:
            try:
                await asyncio.wait_for(self._tx_slots.acquire(), timeout=min(1.0, max(0.05, deadline - time.monotonic())))
                self._slot_held.add(tx_id)
                return
            except asyncio.TimeoutError:
                await self._reap_abandoned()
                if time.monotonic() >= deadline:
                    raise PoolExhaustedError(
                        f"The system is busy: too many requests are writing at once (waited {self._acquire_timeout:g}s). Please retry.")

    async def _reap_abandoned(self) -> None:
        """Rolls back transactions that were never finished (a cancelled request, a crashed handler) so their slot is not lost."""
        now = time.monotonic()
        for tx_id, started in list(self._tx_started.items()):
            if now - started > MAX_TRANSACTION_AGE:
                print(f"[DB] WARNING: transaction {tx_id} was open for more than {MAX_TRANSACTION_AGE:g}s; rolling it back.")
                try:
                    await self.rollback_transaction(tx_id)
                except Exception as exc:
                    print(f"[DB] could not roll back abandoned transaction {tx_id}: {exc}")

    def _release_slot(self, tx_id: str) -> None:
        if tx_id in self._slot_held:
            self._slot_held.discard(tx_id)
            self._tx_slots.release()

    async def begin_transaction(self, tx_id: str) -> None:
        await self._take_slot(tx_id)
        conn = None
        try:
            conn = await self._acquire()
            xact = conn.transaction()          # asyncpg's own transaction object: nested conn.transaction() calls become savepoints
            await xact.start()
        except BaseException:
            if conn is not None:
                await self.pool.release(conn)
            self._release_slot(tx_id)
            raise
        self.active_transactions[tx_id] = conn
        self._xacts[tx_id] = xact
        self._tx_started[tx_id] = time.monotonic()
        _current_tx.set(tx_id)

    async def _finish(self, tx_id: str, commit: bool) -> None:
        conn = self.active_transactions.pop(tx_id, None)
        xact = self._xacts.pop(tx_id, None)
        self._tx_started.pop(tx_id, None)
        try:
            if conn is not None and xact is not None:
                await (xact.commit() if commit else xact.rollback())
        finally:
            if conn is not None:
                await self.pool.release(conn)
            self._release_slot(tx_id)
            if _current_tx.get() == tx_id:
                _current_tx.set(None)

    async def ensure_closed(self, tx_id: str) -> None:
        """Safety net for callers: roll back if (and only if) the transaction is somehow still open."""
        if tx_id in self.active_transactions:
            await self._finish(tx_id, commit=False)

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
        await self._finish(tx_id, commit=True)

    async def rollback_transaction(self, tx_id: str) -> None:
        await self._finish(tx_id, commit=False)
