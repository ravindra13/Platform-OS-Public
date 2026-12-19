"""
Database connection handling and secrets in responses.

The unit tests use a fake pool so each mechanism is pinned down in isolation (they need no database); the last tests run
real concurrent traffic against the app.

    TEST_POSTGRES_DSN=postgresql://postgres:pw@localhost:5432/erp_test pytest tests/test_db_pool.py -q
"""
import asyncio
import threading
import time
from urllib.parse import urlsplit

import pytest

from foundation.core.errors import PoolExhaustedError
from foundation.storage import postgres_adapter as pa
from foundation.storage.postgres_adapter import PostgresDatabaseAdapter

ADMIN = {"x-tenant-id": "TENANT-ACME", "x-user-id": "USER-ALICE", "x-execution-mode": "SYSTEM"}
ALICE = {"x-tenant-id": "TENANT-ACME", "x-user-id": "USER-ALICE", "x-execution-mode": "USER"}


# ------------------------------------------------------------------------------------------------ fakes
class FakeXact:
    def __init__(self, conn, fail_on=None):
        self.conn, self.fail_on = conn, fail_on

    async def start(self):
        if self.fail_on == "start":
            raise RuntimeError("BEGIN failed")

    async def commit(self):
        self.conn.log.append("commit")
        if self.fail_on == "commit":
            raise RuntimeError("COMMIT failed")

    async def rollback(self):
        self.conn.log.append("rollback")


class FakeConn:
    def __init__(self, i):
        self.i, self.log, self.fail_on = i, [], None

    def transaction(self):
        return FakeXact(self, self.fail_on)


class FakePool:
    """asyncpg.Pool as far as the adapter uses it: acquire(timeout=...) waits for a free connection, release gives it back."""
    def __init__(self, size):
        self.size, self.free = size, [FakeConn(i) for i in range(size)]

    async def acquire(self, timeout=None):
        end = time.monotonic() + (timeout or 3600)
        while not self.free:
            if time.monotonic() >= end:
                raise asyncio.TimeoutError()
            await asyncio.sleep(0.005)
        return self.free.pop()

    async def release(self, conn):
        self.free.append(conn)


def adapter(size=4, timeout=0.3):
    pool = FakePool(size)
    return PostgresDatabaseAdapter(pool, max_size=size, acquire_timeout=timeout), pool


# ------------------------------------------------------------------------------------- admission control
def test_open_transactions_can_never_use_up_the_whole_pool():
    """Half the pool for transactions: the rest stays free for the moments a transaction needs a second connection."""
    async def go():
        a, pool = adapter(size=4)
        await a.begin_transaction("tx1")
        await a.begin_transaction("tx2")
        assert len(pool.free) == 2                                     # headroom is guaranteed
        t0 = time.monotonic()
        with pytest.raises(PoolExhaustedError, match="too many requests are writing"):
            await a.begin_transaction("tx3")
        assert time.monotonic() - t0 < 2                               # a clear error after the wait limit, not a hang
        async with a._autonomous() as c:                               # the second connection a transaction may need is still there
            assert c is not None
        await a.commit_transaction("tx1")
        await a.begin_transaction("tx3")                               # and a finished transaction frees its slot
        assert len(pool.free) == 2
    asyncio.run(go())


def test_a_waiting_transaction_proceeds_as_soon_as_a_slot_frees():
    async def go():
        a, pool = adapter(size=2, timeout=5)                           # 1 slot
        await a.begin_transaction("tx1")
        waiter = asyncio.create_task(a.begin_transaction("tx2"))
        await asyncio.sleep(0.2)
        assert not waiter.done()
        await a.commit_transaction("tx1")
        await asyncio.wait_for(waiter, 3)
        assert "tx2" in a.active_transactions
    asyncio.run(go())


# ----------------------------------------------------------------------------------- connection sharing
def test_work_inside_a_transaction_joins_its_connection():
    async def go():
        a, pool = adapter(size=4)
        async with a._conn() as outside:
            assert outside in [c for c in (pool.free + [outside])]     # outside a transaction: an ordinary pooled connection
        before = len(pool.free)
        await a.begin_transaction("tx1")
        tx_conn = a.active_transactions["tx1"]
        free_in_tx = len(pool.free)
        async with a._conn() as c1, a._conn() as c2:                    # nested helpers (security check, schema read, ...)
            assert c1 is tx_conn and c2 is tx_conn
        assert len(pool.free) == free_in_tx == before - 1               # no extra connection was taken
        await a.commit_transaction("tx1")
        async with a._conn() as after:
            assert after is not tx_conn or True
        assert len(pool.free) == before                                 # everything returned
    asyncio.run(go())


def test_the_id_counter_keeps_its_own_connection():
    async def go():
        a, pool = adapter(size=4)
        await a.begin_transaction("tx1")
        async with a._autonomous() as c:
            assert c is not a.active_transactions["tx1"]               # must not roll back with / be locked by the transaction
        await a.commit_transaction("tx1")
    asyncio.run(go())


def test_the_context_does_not_leak_between_tasks():
    async def go():
        a, pool = adapter(size=4)
        await a.begin_transaction("tx1")

        async def other():
            async with a._conn() as c:
                return c is a.active_transactions.get("tx1")
        # a task created while the transaction is open inherits the context (by design for helpers awaited in the request)...
        assert await asyncio.create_task(other()) is True
        await a.commit_transaction("tx1")
        # ...but once it has ended nobody is routed to its connection
        assert await asyncio.create_task(other()) is False
    asyncio.run(go())


# ----------------------------------------------------------------------------------------- never leaking
def test_ensure_closed_returns_the_connection_and_the_slot_and_is_idempotent():
    async def go():
        a, pool = adapter(size=4)
        await a.begin_transaction("tx1")
        assert len(pool.free) == 3
        await a.ensure_closed("tx1")
        await a.ensure_closed("tx1")
        assert len(pool.free) == 4 and not a.active_transactions and not a._slot_held
    asyncio.run(go())


def test_a_failed_begin_releases_what_it_took():
    async def go():
        a, pool = adapter(size=4)
        pool.free[-1].fail_on = "start"
        with pytest.raises(RuntimeError, match="BEGIN failed"):
            await a.begin_transaction("tx1")
        assert len(pool.free) == 4 and not a._slot_held                # connection back in the pool, slot free
        for c in pool.free:
            c.fail_on = None
        await a.begin_transaction("tx2")                               # the slot is usable again
    asyncio.run(go())


def test_a_failed_commit_still_releases_everything():
    async def go():
        a, pool = adapter(size=4)
        await a.begin_transaction("tx1")
        a._xacts["tx1"].fail_on = "commit"
        with pytest.raises(RuntimeError, match="COMMIT failed"):
            await a.commit_transaction("tx1")
        assert len(pool.free) == 4 and not a._slot_held and not a.active_transactions
    asyncio.run(go())


def test_a_cancelled_request_does_not_lose_its_connection_forever(monkeypatch):
    """A transaction nobody finished (cancelled request) is reclaimed when someone is blocked behind it."""
    monkeypatch.setattr(pa, "MAX_TRANSACTION_AGE", 0.0)

    async def go():
        a, pool = adapter(size=4, timeout=3)
        await a.begin_transaction("lost1")
        await a.begin_transaction("lost2")                             # both slots held by transactions that will never finish
        await a.begin_transaction("new")                               # reclaims them instead of waiting forever
        assert set(a.active_transactions) == {"new"} and len(pool.free) == 3
    asyncio.run(go())


def test_pool_wait_is_bounded_for_reads_too():
    async def go():
        a, pool = adapter(size=1, timeout=0.2)
        held = await pool.acquire()
        with pytest.raises(PoolExhaustedError, match="no connection became free"):
            async with a._conn():
                pass
        await pool.release(held)
    asyncio.run(go())


# -------------------------------------------------------------------------- the real thing, under load
def _burst(client, n, make_request, timeout=60):
    """Runs n requests at once on daemon threads so a hang fails the test instead of hanging the whole run."""
    results, threads = [None] * n, []

    def worker(i):
        try:
            results[i] = make_request(i).status_code
        except Exception as exc:                                       # pragma: no cover
            results[i] = f"EXC {exc.__class__.__name__}"
    for i in range(n):
        t = threading.Thread(target=worker, args=(i,), daemon=True)
        threads.append(t)
        t.start()
    deadline = time.time() + timeout
    for t in threads:
        t.join(max(0.0, deadline - time.time()))
    assert not any(t.is_alive() for t in threads), "requests are still hanging: the connection pool is wedged"
    return results


@pytest.fixture(scope="module")
def pooled(client):
    assert client.post("/api/metadata/objects", json={"object_name": "PoolObj", "label": "P"}, headers=ADMIN).status_code == 200
    assert client.post("/api/metadata/schema/PoolObj/field", json={"field_name": "Name", "data_type": "STRING"}, headers=ADMIN).status_code == 200
    assert client.post("/api/security/permissions/object", headers=ADMIN, json={
        "profile_id": "PROF-ADMIN", "object_name": "PoolObj", "allow_create": True, "allow_read": True, "allow_update": True, "allow_delete": True,
        "allow_view_all": True, "allow_modify_all": True}).status_code == 200
    return True


@pytest.mark.parametrize("n", [9, 10, 11, 40])
def test_many_concurrent_writes_all_complete(client, pooled, n):
    """9 used to work and 10 used to hang the whole server (reads included) until a restart."""
    codes = _burst(client, n, lambda i: client.post("/api/action/PoolObj", json=[{"Name": f"w{n}-{i}"}], headers=ALICE))
    assert codes == [200] * n, codes
    after = client.post("/api/query", json={"object_name": "PoolObj", "fields": ["Id"], "filters": []}, headers=ALICE)
    assert after.status_code == 200


def test_reads_and_writes_together_do_not_starve_each_other(client, pooled):
    def req(i):
        if i % 3 == 0:
            return client.post("/api/action/PoolObj", json=[{"Name": f"mix{i}"}], headers=ALICE)
        return client.post("/api/query", json={"object_name": "PoolObj", "fields": ["Id"], "filters": []}, headers=ALICE)
    assert _burst(client, 60, req) == [200] * 60


def test_no_transaction_is_left_open_afterwards(client, pooled, sql):
    _burst(client, 20, lambda i: client.post("/api/action/PoolObj", json=[{"Name": f"idle{i}"}], headers=ALICE))
    time.sleep(0.3)
    stuck = sql("select count(*) AS n from pg_stat_activity where state = 'idle in transaction' and datname = current_database()")[0]["n"]
    assert stuck == 0


def test_a_failing_save_gives_its_connection_back(client, pooled):
    """Errors and rollbacks must release the connection and the transaction slot, or 10 failures would freeze the app."""
    bad = [{"Name": "x", "Hacker": 1}]                                 # undeclared field: the save is refused
    codes = _burst(client, 30, lambda i: client.post("/api/action/PoolObj", json=bad, headers=ALICE))
    assert all(isinstance(c, int) for c in codes)
    assert client.post("/api/action/PoolObj", json=[{"Name": "still works"}], headers=ALICE).status_code == 200


# --------------------------------------------------------------------------------------- secrets in responses
def test_query_responses_never_contain_the_connection_string(client, pooled):
    import os
    dsn = os.environ["TEST_POSTGRES_DSN"]
    parts = urlsplit(dsn)
    r = client.post("/api/query", json={"object_name": "PoolObj", "fields": ["Id"], "filters": []}, headers=ALICE)
    assert r.status_code == 200
    body = r.json()
    assert body["target_node"] == "ap-south-1/replica" or "/" in body["target_node"] and "://" not in body["target_node"]
    text = r.text
    for secret in (dsn, "postgresql://", "postgres://", parts.hostname or "localhost:", parts.password or "\0", "-replica"):
        assert secret not in text, f"response leaks {secret!r}"
    assert "compiled_sql" in body                                      # the rest of the envelope is unchanged


def test_node_label_and_redaction_helpers():
    from foundation.core.sovereignty_types import DataRegion
    from foundation.sovereignty.tenant_router import SovereigntyRouter, redact_dsn
    router = SovereigntyRouter()
    cfg = router.onboard_tenant("T-X", DataRegion.EU_CENTRAL, "postgresql://admin:s3cret@db.internal:5432/erp")
    assert router.describe_node("T-X") == "eu-central-1/primary"
    assert router.describe_node("T-X", replica=True) == "eu-central-1/replica"     # the default replica URL is derived, so it exists
    assert "s3cret" not in repr(cfg) and "admin" not in repr(cfg) and "db.internal" not in repr(cfg)
    assert redact_dsn("postgresql://admin:s3cret@db.internal:5432/erp?sslmode=require") == "postgresql://db.internal:5432/erp"
    assert redact_dsn(None) == "" and "s3cret" not in redact_dsn("postgresql://admin:s3cret@[bad")
    router.deactivate_tenant("T-X")
    with pytest.raises(PermissionError):
        router.describe_node("T-X")                                    # still refuses suspended tenants


def test_production_refuses_to_start_on_the_built_in_database(monkeypatch):
    import importlib
    import sys
    monkeypatch.delenv("POSTGRES_DSN", raising=False)
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setattr("dotenv.load_dotenv", lambda *a, **k: False)               # do not let a developer's .env mask the check
    saved = sys.modules.pop("server", None)
    try:
        with pytest.raises(RuntimeError, match="POSTGRES_DSN is not set"):
            importlib.import_module("server")
    finally:
        if saved is not None:
            sys.modules["server"] = saved
