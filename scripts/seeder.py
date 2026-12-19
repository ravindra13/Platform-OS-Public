# seeders/seeder.py

import os
from foundation.core.security_types import Profile, User, ObjectPermission
from foundation.core.sovereignty_types import DataRegion
from foundation.tenancy import tenant_scope
from scripts.provisioning import provision_tenant_metadata

# Import your industry-specific seeder
# from scripts.seeder_hospital_safe import seed_hms_metadata
# from scripts.seeder_procurement_safe import seed_procurement_metadata


def _admin_profile() -> Profile:
    return Profile(
        profile_id='PROF-ADMIN',
        profile_name='System Administrator',
        object_permissions={
            "User": ObjectPermission(allow_create=True, allow_read=True, allow_update=True, allow_delete=True,
                                     allow_view_all=True, allow_modify_all=True),
            "Profile": ObjectPermission(allow_create=True, allow_read=True, allow_update=True, allow_delete=True,
                                        allow_view_all=True, allow_modify_all=True)
        },
        field_permissions={}
    )


def _standard_profile() -> Profile:
    return Profile(
        profile_id='PROF-STANDARD',
        profile_name='Standard User',
        object_permissions={
            "User": ObjectPermission(allow_create=False, allow_read=True, allow_update=False, allow_delete=False),
            "Profile": ObjectPermission(allow_create=False, allow_read=True, allow_update=False, allow_delete=False)
        },
        field_permissions={}
    )


# Every tenant owns its own profiles and users (the same ids may exist in several tenants).
TENANT_SEEDS = [
    {
        "tenant_id": "TENANT-ACME",
        "region": DataRegion.EU_CENTRAL,
        "profiles": [_admin_profile, _standard_profile],
        "users": [
            ("USER-ALICE", "Alice", "PROF-ADMIN"),
            ("USER-BOB", "Bob", "PROF-STANDARD"),
        ],
        "admin_user": "USER-ALICE",
    },
    {
        "tenant_id": "TENANT-GLOBEX",
        "region": DataRegion.EU_CENTRAL,
        "profiles": [_admin_profile],
        "users": [
            ("USER-GLOBEX-ADMIN", "Globex Admin", "PROF-ADMIN"),
        ],
        "admin_user": "USER-GLOBEX-ADMIN",
    },
]


async def _seed_tenant_identity(services, seed: dict) -> None:
    """Creates a tenant's seed profiles/users if missing, then mirrors them as Profile/User records."""
    tenant_id = seed["tenant_id"]

    with tenant_scope(tenant_id):
        new_profiles = []
        for make_profile in seed["profiles"]:
            profile = make_profile()
            if not await services.sec_repo.get_profile(profile.profile_id):
                await services.sec_repo.save_profile(profile)
                new_profiles.append(profile)

        new_users = []
        for user_id, name, profile_id in seed["users"]:
            if not await services.sec_repo.get_user(user_id, tenant_id):
                await services.sec_repo.save_user(User(
                    user_id=user_id, name=name, profile_id=profile_id, tenant_id=tenant_id
                ))
                new_users.append((user_id, name, profile_id))

        if not new_profiles and not new_users:
            print(f"[Seeder] Foundation already exists for {tenant_id}. Bypassing seed to preserve data.")
            return

        print(f"[Seeder] Seeding profiles and users for {tenant_id}...")

        # Prepare a SYSTEM-level request context using the standard manager
        req_context, _ = await services.req_manager.prepare_request(
            tenant_id=tenant_id,
            user_id=seed["admin_user"],
            payloads=[],
            initial_mode="SYSTEM"
        )

        # --- SEED PROFILES VIA PIPELINE ---
        if new_profiles:
            print(f"[Seeder] Pushing Profile records through the Action Pipeline ({tenant_id})...")
            profile_results = await services.action_pipeline.execute_save(
                object_name="Profile",
                payloads=[{"Id": p.profile_id, "Name": p.profile_name} for p in new_profiles],
                context=req_context
            )
            for r in profile_results:
                if not r.success:
                    print(f"[Seeder ERROR] Failed to insert Profile: {r.errors}")

        # --- SEED USERS VIA PIPELINE ---
        # Because has_owner=False, the pipeline skips OwnerId injection, avoiding the FK Paradox.
        if new_users:
            print(f"[Seeder] Pushing User records through the Action Pipeline ({tenant_id})...")
            user_results = await services.action_pipeline.execute_save(
                object_name="User",
                payloads=[{"Id": uid, "Name": name, "ProfileId": pid} for uid, name, pid in new_users],
                context=req_context
            )
            for r in user_results:
                if not r.success:
                    print(f"[Seeder ERROR] Failed to insert User: {r.errors}")


async def seed_initial_metadata(services) -> None:
    print("[Seeder] Bootstrapping core platform foundation...")

    # Fetch the URL from the environment variable
    db_url = os.environ.get("POSTGRES_DSN", "postgresql://postgres:1234@localhost:5432/my_erp_db")

    # 1. Register every tenant with the sovereignty router (in-memory, so on every start)
    for seed in TENANT_SEEDS:
        services.sovereignty_router.onboard_tenant(
            tenant_id=seed["tenant_id"],
            region=seed["region"],
            connection_string=db_url,
            read_replica_url=db_url
        )

    # 2. Give each tenant its own baseline metadata, then its seed identities
    for seed in TENANT_SEEDS:
        await provision_tenant_metadata(services, seed["tenant_id"])
        await _seed_tenant_identity(services, seed)

    print("[Seeder] Platform OS foundation initialized successfully.")
