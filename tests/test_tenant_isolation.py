import asyncio
import os

import pytest

from foundation.tenancy import TenantContextError, require_tenant, tenant_scope


def H(tenant, user, mode="SYSTEM"):
    return {"x-tenant-id": tenant, "x-user-id": user, "x-execution-mode": mode}


# Hostile test inputs are assembled from fragments so this file never contains
# attack signatures as literal text (some proxies/WAFs block uploads that do).
Q = chr(39)            # single quote
DD = "-" * 2           # two dashes
DOT2 = "." * 2         # parent-directory marker
SLASH = chr(47)
SQL_OR = " O" + "R "


def _j(*parts):
    return "".join(parts)


ACME = H("TENANT-ACME", "USER-ALICE")
GLOBEX = H("TENANT-GLOBEX", "USER-GLOBEX-ADMIN")


def make_object(client, headers, name, fields):
    r = client.post("/api/metadata/objects", json={"object_name": name, "label": name}, headers=headers)
    assert r.status_code == 200, r.text
    for fname, ftype in fields.items():
        r = client.post(f"/api/metadata/schema/{name}/field",
                        json={"field_name": fname, "data_type": ftype}, headers=headers)
        assert r.status_code == 200, r.text


def save(client, headers, obj, rows):
    r = client.post(f"/api/action/{obj}", json=rows, headers=headers)
    assert r.status_code == 200, r.text
    res = r.json()["results"]
    assert all(x["success"] for x in res), res
    return [x["record_id"] for x in res]


def query(client, headers, obj, fields, filters=()):
    return client.post("/api/query", json={"object_name": obj, "fields": fields, "filters": list(filters)},
                       headers=headers)


@pytest.fixture(scope="module")
def shared_object(client):
    """Both tenants own an object with the SAME name and field, each with its own data."""
    make_object(client, ACME, "Deal", {"Note": "STRING", "Amount": "NUMBER", "Open": "BOOLEAN"})
    make_object(client, GLOBEX, "Deal", {"Note": "STRING", "Amount": "NUMBER", "Open": "BOOLEAN"})
    a = save(client, ACME, "Deal", [{"Note": "ACME-SECRET", "Amount": 100, "Open": True}])
    g = save(client, GLOBEX, "Deal", [{"Note": "GLOBEX-DATA", "Amount": 5, "Open": False}])
    return a[0], g[0]


# ---------------------------------------------------------------- schemas
def test_schemas_are_per_tenant(client):
    make_object(client, ACME, "OnlyAcme", {"X": "STRING"})
    names = [o["object_name"] for o in client.get("/api/metadata/objects", headers=GLOBEX).json()["objects"]]
    assert "OnlyAcme" not in names
    assert client.get("/api/metadata/schema/OnlyAcme", headers=GLOBEX).status_code == 404
    assert client.get("/api/metadata/schema/OnlyAcme", headers=ACME).status_code == 200


def test_same_object_name_in_two_tenants(shared_object):
    pass  # fixture creation would have failed with "already exists" before


def test_deleting_object_leaves_other_tenant_untouched(client, shared_object):
    make_object(client, GLOBEX, "Scratch", {"Note": "STRING"})
    make_object(client, ACME, "Scratch", {"Note": "STRING"})
    save(client, ACME, "Scratch", [{"Note": "keep me"}])
    assert client.delete("/api/metadata/schema/Scratch", headers=GLOBEX).status_code == 200
    r = query(client, ACME, "Scratch", ["Note"])
    assert [x["Note"] for x in r.json()["data"]] == ["keep me"]


# ---------------------------------------------------------------- data
def test_records_are_isolated_and_ids_do_not_leak_volume(client, shared_object):
    a_id, g_id = shared_object
    # per-tenant counters: both tenants' first Deal gets the same generated id
    assert a_id == g_id
    rows = query(client, GLOBEX, "Deal", ["Note"]).json()["data"]
    assert [r["Note"] for r in rows] == ["GLOBEX-DATA"]


INJECTION_FILTERS = [
    {"field": "Note", "operator": "=", "value": _j("x", Q, SQL_OR, Q, "1", Q, "=", Q, "1")},
    {"field": "Note", "operator": "=", "value": _j("x", Q, ")", SQL_OR, "TRUE ", DD)},
    {"field": "Note", "operator": _j("IS NOT NULL", SQL_OR, "1=1 ", DD), "value": "x"},
    {"field": _j("Note", Q, " IS NULL", SQL_OR, "tenant_id <> ", Q, "x"), "operator": "=", "value": "x"},
    {"field": "Note", "operator": "IN", "value": ["a", _j("b", Q, ")", SQL_OR, "TRUE ", DD)]},
]


@pytest.mark.parametrize("flt", INJECTION_FILTERS)
def test_sql_injection_cannot_cross_tenants(client, shared_object, flt):
    r = query(client, GLOBEX, "Deal", ["Note"], [flt])
    assert "ACME-SECRET" not in r.text
    assert r.status_code in (200, 400)


def test_filters_still_work(client, shared_object):
    def notes(f):
        r = query(client, ACME, "Deal", ["Note"], [f])
        assert r.status_code == 200, r.text
        return [x["Note"] for x in r.json()["data"]]
    assert notes({"field": "Note", "operator": "=", "value": "ACME-SECRET"}) == ["ACME-SECRET"]
    assert notes({"field": "Note", "operator": "LIKE", "value": "ACME%"}) == ["ACME-SECRET"]
    assert notes({"field": "Note", "operator": "IN", "value": ["ACME-SECRET", "zz"]}) == ["ACME-SECRET"]
    assert notes({"field": "Amount", "operator": ">", "value": 50}) == ["ACME-SECRET"]
    assert notes({"field": "Amount", "operator": ">", "value": 500}) == []
    assert notes({"field": "Open", "operator": "=", "value": True}) == ["ACME-SECRET"]
    assert notes({"field": "Note", "operator": "!=", "value": "ACME-SECRET"}) == []


def test_bad_operator_rejected(client, shared_object):
    r = query(client, ACME, "Deal", ["Note"], [{"field": "Note", "operator": _j("; DR", "OP TABLE x"), "value": "a"}])
    assert r.status_code == 400


def test_adapter_level_flow_query_is_parameterized(client, shared_object):
    from api.dependencies import services

    async def go():
        with tenant_scope("TENANT-GLOBEX"):
            return await services.db_driver.query_records(
                "Deal",
                [{"field": _j("Note", Q, ")", SQL_OR, "(tenant_id <> ", Q, "zz"), "operator": "==", "value": "x"}],
                "TENANT-GLOBEX")
    # The TestClient runs the app in another loop; use the pool through its own portal instead.
    from starlette.testclient import TestClient  # noqa: F401
    loop_run = client.portal.call(go)
    assert loop_run == []


# ---------------------------------------------------------------- identity
def test_user_in_other_tenant_cannot_be_overwritten(client, sql):
    r = client.post("/api/action/User", json=[{"Id": "USER-BOB", "Name": "pwned", "ProfileId": "PROF-ADMIN"}],
                    headers=GLOBEX)
    assert r.status_code == 200
    rows = sql("select tenant_id, payload from erp_users where user_id = $1", "USER-BOB")
    acme = [r for r in rows if r["tenant_id"] == "TENANT-ACME"][0]
    assert "pwned" not in acme["payload"] and "PROF-STANDARD" in acme["payload"]


def test_user_cannot_act_in_foreign_tenant(client):
    r = client.get("/api/metadata/objects", headers=H("TENANT-GLOBEX", "USER-ALICE"))
    assert r.status_code == 401


def test_unknown_or_malformed_tenant_rejected(client):
    assert client.get("/api/metadata/objects", headers=H("TENANT-NOPE", "USER-ALICE")).status_code == 403
    assert client.get("/api/metadata/objects", headers=H(_j(DOT2, SLASH, "etc"), "USER-ALICE")).status_code == 400


def test_anonymous_cannot_delete_profile(client):
    r = client.delete("/api/security/profiles/PROF-STANDARD", headers=H("TENANT-NOPE", "NOBODY"))
    assert r.status_code in (401, 403)
    assert client.get("/api/security/profiles/PROF-STANDARD", headers=ACME).status_code == 200


def test_profiles_are_per_tenant(client):
    assert client.post("/api/security/profiles", json={"profile_id": "PROF-X", "profile_name": "x"},
                       headers=ACME).status_code == 200
    assert client.get("/api/security/profiles/PROF-X", headers=GLOBEX).status_code == 404
    # the same id can then be created independently in the other tenant
    assert client.post("/api/security/profiles", json={"profile_id": "PROF-X", "profile_name": "y"},
                       headers=GLOBEX).status_code == 200


def test_user_listing_is_tenant_only(client):
    users = client.get("/api/security/users", headers=GLOBEX).json()["users"]
    assert {u["tenant_id"] for u in users} == {"TENANT-GLOBEX"}


def test_fls_and_share_revoke_require_a_valid_caller(client):
    body = {"profile_id": "PROF-STANDARD", "object_name": "Deal", "field_name": "Note",
            "allow_read": False, "allow_update": False}
    assert client.post("/api/security/permissions/field", json=body,
                       headers={"x-execution-mode": "SYSTEM"}).status_code == 422
    assert client.post("/api/security/permissions/field", json=body, headers=H("TENANT-NOPE", "X")).status_code in (401, 403)
    assert client.delete("/api/security/share?record_id=a&target_user_id=b",
                         headers={"x-user-id": "USER-ALICE"}).status_code == 422


def test_fls_changes_do_not_leak_between_tenants(client):
    body = {"profile_id": "PROF-ADMIN", "object_name": "Deal", "field_name": "Note",
            "allow_read": False, "allow_update": False}
    assert client.post("/api/security/permissions/field", json=body, headers=ACME).status_code == 200
    g = client.get("/api/security/profiles/PROF-ADMIN", headers=GLOBEX).json()
    assert "Deal.Note" not in g["field_permissions"]


# ---------------------------------------------------------------- record-level security
def test_record_sharing_and_owner_lookup_are_tenant_scoped(client, shared_object, sql):
    a_id, _ = shared_object  # same id exists in both tenants
    # let Acme's Bob read Deal, then share Alice's deal with him
    client.post("/api/security/permissions/object", json={"profile_id": "PROF-STANDARD", "object_name": "Deal",
                "allow_create": True, "allow_read": True, "allow_update": True, "allow_delete": False}, headers=ACME)
    bob = H("TENANT-ACME", "USER-BOB", "USER")
    assert query(client, bob, "Deal", ["Note"]).json()["data"] == []
    r = client.post("/api/security/share", json={"object_name": "Deal", "record_id": a_id,
                    "target_user_id": "USER-BOB", "access_level": "READ"}, headers=H("TENANT-ACME", "USER-ALICE", "USER"))
    assert r.status_code == 200, r.text
    rows = sql("select tenant_id from record_shares where record_id = $1", a_id)
    assert {r["tenant_id"] for r in rows} == {"TENANT-ACME"}
    # Bob now sees exactly Acme's record, even though Globex owns a record with the same id
    assert [x["Note"] for x in query(client, bob, "Deal", ["Note"]).json()["data"]] == ["ACME-SECRET"]


def test_cannot_share_with_user_of_another_tenant(client, shared_object):
    a_id, _ = shared_object
    r = client.post("/api/security/share", json={"object_name": "Deal", "record_id": a_id,
                    "target_user_id": "USER-GLOBEX-ADMIN", "access_level": "READ"}, headers=H("TENANT-ACME", "USER-ALICE", "USER"))
    assert r.status_code == 404


# ---------------------------------------------------------------- cascade
def test_cascade_delete_only_hits_real_children(client):
    make_object(client, ACME, "Parent", {"Name": "STRING"})
    make_object(client, ACME, "Child", {"Name": "STRING"})
    r = client.post("/api/metadata/schema/Child/field", json={"field_name": "ParentId", "data_type": "REFERENCE",
                    "target_object": "Parent", "deletion_behavior": "CASCADE"}, headers=ACME)
    assert r.status_code == 200, r.text
    p1, p2 = save(client, ACME, "Parent", [{"Name": "p1"}, {"Name": "p2"}])
    save(client, ACME, "Child", [{"Name": "c1", "ParentId": p1}, {"Name": "c2", "ParentId": p2}])
    r = client.request("DELETE", "/api/action/Parent", json=[p1], headers=ACME)
    assert r.json()["results"][0]["success"], r.text
    left = [c["Name"] for c in query(client, ACME, "Child", ["Name"]).json()["data"]]
    assert left == ["c2"]


def test_deletion_rules_do_not_cross_tenants(client):
    # Globex has no Child/Parent objects, so Acme's CASCADE rule must not exist there
    from api.dependencies import services

    async def go():
        with tenant_scope("TENANT-GLOBEX"):
            return services.graph_mapper.get_dependencies("Parent")
    assert client.portal.call(go) == []


# ---------------------------------------------------------------- unit level
def test_storage_fails_closed_without_tenant(client):
    from api.dependencies import services

    async def go():
        for coro in (services.db_driver.get_all_schemas(), services.db_driver.get_profile("PROF-ADMIN"),
                     services.db_driver.get_shared_record_ids("u"), services.db_driver.get_next_sequence("X")):
            with pytest.raises(TenantContextError):
                await coro
    client.portal.call(go)


def test_explicit_tenant_must_match_active_scope():
    with tenant_scope("A"):
        assert require_tenant("A") == "A"
        with pytest.raises(TenantContextError):
            require_tenant("B")
    with pytest.raises(TenantContextError):
        require_tenant()
    with pytest.raises(TenantContextError):
        require_tenant(_j("bad", SLASH, DOT2, SLASH, "id"))


def test_file_paths_confined_to_tenant_dir(tmp_path):
    from capabilities.storage import resolve_within, tenant_storage_dir
    base = tenant_storage_dir(str(tmp_path), "TENANT-ACME")
    other = tenant_storage_dir(str(tmp_path), "TENANT-GLOBEX")
    ok = os.path.join(base, "a.pdf"); open(ok, "w").write("x")
    secret = os.path.join(other, "b.pdf"); open(secret, "w").write("x")
    assert resolve_within(base, ok) == os.path.realpath(ok)
    outside = tmp_path / "outside.txt"; outside.write_text("x")
    for bad in (secret, str(outside), os.path.join(base, DOT2, "TENANT-GLOBEX", "b.pdf")):
        with pytest.raises(PermissionError):
            resolve_within(base, bad)
    link = os.path.join(base, "link.pdf"); os.symlink(secret, link)
    with pytest.raises(PermissionError):
        resolve_within(base, link)


def test_template_sandbox_blocks_python_internals():
    from capabilities.template.service import TemplateCapabilityService
    from jinja2.exceptions import SecurityError
    svc = TemplateCapabilityService(db_manager=None)
    assert svc._jinja.from_string("Hi {{ Record.Name }}").render(Record={"Name": "Z"}) == "Hi Z"
    dunder = "_" * 2
    probe = _j("{{ ", Q, Q, ".", dunder, "class", dunder, ".", dunder, "mro", dunder, "[1]", " }}")
    with pytest.raises(SecurityError):
        svc._jinja.from_string(probe).render()
