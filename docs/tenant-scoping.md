# Tenant scoping

**Rule:** every tenant-owned table is keyed by `tenant_id`, and the storage layer
refuses to run without one.

| Table | Key |
|---|---|
| `erp_records`, `erp_audit_ledger` | `(tenant_id, object_name, id)` (unchanged) |
| `erp_schemas`, `erp_counters` | `(tenant_id, object_name)` |
| `erp_users` | `(tenant_id, user_id)` |
| `erp_profiles` | `(tenant_id, profile_id)` |
| `record_shares` | unique `(tenant_id, record_id, user_id)` |

Object schemas, profiles, users, ID counters, shares and the in-memory
relationship graph are therefore **per tenant**: the same object / user / profile
name can exist in several tenants, and one tenant cannot see or change another's.

## How the tenant is resolved
`foundation/tenancy/context.py`: `require_tenant(explicit=None)` returns the
explicit tenant or the active scope, raises if neither exists, and raises if the
two disagree.

* A request activates its scope in `ERPContextHydrator.hydrate()` (called by
  `prepare_request` / `get_request_context`). The identity lookup is itself
  tenant-keyed, so a user can only be found inside their own tenant.
* Event-bus handlers run in `tenant_scope(event.tenant_id)`.
* Start-up / seeding code must use `with tenant_scope(t):`.

## New tenants
`scripts/provisioning.provision_tenant_metadata(services, tenant_id)` gives a tenant
its core `Profile`/`User` objects and capability-plugin objects. Add the tenant to
`TENANT_SEEDS` in `scripts/seeder.py` (or call it from your onboarding flow).

## SQL
`foundation/storage/sql_compiler.py` binds everything client-controlled as a
parameter and whitelists operators. Never build SQL with f-strings from request data.

## Files
Generated files live in `<root>/<tenant_id>/`; paths that come from tenant data go
through `capabilities.storage.resolve_within`.

## Upgrading
The tables changed shape; there is no migration. Reset the database
(recreate the `public` schema) and restart.

## Tests
`TEST_POSTGRES_DSN=postgresql://.../erp_test pytest tests -q` (the DB name must contain "test"; it is wiped).
