"""
Per-tenant metadata provisioning.

Object schemas are tenant-owned, so every tenant needs its own copy of the
platform's baseline objects: the core ``Profile`` / ``User`` objects and the
objects owned by capability plugins (e.g. ``sys_MessageTemplate``). All helpers
here are idempotent ("create if missing") and never overwrite a tenant's own
customisations.
"""
from foundation.core.schema_types import (
    FieldDefinition, FieldType, ReferenceConfig, RelationshipType, DeletionBehavior
)
from foundation.tenancy import tenant_scope


async def ensure_core_objects(services) -> None:
    """Creates the core Profile and User objects for the ACTIVE tenant if missing."""
    schema_engine = services.schema_engine

    # Profile metadata object (globally readable inside the tenant, no owner)
    if not await schema_engine.get_object_blueprint('Profile'):
        await schema_engine.create_object('Profile', 'Security Profile', enable_rls=False, has_owner=False)
        await schema_engine.add_field('Profile', FieldDefinition(field_name='Name', data_type=FieldType.STRING, required=True))
        await schema_engine.update_system_layout('Profile', 'list', {
            "columns": ["Id", "Name"]
        })

    # User metadata object (globally readable inside the tenant, no owner)
    if not await schema_engine.get_object_blueprint('User'):
        await schema_engine.create_object('User', 'System User', enable_rls=False, has_owner=False)
        await schema_engine.add_field('User', FieldDefinition(field_name='Name', data_type=FieldType.STRING, required=True))
        await schema_engine.add_field('User', FieldDefinition(
            field_name='ProfileId',
            data_type=FieldType.REFERENCE,
            config=ReferenceConfig(
                target_object='Profile',
                relationship_type=RelationshipType.LOOKUP,
                deletion_behavior=DeletionBehavior.RESTRICT
            ),
            required=True
        ))
        await schema_engine.update_system_layout('User', 'list', {
            "columns": ["Id", "Name", "ProfileId"]
        })


async def ensure_capability_schemas(services) -> None:
    """Registers the objects owned by capability plugins for the ACTIVE tenant if missing."""
    schema_engine = services.schema_engine
    for obj_name, schema_definition in services.registry.get_all_schemas().items():
        # Check if it already exists to avoid overwriting tenant customizations
        if await schema_engine.get_object_blueprint(obj_name):
            continue
        print(f"[Provisioning] Seeding capability schema: {obj_name}")
        await schema_engine.create_object(
            object_name=obj_name,
            label=schema_definition.label,
            enable_rls=getattr(schema_definition, 'enable_rls', True),
            has_owner=getattr(schema_definition, 'has_owner', True)
        )
        for field_def in schema_definition.fields.values():
            if field_def.field_name not in ['Id', 'OwnerId', 'TenantId']:  # Skip auto-injected system fields
                await schema_engine.add_field(obj_name, field_def)


async def provision_tenant_metadata(services, tenant_id: str) -> None:
    """Gives one tenant its baseline metadata. Safe to call on every start-up."""
    with tenant_scope(tenant_id):
        await ensure_core_objects(services)
        await ensure_capability_schemas(services)
