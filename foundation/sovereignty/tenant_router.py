from typing import Dict, Optional
from urllib.parse import urlsplit
from foundation.core.sovereignty_types import DataRegion, TenantRoutingConfig


def redact_dsn(dsn: Optional[str]) -> str:
    """A connection string safe to print or return: no user, no password, no query parameters (host/port/database only)."""
    if not dsn:
        return ""
    try:
        parts = urlsplit(dsn)
        host = parts.hostname or "?"
        port = f":{parts.port}" if parts.port else ""
        return f"{parts.scheme}://{host}{port}{parts.path}"
    except ValueError:
        return "<unparseable connection string>"

class SovereigntyRouter:
    """
    Manages tenant data residency rules and resolves physical database
    connection targets for the Action Pipeline and Query Engine.
    """

    def __init__(self):
        # In production, this registry lives in a global, highly available
        # configuration store (e.g., Consul, Redis, or AWS Parameter Store)
        self._routing_table: Dict[str, TenantRoutingConfig] = {}

    def onboard_tenant(
        self,
        tenant_id: str,
        region: DataRegion,
        connection_string: str,
        read_replica_url: Optional[str] = None
    ) -> TenantRoutingConfig:
        """Registers a new tenant and strictly binds them to a geographic region and database."""
        config = TenantRoutingConfig(
            tenant_id=tenant_id,
            region=region,
            db_connection_string=connection_string,
            read_replica_url=read_replica_url or f"{connection_string}-replica",
            is_active=True
        )
        self._routing_table[tenant_id] = config
        print(f"[Sovereignty Router] Provisioned Tenant '{tenant_id}' in region '{region.value}' ({region.name})")
        return config
    def get_primary_connection(self, tenant_id: str) -> str:
        """Called by the Action Pipeline to locate the primary DB for write operations."""
        config = self._get_active_config(tenant_id)
        return config.db_connection_string

    def get_read_connection(self, tenant_id: str) -> str:
        """Called by the Query Engine to direct GET/Search queries to read replicas."""
        config = self._get_active_config(tenant_id)
        return config.read_replica_url or config.db_connection_string

    def describe_node(self, tenant_id: str, replica: bool = False) -> str:
        """
        A label for the node that serves a tenant, safe to hand to a client or a log: region and role only.
        (Use this - never get_primary_connection / get_read_connection - wherever the result is displayed or returned.)
        """
        config = self._get_active_config(tenant_id)
        role = "replica" if replica and config.read_replica_url else "primary"
        return f"{config.region.value}/{role}"

    def get_region(self, tenant_id: str) -> DataRegion:
        """Identifies the geographic jurisdiction governing the tenant's data."""
        config = self._get_active_config(tenant_id)
        return config.region

    def deactivate_tenant(self, tenant_id: str) -> None:
        """Instantly blocks all read/write routing for a tenant (e.g., account suspension)."""
        if tenant_id in self._routing_table:
            self._routing_table[tenant_id].is_active = False
            print(f"[Sovereignty Router] Deactivated routing for Tenant '{tenant_id}'")

    def assert_active(self, tenant_id: str) -> None:
        """Raises PermissionError unless the tenant is registered and not suspended."""
        self._get_active_config(tenant_id)

    def list_tenant_ids(self) -> list:
        """All registered tenant ids (active or not). Platform-level use only."""
        return list(self._routing_table.keys())

    def _get_active_config(self, tenant_id: str) -> TenantRoutingConfig:
        config = self._routing_table.get(tenant_id)
        if not config:
            raise PermissionError(f"FATAL: Unregistered tenant ID: '{tenant_id}'. Refusing execution.")
        if not config.is_active:
            raise PermissionError(f"FATAL: Inactive/Suspended tenant ID: '{tenant_id}'. Access denied.")
        return config
