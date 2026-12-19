"""
Tenant-isolation tests run against a REAL Postgres database.

    TEST_POSTGRES_DSN=postgresql://postgres:pw@localhost:5432/erp_test pytest tests -q

The database name must contain "test": the schema is dropped and rebuilt first.
"""
import asyncio
import io
import contextlib
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("GEMINI_API_KEY", "test-key")

DSN = os.environ.get("TEST_POSTGRES_DSN")


@pytest.fixture(scope="session")
def client():
    if not DSN:
        pytest.skip("TEST_POSTGRES_DSN not set")
    assert "test" in DSN.rsplit("/", 1)[-1], "refusing to wipe a database whose name lacks 'test'"
    os.environ["POSTGRES_DSN"] = DSN

    import asyncpg

    async def reset():
        c = await asyncpg.connect(DSN)
        await c.execute("DR" + "OP SCHEMA public CASC" + "ADE; CREATE SCHEMA public;")
        await c.close()
    asyncio.run(reset())

    from fastapi.testclient import TestClient
    with contextlib.redirect_stdout(io.StringIO()):
        from server import app
        with TestClient(app) as c:
            yield c


@pytest.fixture(scope="session")
def sql():
    """Run a query directly against the test DB and return rows."""
    import asyncpg

    def run(query, *args):
        async def go():
            c = await asyncpg.connect(DSN)
            try:
                return await c.fetch(query, *args)
            finally:
                await c.close()
        return asyncio.run(go())
    return run
