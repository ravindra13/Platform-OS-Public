"""View All / Modify All record-level overrides (runs against the real test database, like the other tests)."""
import pytest

ACME_ADMIN = {"x-tenant-id": "TENANT-ACME", "x-user-id": "USER-ALICE", "x-execution-mode": "SYSTEM"}
BOB = {"x-tenant-id": "TENANT-ACME", "x-user-id": "USER-BOB", "x-execution-mode": "USER"}
GLOBEX = {"x-tenant-id": "TENANT-GLOBEX", "x-user-id": "USER-GLOBEX-ADMIN", "x-execution-mode": "SYSTEM"}
OBJ = "VmDoc"


def perm(client, headers=ACME_ADMIN, profile="PROF-STANDARD", **flags):
    body = {"profile_id": profile, "object_name": OBJ, "allow_create": True, "allow_read": True,
            "allow_update": True, "allow_delete": True, **flags}
    return client.post("/api/security/permissions/object", json=body, headers=headers)


def saved(client, headers, rows, obj=OBJ):
    r = client.post(f"/api/action/{obj}", json=rows, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()["results"]


def names(client, headers):
    r = client.post("/api/query", json={"object_name": OBJ, "fields": ["Title"], "filters": []}, headers=headers)
    assert r.status_code == 200, r.text
    return sorted(x["Title"] for x in r.json()["data"])


def flags(client, profile="PROF-STANDARD", headers=ACME_ADMIN):
    p = client.get(f"/api/security/profiles/{profile}", headers=headers).json()["object_permissions"].get(OBJ, {})
    return p.get("allow_view_all"), p.get("allow_modify_all")


@pytest.fixture(scope="module")
def docs(client):
    assert client.post("/api/metadata/objects", json={"object_name": OBJ, "label": OBJ}, headers=ACME_ADMIN).status_code == 200
    assert client.post(f"/api/metadata/schema/{OBJ}/field", json={"field_name": "Title", "data_type": "STRING"},
                       headers=ACME_ADMIN).status_code == 200
    assert perm(client).status_code == 200                       # plain CRUD, no overrides
    alice = saved(client, ACME_ADMIN, [{"Title": "alice-doc"}])[0]
    bob = saved(client, BOB, [{"Title": "bob-doc"}])[0]
    assert alice["success"] and bob["success"], (alice, bob)
    return {"alice": alice["record_id"], "bob": bob["record_id"]}


def test_without_overrides_a_user_sees_only_own_records(client, docs):
    assert names(client, BOB) == ["bob-doc"]


def test_view_all_shows_every_record_but_does_not_allow_edits(client, docs):
    assert perm(client, allow_view_all=True).status_code == 200
    assert names(client, BOB) == ["alice-doc", "bob-doc"]
    res = saved(client, BOB, [{"Id": docs["alice"], "Title": "hijacked"}])[0]
    assert res["success"] is False                                 # reading is not editing
    assert names(client, BOB) == ["alice-doc", "bob-doc"]


def test_editing_plain_crud_does_not_switch_overrides_off(client, docs):
    assert perm(client, allow_delete=False).status_code == 200     # flags omitted -> preserved
    assert flags(client) == (True, False)
    assert names(client, BOB) == ["alice-doc", "bob-doc"]


def test_modify_all_allows_edit_and_delete_of_other_peoples_records(client, docs):
    assert perm(client, allow_modify_all=True, allow_delete=True).status_code == 200
    assert flags(client) == (True, True)
    assert saved(client, BOB, [{"Id": docs["alice"], "Title": "fixed-by-bob"}])[0]["success"] is True
    assert names(client, BOB) == ["bob-doc", "fixed-by-bob"]
    r = client.request("DELETE", f"/api/action/{OBJ}", json=[docs["alice"]], headers=BOB)
    assert r.status_code == 200 and r.json()["results"][0]["success"] is True
    assert names(client, BOB) == ["bob-doc"]


def test_modify_all_alone_also_lets_the_user_read_everything(client, docs):
    saved(client, ACME_ADMIN, [{"Title": "alice-again"}])
    assert perm(client, allow_view_all=False, allow_modify_all=True).status_code == 200
    assert "alice-again" in names(client, BOB)


def test_an_override_can_be_switched_off_explicitly(client, docs):
    assert perm(client, allow_view_all=False, allow_modify_all=False).status_code == 200
    assert flags(client) == (False, False)
    assert names(client, BOB) == ["bob-doc"]


def test_an_override_never_grants_the_underlying_right(client, docs):
    assert perm(client, allow_read=False, allow_view_all=True).status_code == 400
    assert perm(client, allow_update=False, allow_modify_all=True).status_code == 400
    assert flags(client) == (False, False)                          # rejected requests change nothing


def test_overrides_do_not_cross_tenants(client, docs):
    client.post("/api/metadata/objects", json={"object_name": OBJ, "label": OBJ}, headers=GLOBEX)
    client.post(f"/api/metadata/schema/{OBJ}/field", json={"field_name": "Title", "data_type": "STRING"}, headers=GLOBEX)
    saved(client, GLOBEX, [{"Title": "globex-secret"}])
    assert perm(client, allow_view_all=True, allow_modify_all=True).status_code == 200
    assert "globex-secret" not in names(client, BOB)
    assert flags(client, headers=GLOBEX, profile="PROF-ADMIN") == (None, None)   # Globex untouched


def test_new_installs_give_the_administrator_profile_the_overrides(client):
    p = client.get("/api/security/profiles/PROF-ADMIN", headers=ACME_ADMIN).json()["object_permissions"]
    assert p["User"]["allow_view_all"] and p["User"]["allow_modify_all"]
    assert p["Profile"]["allow_view_all"] and p["Profile"]["allow_modify_all"]


def test_deploying_an_app_gives_the_administrator_the_overrides(client):
    app = {"module_name": "VmApp", "objects": [{"object_name": "VmAppThing", "label": "Thing",
           "fields": [{"field_name": "Name", "data_type": "STRING"}]}]}
    r = client.post("/api/metadata/orchestrate/import", json=app, headers=GLOBEX)
    assert r.status_code == 200, r.text
    p = client.get("/api/security/profiles/PROF-ADMIN", headers=GLOBEX).json()["object_permissions"]["VmAppThing"]
    assert p["allow_view_all"] is True and p["allow_modify_all"] is True


# ---------------------------------------------------------------- the Core method and the AI tool that shares it (no database needed)
import asyncio

from foundation.core.security_types import ObjectPermission, Profile
from foundation.security.security_policy_core import SecurityPolicyCore


class _FakeRepo:
    def __init__(self, profile):
        self.profile = profile
        self.saved = 0

    async def get_profile(self, profile_id):
        return self.profile if self.profile and self.profile.profile_id == profile_id else None

    async def save_profile(self, profile):
        self.saved += 1


def _core(**perm):
    base = dict(allow_create=False, allow_read=False, allow_update=False, allow_delete=False)
    profile = Profile(profile_id="P", profile_name="P", object_permissions={"Doc": ObjectPermission(**{**base, **perm})})
    return SecurityPolicyCore(_FakeRepo(profile)), profile


def test_core_keeps_overrides_when_only_crud_is_edited():
    core, profile = _core(allow_create=True, allow_read=True, allow_update=True, allow_delete=True,
                          allow_view_all=True, allow_modify_all=True)
    asyncio.run(core.update_object_permission("P", "Doc", False, True, True, False))
    p = profile.object_permissions["Doc"]
    assert (p.allow_create, p.allow_delete) == (False, False)
    assert (p.allow_view_all, p.allow_modify_all) == (True, True)


def test_core_rejects_overrides_without_the_base_right_and_changes_nothing():
    core, profile = _core(allow_read=True, allow_update=True)
    with pytest.raises(ValueError):
        asyncio.run(core.update_object_permission("P", "Doc", False, False, False, False, allow_view_all=True))
    with pytest.raises(ValueError):
        asyncio.run(core.update_object_permission("P", "Doc", False, True, False, False, allow_modify_all=True))
    assert core.repo.saved == 0 and profile.object_permissions["Doc"].allow_view_all is False


def test_core_reports_an_unknown_profile():
    core, _ = _core(allow_read=True)
    with pytest.raises(LookupError):
        asyncio.run(core.update_object_permission("NOPE", "Doc", True, True, True, True))


def test_ai_tool_uses_the_same_rules_and_does_not_wipe_overrides():
    """Runs through the real AI dispatcher: the AI path must obey the core's rules, and keep what it was not asked to change."""
    import types
    from api.ai.handlers import ToolContext
    from api.ai.registry import execute_tool
    core, profile = _core(allow_create=True, allow_read=True, allow_update=True, allow_delete=True,
                          allow_view_all=True, allow_modify_all=True)

    class _Engine:
        async def get_object_blueprint(self, name):
            return object() if name == "Doc" else None
    ctx = ToolContext(
        req_context=types.SimpleNamespace(mode="SYSTEM", user=types.SimpleNamespace(user_id="u", tenant_id="t")),
        services=types.SimpleNamespace(security_core=core, sec_repo=core.repo, schema_engine=_Engine()))

    def run(args):
        return asyncio.run(execute_tool("update_object_permissions", args, ctx))
    ok = run({"profile_id": "P", "object_name": "Doc", "allow_read": True, "allow_update": True})
    assert ok["status"] == "Success"
    assert profile.object_permissions["Doc"].allow_view_all and profile.object_permissions["Doc"].allow_modify_all
    assert profile.object_permissions["Doc"].allow_create and profile.object_permissions["Doc"].allow_delete      # not asked: kept
    bad = run({"profile_id": "P", "object_name": "Doc", "allow_read": False})      # would leave View All without Read
    assert "require the Read permission" in bad["error"]
    assert run({"profile_id": "X", "object_name": "Doc"})["error"] == "Profile 'X' not found."
