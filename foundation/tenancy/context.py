"""
Request-scoped tenant context.

Every table that holds tenant-owned data (records, schemas, counters, users,
profiles, record shares, audit ledger) is keyed by ``tenant_id``.  The storage
layer resolves the tenant through ``require_tenant()``, which:

* returns the explicit ``tenant_id`` the caller passed in, after validating it;
* otherwise returns the ambient tenant set by ``set_current_tenant()`` /
  ``tenant_scope()``;
* raises ``TenantContextError`` if neither is available (fail closed);
* raises ``TenantContextError`` if an explicit tenant disagrees with the
  ambient one, so a bug that passes the wrong tenant is a hard error rather
  than a silent cross-tenant read or write.

The ambient tenant lives in a ``ContextVar``.  asyncio copies the context into
every task, so each HTTP request (and each event-bus handler task spawned from
it) sees only its own tenant.  Code that runs outside a request (startup
seeding, background workers) must open an explicit ``tenant_scope()``.
"""
import re
from contextlib import contextmanager
from contextvars import ContextVar, Token
from typing import Iterator, Optional


class TenantContextError(PermissionError):
    """Raised when tenant-scoped data is touched without (or with a conflicting) tenant."""


# Conservative on purpose: tenant ids end up in SQL parameters, log lines and
# file-system directory names.
_TENANT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:\-]{0,127}$")

_current_tenant: ContextVar[Optional[str]] = ContextVar("erp_current_tenant", default=None)


def validate_tenant_id(tenant_id: object) -> str:
    if not isinstance(tenant_id, str) or not _TENANT_ID_RE.match(tenant_id):
        raise TenantContextError("Invalid tenant id.")
    return tenant_id


def get_current_tenant() -> Optional[str]:
    """The ambient tenant, or None when no tenant scope is active."""
    return _current_tenant.get()


def require_tenant(explicit: Optional[str] = None) -> str:
    """Resolve the tenant for a tenant-scoped operation (fail closed)."""
    ambient = _current_tenant.get()
    if explicit is not None:
        explicit = validate_tenant_id(explicit)
        if ambient is not None and ambient != explicit:
            raise TenantContextError(
                f"Cross-tenant access blocked: operation targets '{explicit}' "
                f"but the active tenant scope is '{ambient}'."
            )
        return explicit
    if ambient is None:
        raise TenantContextError("No tenant context is active for this operation.")
    return ambient


def set_current_tenant(tenant_id: str) -> Token:
    return _current_tenant.set(validate_tenant_id(tenant_id))


def reset_current_tenant(token: Token) -> None:
    _current_tenant.reset(token)


@contextmanager
def tenant_scope(tenant_id: str) -> Iterator[str]:
    """Run a block (including awaits inside it) as a specific tenant."""
    token = set_current_tenant(tenant_id)
    try:
        yield tenant_id
    finally:
        _current_tenant.reset(token)
