from typing import Dict, List, Optional
from dataclasses import dataclass
from foundation.core.schema_types import DeletionBehavior
from foundation.tenancy import require_tenant

@dataclass
class DependencyNode:
    child_object: str
    child_field: str
    behavior: DeletionBehavior

class RelationshipGraphMapper:
    """
    In-memory graph tracking entity dependencies and referential integrity rules.

    Object schemas are per-tenant, so the graph is too: tenant -> target object ->
    dependent fields. Every method resolves the tenant through
    foundation.tenancy (explicit ``tenant_id`` or the active tenant scope), so one
    tenant's RESTRICT / CASCADE rules can never apply to another tenant's data.
    """

    def __init__(self):
        self._graphs: Dict[str, Dict[str, List[DependencyNode]]] = {}

    def _graph(self, tenant_id: Optional[str]) -> Dict[str, List[DependencyNode]]:
        return self._graphs.setdefault(require_tenant(tenant_id), {})

    def register_relationship(
        self,
        child_object: str,
        child_field: str,
        target_object: str,
        behavior: DeletionBehavior,
        tenant_id: Optional[str] = None
    ) -> None:
        graph = self._graph(tenant_id)

        # A field has exactly one relationship: re-registering (e.g. after the field is
        # edited) replaces the old rule instead of stacking a stale one beside it.
        for nodes in graph.values():
            nodes[:] = [n for n in nodes if not (n.child_object == child_object and n.child_field == child_field)]

        graph.setdefault(target_object, []).append(DependencyNode(
            child_object=child_object,
            child_field=child_field,
            behavior=behavior
        ))
        print(f"[Graph Mapper] Registered: {child_object}.{child_field} -> {target_object} ({behavior.name})")

    def get_dependencies(self, target_object: str, tenant_id: Optional[str] = None) -> List[DependencyNode]:
        """Returns all child objects dependent on the target parent object."""
        return list(self._graph(tenant_id).get(target_object, []))


    def unregister_relationship(self, child_object: str, child_field: str, tenant_id: Optional[str] = None) -> None:
        """Removes a specific field's relationship from the graph to maintain sync during field deletion."""
        graph = self._graph(tenant_id)
        for target_obj, nodes in graph.items():
            graph[target_obj] = [
                n for n in nodes
                if not (n.child_object == child_object and n.child_field == child_field)
            ]
        print(f"[Graph Mapper] Unregistered: {child_object}.{child_field}")

    def unregister_object(self, child_object: str, tenant_id: Optional[str] = None) -> None:
        """Removes all relationships where the deleted object was acting as a child."""
        graph = self._graph(tenant_id)
        for target_obj, nodes in graph.items():
            graph[target_obj] = [n for n in nodes if n.child_object != child_object]
        print(f"[Graph Mapper] Unregistered all outgoing relationships for: {child_object}")
