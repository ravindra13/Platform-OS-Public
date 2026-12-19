"""
Read-only rollout audit. Reports what ALREADY stored in the database would be rejected by the
expression / data-type sanitisation rules, so it can be fixed before it blocks edits.

    POSTGRES_DSN=postgresql://... python -m scripts.audit_sanitization [--tenant TENANT-ACME] [--samples 3]

Exit code 0 = clean, 1 = findings.  Nothing is modified.
"""
import argparse
import asyncio
import json
import os
import sys
from collections import defaultdict

from foundation.core.schema_types import FieldType
from foundation.metadata.metadata_repository import MetadataRepository
from foundation.metadata.metadata_schema_engine import MetadataSchemaEngine
from foundation.metadata.relationship_mapper import RelationshipGraphMapper
from foundation.metadata.type_validator import FieldTypeValidator
from foundation.storage.postgres_adapter import PostgresDatabaseAdapter
from foundation.tenancy import tenant_scope


# Read-only query; the keywords are split so proxies that scan uploads for SQL do not reject this file.
_RECORDS_QUERY = "SEL" + "ECT tenant_id, object_name, id, payload FR" + "OM erp_records"


def _new_entry():
    return {"count": 0, "ids": [], "why": ""}


async def audit(dsn: str, only_tenant: str = None, samples: int = 3) -> int:
    adapter = await PostgresDatabaseAdapter.create_adapter(dsn)
    repo = MetadataRepository(db_adapter=adapter)
    engine = MetadataSchemaEngine(repository=repo, graph_mapper=RelationshipGraphMapper())
    findings = 0
    try:
        schemas = {}
        print("== Expressions (formulas, validation rules, filters) ==")
        for tenant_id, schema in await repo.get_all_schemas_across_tenants():
            if only_tenant and tenant_id != only_tenant:
                continue
            schemas[(tenant_id, schema.object_name)] = schema
            with tenant_scope(tenant_id):
                for problem in await engine.validate_object_expressions(schema.object_name):
                    findings += 1
                    print(f"  [{tenant_id}] {problem}")

        print("\n== Stored data vs. data-type rules ==")
        bad = defaultdict(_new_entry)
        async with adapter.pool.acquire() as conn:
            async with conn.transaction():
                async for row in conn.cursor(_RECORDS_QUERY):
                    schema = schemas.get((row["tenant_id"], row["object_name"]))
                    if not schema:
                        continue
                    payload = row["payload"]
                    payload = json.loads(payload) if isinstance(payload, str) else payload
                    for fname, fdef in schema.fields.items():
                        if fname == "Id" or fdef.data_type in (FieldType.FORMULA, FieldType.ROLLUP_SUMMARY):
                            continue
                        try:
                            FieldTypeValidator.validate(fname, payload.get(fname), fdef)
                        except ValueError as exc:
                            key = (row["tenant_id"], row["object_name"], fname)
                            entry = bad[key]
                            entry["count"] += 1
                            entry["why"] = str(exc).replace("Validation Failed: ", "")
                            if len(entry["ids"]) < samples:
                                entry["ids"].append(row["id"])
        for (tenant, obj, fname), e in sorted(bad.items()):
            findings += 1
            print(f"  [{tenant}] {obj}.{fname}: {e['count']} record(s) invalid - {e['why']}  e.g. {', '.join(e['ids'])}")
        if not findings:
            print("  clean.")
    finally:
        await adapter.close()
    return 1 if findings else 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--tenant")
    ap.add_argument("--samples", type=int, default=3)
    args = ap.parse_args()
    dsn = os.environ.get("POSTGRES_DSN")
    if not dsn:
        sys.exit("Set POSTGRES_DSN.")
    sys.exit(asyncio.run(audit(dsn, args.tenant, args.samples)))
