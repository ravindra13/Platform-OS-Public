import json
from typing import Optional, List
from foundation.core.security_types import User, Profile, RecordShare
from foundation.core.security_types import ObjectPermission, FieldPermission
from foundation.tenancy import require_tenant

class PostgresSecurityMixin:
    """
    Mixin handling identity, profiles, and record-level sharing.

    Everything here is tenant-keyed: users, profiles and shares belong to exactly
    one tenant, the same user_id / profile_id / record_id can exist independently
    in several tenants, and every lookup is filtered by the active tenant
    (see foundation.tenancy). Operations fail closed without a tenant.
    """

    # --- Identity & Profiles ---

    async def save_user(self, user: User) -> None:
        # The user's own tenant is the key; it must agree with any active tenant scope.
        tenant_id = require_tenant(user.tenant_id)
        user_dict = {"user_id": user.user_id, "name": user.name, "profile_id": user.profile_id, "tenant_id": tenant_id}
        query = """
            INSERT INTO erp_users (tenant_id, user_id, payload)
            VALUES ($1, $2, $3::jsonb)
            ON CONFLICT (tenant_id, user_id) DO UPDATE
            SET payload = EXCLUDED.payload;
        """
        async with self.pool.acquire() as conn:
            await conn.execute(query, tenant_id, user.user_id, json.dumps(user_dict))

    async def get_user(self, user_id: str, tenant_id: Optional[str] = None) -> Optional[User]:
        tenant_id = require_tenant(tenant_id)
        query = "SELECT tenant_id, payload FROM erp_users WHERE tenant_id = $1 AND user_id = $2;"
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(query, tenant_id, user_id)
        if row:
            data = json.loads(row["payload"])
            # the tenant_id column is authoritative, never the JSON copy
            return User(user_id=data["user_id"], name=data["name"], profile_id=data["profile_id"], tenant_id=row["tenant_id"])
        return None

    async def save_profile(self, profile: Profile) -> None:
        tenant_id = require_tenant()
        # Assuming Profile has a dict() or similar serialization mechanism

        # Adjust serialization based on your exact Profile dataclass structure
        profile_dict = {
            "profile_id": profile.profile_id,
            "profile_name": profile.profile_name,
            "object_permissions": {k: v.__dict__ for k, v in profile.object_permissions.items()},
            "field_permissions": {k: v.__dict__ for k, v in profile.field_permissions.items()}
        }
        query = """
            INSERT INTO erp_profiles (tenant_id, profile_id, payload)
            VALUES ($1, $2, $3::jsonb)
            ON CONFLICT (tenant_id, profile_id) DO UPDATE
            SET payload = EXCLUDED.payload;
        """
        async with self.pool.acquire() as conn:
            await conn.execute(query, tenant_id, profile.profile_id, json.dumps(profile_dict))

    async def get_profile(self, profile_id: str) -> Optional[Profile]:
        tenant_id = require_tenant()
        query = "SELECT payload FROM erp_profiles WHERE tenant_id = $1 AND profile_id = $2;"
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(query, tenant_id, profile_id)

        if row:
            data = json.loads(row["payload"])
            profile = Profile(profile_id=data["profile_id"], profile_name=data["profile_name"])
            # Rehydrate permissions (pseudo-code, adjust to your exact types)
            # Rehydrate Object Permissions
            profile.object_permissions = {
                k: ObjectPermission(**v) for k, v in data.get("object_permissions", {}).items()
            }

            # Rehydrate Field Permissions
            profile.field_permissions = {


                k: FieldPermission(**v) for k, v in data.get("field_permissions", {}).items()
            }
            return profile
        return None

    # --- Record-Level Security ---

    async def get_record_owner(self, record_id: str, object_name: Optional[str] = None) -> Optional[str]:
        """
        Fetches the owner directly from the record payload, within the active tenant.
        Record ids are only unique per (tenant, object), so the tenant is always part
        of the lookup and the object is too whenever the caller knows it.
        """
        tenant_id = require_tenant()
        if object_name and object_name != "ANY":
            query = """
                SELECT payload->>'OwnerId' AS owner_id FROM erp_records
                WHERE tenant_id = $1 AND id = $2 AND object_name = $3 LIMIT 1;
            """
            args = (tenant_id, record_id, object_name)
        else:
            query = """
                SELECT payload->>'OwnerId' AS owner_id FROM erp_records
                WHERE tenant_id = $1 AND id = $2 LIMIT 1;
            """
            args = (tenant_id, record_id)
        async with self.pool.acquire() as conn:
            return await conn.fetchval(query, *args)

    async def get_record_shares(self, record_id: str) -> List[RecordShare]:
        tenant_id = require_tenant()
        query = "SELECT record_id, user_id, access_level FROM record_shares WHERE tenant_id = $1 AND record_id = $2;"
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(query, tenant_id, record_id)
        return [RecordShare(record_id=r["record_id"], user_id=r["user_id"], access_level=r["access_level"]) for r in rows]

    async def add_record_share(self, record_id: str, user_id: str, access_level: str = 'READ') -> None:
        tenant_id = require_tenant()
        # Re-sharing updates the level instead of stacking duplicate rows.
        query = """
            INSERT INTO record_shares (tenant_id, record_id, user_id, access_level)
            VALUES ($1, $2, $3, $4)
            ON CONFLICT (tenant_id, record_id, user_id) DO UPDATE
            SET access_level = EXCLUDED.access_level;
        """
        async with self.pool.acquire() as conn:
            await conn.execute(query, tenant_id, record_id, user_id, access_level)

    async def get_shared_record_ids(self, user_id: str) -> List[str]:
        tenant_id = require_tenant()
        query = "SELECT record_id FROM record_shares WHERE tenant_id = $1 AND user_id = $2;"
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(query, tenant_id, user_id)
        return [row["record_id"] for row in rows]

    async def get_all_users(self) -> List[User]:
        """Fetches every user of the active tenant (never other tenants')."""
        tenant_id = require_tenant()
        query = "SELECT tenant_id, payload FROM erp_users WHERE tenant_id = $1;"
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(query, tenant_id)

        users = []
        for row in rows:
            data = json.loads(row["payload"])
            users.append(
                User(
                    user_id=data["user_id"],
                    name=data["name"],
                    profile_id=data["profile_id"],
                    tenant_id=row["tenant_id"]
                )
            )
        return users


    async def remove_record_share(self, record_id: str, user_id: str) -> None:
        """Removes explicit record-level sharing for a user."""
        tenant_id = require_tenant()
        query = "DELETE FROM record_shares WHERE tenant_id = $1 AND record_id = $2 AND user_id = $3;"
        async with self.pool.acquire() as conn:
            await conn.execute(query, tenant_id, record_id, user_id)

    async def delete_user(self, user_id: str) -> None:
        """Removes the identity login from the security layer (this tenant only)."""
        tenant_id = require_tenant()
        query = "DELETE FROM erp_users WHERE tenant_id = $1 AND user_id = $2;"
        async with self.pool.acquire() as conn:
            await conn.execute(query, tenant_id, user_id)

    async def delete_profile(self, profile_id: str) -> None:
        """Removes the profile from the security layer (this tenant only)."""
        tenant_id = require_tenant()
        query = "DELETE FROM erp_profiles WHERE tenant_id = $1 AND profile_id = $2;"
        async with self.pool.acquire() as conn:
            await conn.execute(query, tenant_id, profile_id)
