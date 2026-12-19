"""
Regression tests for the metadata engine: names and values, deletes and their dependents, rollups, flows,
atomicity, manifest deployment and concurrent metadata edits.

Runs against the real test database like the other tests:

    TEST_POSTGRES_DSN=postgresql://postgres:pw@localhost:5432/erp_test pytest tests/test_metadata_integrity.py -q
"""
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

ADMIN = {"x-tenant-id": "TENANT-ACME", "x-user-id": "USER-ALICE", "x-execution-mode": "SYSTEM"}
ALICE = {"x-tenant-id": "TENANT-ACME", "x-user-id": "USER-ALICE", "x-execution-mode": "USER"}
BOB = {"x-tenant-id": "TENANT-ACME", "x-user-id": "USER-BOB", "x-execution-mode": "USER"}
SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts")


# ---------------------------------------------------------------------------------------------- helpers
def _post(client, path, body, headers=ADMIN):
    return client.post(path, json=body, headers=headers)


def make_object(client, name, fields=()):
    r = _post(client, "/api/metadata/objects", {"object_name": name, "label": name})
    assert r.status_code == 200, r.text
    for f in fields:
        r = _post(client, f"/api/metadata/schema/{name}/field", f)
        assert r.status_code == 200, (name, f, r.text)
    grant(client, name)


def grant(client, obj, profile="PROF-ADMIN", **flags):
    body = {"profile_id": profile, "object_name": obj, "allow_create": True, "allow_read": True,
            "allow_update": True, "allow_delete": True, "allow_view_all": profile == "PROF-ADMIN",
            "allow_modify_all": profile == "PROF-ADMIN", **flags}
    assert _post(client, "/api/security/permissions/object", body).status_code == 200


def add_field(client, obj, **body):
    return _post(client, f"/api/metadata/schema/{obj}/field", body)


def drop_object(client, name):
    return client.delete(f"/api/metadata/schema/{name}", headers=ADMIN)


def drop_group(client, parent, child):
    """Tear down a parent/child pair in the order the dependency guard requires: rollups first, then child, then parent."""
    schema = client.get(f"/api/metadata/schema/{parent}", headers=ADMIN)
    if schema.status_code == 200:
        for f in schema.json()["fields"]:
            if f["data_type"] == "ROLLUP_SUMMARY":
                client.delete(f"/api/metadata/schema/{parent}/field/{f['field_name']}", headers=ADMIN)
    drop_object(client, child)
    drop_object(client, parent)


def save(client, obj, rows, headers=ALICE):
    r = client.post(f"/api/action/{obj}", json=rows, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()["results"]


def one(client, obj, record_id, fields):
    r = client.post("/api/query", json={"object_name": obj, "fields": fields,
                                        "filters": [{"field": "Id", "operator": "=", "value": record_id}]}, headers=ALICE)
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    return data[0] if data else None


def rows(client, obj, fields, headers=ALICE):
    r = client.post("/api/query", json={"object_name": obj, "fields": fields, "filters": []}, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()["data"]


def flow_body(fid, obj, steps, **extra):
    return {"flow_id": fid, "target_object": obj, "trigger_event": "ON_CREATE", "execution_phase": "BEFORE_SAVE",
            "variables": [], "steps": steps, **extra}


def assign(field, value, sid="a1"):
    return {"step_id": sid, "function_name": "ASSIGN_VARIABLES", "config": {"assignments": [{"field": field, "value": value}]}}


# ------------------------------------------------------------------------------ names, labels, definitions
def test_trailing_newline_is_not_a_valid_identifier(client):
    assert _post(client, "/api/metadata/objects", {"object_name": "MiNl\n", "label": "x"}).status_code == 400
    make_object(client, "MiNames", [{"field_name": "Qty", "data_type": "NUMBER"}])
    assert add_field(client, "MiNames", field_name="Bad\n", data_type="STRING").status_code == 400
    r = _post(client, "/api/metadata/schema/MiNames/validation-rule",
              {"rule_id": "R1\n", "error_condition_expr": "Qty > 1", "error_message": "m"})
    assert r.status_code == 400
    assert _post(client, "/api/metadata/flows", flow_body("F1\n", "MiNames", [assign("Record.Qty", 1)])).status_code == 400


def test_case_collisions_and_reserved_names_are_refused(client):
    make_object(client, "MiCase", [{"field_name": "Name", "data_type": "STRING"}])
    assert _post(client, "/api/metadata/objects", {"object_name": "MICASE", "label": "x"}).status_code == 400
    assert add_field(client, "MiCase", field_name="name", data_type="STRING").status_code == 400
    assert _post(client, "/api/metadata/objects", {"object_name": "class", "label": "x"}).status_code == 400
    for reserved in ("Record", "Prior", "UPPER", "NOW"):
        assert add_field(client, "MiCase", field_name=reserved, data_type="STRING").status_code == 400, reserved
    assert _post(client, "/api/metadata/objects", {"object_name": "sys_Mine", "label": "x"}).status_code == 400


def test_field_cannot_clash_with_a_reference_navigation_name(client):
    make_object(client, "MiNavT")
    make_object(client, "MiNav")
    assert add_field(client, "MiNav", field_name="BuyerId", data_type="REFERENCE", target_object="MiNavT").status_code == 200
    assert add_field(client, "MiNav", field_name="Buyer", data_type="STRING").status_code == 400


@pytest.mark.parametrize("label", ["<script>alert(1)</script>", "<img src=x onerror=alert(1)>", "", "   ", "x" * 500])
def test_labels_are_sanitised(client, label):
    r = _post(client, "/api/metadata/objects", {"object_name": "MiLabel", "label": label})
    assert r.status_code == 400, r.text
    drop_object(client, "MiLabel")


def test_changing_the_type_of_an_existing_field_is_refused(client):
    make_object(client, "MiType", [{"field_name": "Qty", "data_type": "NUMBER"}])
    assert save(client, "MiType", [{"Qty": 5}])[0]["success"]
    r = add_field(client, "MiType", field_name="Qty", data_type="STRING", required=True)
    assert r.status_code == 400 and "data type" in r.text
    assert save(client, "MiType", [{"Qty": 6}])[0]["success"]          # existing data still valid


def test_reference_target_and_lookup_filter_must_exist(client):
    make_object(client, "MiRef")
    assert add_field(client, "MiRef", field_name="XId", data_type="REFERENCE", target_object="NoSuchObject").status_code == 400
    make_object(client, "MiRefT", [{"field_name": "Active", "data_type": "BOOLEAN"}])
    r = add_field(client, "MiRef", field_name="TId", data_type="REFERENCE", target_object="MiRefT", filter_expression="Nope == 1")
    assert r.status_code == 400
    r = add_field(client, "MiRef", field_name="TId", data_type="REFERENCE", target_object="MiRefT", filter_expression="Active == True")
    assert r.status_code == 200, r.text


# -------------------------------------------------------------------------------------- value hygiene
@pytest.fixture(scope="module")
def values(client):
    make_object(client, "MiVal", [{"field_name": "Req", "data_type": "STRING", "required": True},
                                  {"field_name": "N", "data_type": "NUMBER"}, {"field_name": "D", "data_type": "DATE"},
                                  {"field_name": "E", "data_type": "EMAIL"}, {"field_name": "P", "data_type": "PICKLIST", "allowed_values": ["A", "B"]}])


@pytest.mark.parametrize("field,value", [("D", "2026-12-19\n"), ("E", "a@b.com\n"), ("D", "2026-02-30"), ("E", "a b@c.com")])
def test_malformed_values_are_rejected(client, values, field, value):
    assert not save(client, "MiVal", [{"Req": "x", field: value}])[0]["success"]


def test_undeclared_keys_are_rejected_and_never_stored(client, values, sql):
    res = save(client, "MiVal", [{"Req": "x", "Hacker": "1", "__proto__": {"a": 1}}])[0]
    assert not res["success"] and "Unknown field" in res["errors"][0]
    assert not sql("select 1 from erp_records where object_name='MiVal' and payload ? 'Hacker'")


@pytest.mark.parametrize("field", ["N", "D", "E", "P"])
def test_blank_string_in_a_non_text_field_is_stored_as_null(client, values, sql, field):
    res = save(client, "MiVal", [{"Req": "x", field: ""}])[0]
    assert res["success"], res
    v = sql("select payload->$2 AS v from erp_records where id=$1 and object_name='MiVal'", res["record_id"], field)
    assert v[0]["v"] is None or json.loads(v[0]["v"]) is None


def test_system_fields_cannot_be_forged(client, values, sql):
    res = save(client, "MiVal", [{"Req": "x", "CreatedById": "USER-BOB", "DisplayId": "MIV-99999"}])[0]     # a real user: forged
    assert res["success"], res
    row = sql("select payload->>'CreatedById' AS c, payload->>'DisplayId' AS d from erp_records where id=$1 and object_name='MiVal'",
              res["record_id"])[0]
    assert row["c"] == "USER-ALICE" and row["d"] != "MIV-99999"
    ghost = save(client, "MiVal", [{"Req": "x", "CreatedById": "USER-DOES-NOT-EXIST"}])[0]                     # a made-up user: refused
    assert not ghost["success"]


# ------------------------------------------------------------------------- deletes and their dependents
@pytest.fixture()
def project_model(client):
    drop_group(client, "MiPar", "MiKid")
    make_object(client, "MiPar", [{"field_name": "Name", "data_type": "STRING"}, {"field_name": "Rate", "data_type": "NUMBER"},
                                  {"field_name": "Qty", "data_type": "NUMBER"},
                                  {"field_name": "Calc", "data_type": "FORMULA", "expression": "Rate * Qty"}])
    make_object(client, "MiKid", [{"field_name": "PId", "data_type": "REFERENCE", "target_object": "MiPar",
                                   "relationship_type": "MASTER_DETAIL", "deletion_behavior": "CASCADE"},
                                  {"field_name": "Hours", "data_type": "NUMBER"}, {"field_name": "Hour", "data_type": "NUMBER"},
                                  {"field_name": "Note", "data_type": "STRING"},
                                  {"field_name": "Billed", "data_type": "FORMULA", "expression": "Hours * P.Rate"}])
    assert add_field(client, "MiPar", field_name="Total", data_type="ROLLUP_SUMMARY", child_object="MiKid",
                     relationship_field="PId", operation="SUM", target_field="Hours").status_code == 200
    assert _post(client, "/api/metadata/schema/MiKid/validation-rule",
                 {"rule_id": "R_H", "error_condition_expr": "Hours > 100", "error_message": "too many"}).status_code == 200
    assert _post(client, "/api/metadata/flows", flow_body("FLOW_K", "MiKid", [assign("Record.Note", "auto")])).status_code == 200
    yield
    drop_group(client, "MiPar", "MiKid")


@pytest.mark.parametrize("obj,field,needle", [
    ("MiPar", "Rate", "formula"),            # same-object formula AND cross-object formula (P.Rate)
    ("MiPar", "Qty", "formula MiPar.Calc"),
    ("MiKid", "Hours", "rollup MiPar.Total"),
    ("MiKid", "PId", "rollup MiPar.Total"),
    ("MiKid", "Note", "flow MiKid.FLOW_K"),
])
def test_field_with_dependents_cannot_be_deleted(client, project_model, obj, field, needle):
    r = client.delete(f"/api/metadata/schema/{obj}/field/{field}", headers=ADMIN)
    assert r.status_code == 400 and needle in r.text, r.text
    names = [f["field_name"] for f in client.get(f"/api/metadata/schema/{obj}", headers=ADMIN).json()["fields"]]
    assert field in names


def test_rule_dependency_is_resolved_not_substring_matched(client, project_model):
    # 'Hour' is a substring of 'Hours' (used by rule R_H) but is a different field.
    assert client.delete("/api/metadata/schema/MiKid/field/Hour", headers=ADMIN).status_code == 200
    # ...and a cross-object reference inside a rule is found.
    assert add_field(client, "MiPar", field_name="Limit", data_type="NUMBER").status_code == 200
    assert _post(client, "/api/metadata/schema/MiKid/validation-rule",
                 {"rule_id": "R_LIM", "error_condition_expr": "Hours > P.Limit", "error_message": "over"}).status_code == 200
    r = client.delete("/api/metadata/schema/MiPar/field/Limit", headers=ADMIN)
    assert r.status_code == 400 and "validation rule MiKid.R_LIM" in r.text


def test_object_with_dependents_cannot_be_deleted_until_they_are_removed(client, project_model):
    assert client.delete("/api/metadata/schema/MiPar", headers=ADMIN).status_code == 400        # child points at it
    assert client.delete("/api/metadata/schema/MiKid", headers=ADMIN).status_code == 400        # rollup sums it
    assert client.delete("/api/metadata/schema/MiPar/field/Total", headers=ADMIN).status_code == 200
    assert client.delete("/api/metadata/schema/MiKid", headers=ADMIN).status_code == 200
    assert client.delete("/api/metadata/schema/MiPar", headers=ADMIN).status_code == 200


def test_flow_target_blocks_object_deletion(client):
    make_object(client, "MiFlT", [{"field_name": "Req", "data_type": "STRING"}])
    make_object(client, "MiFlS", [{"field_name": "Name", "data_type": "STRING"}])
    step = {"step_id": "c", "function_name": "CREATE_RECORD", "config": {"target_object": "MiFlT", "field_mappings": [{"field": "Req", "value": "x"}]}}
    assert _post(client, "/api/metadata/flows", flow_body("F_MK", "MiFlS", [step], execution_phase="AFTER_SAVE")).status_code == 200
    r = client.delete("/api/metadata/schema/MiFlT", headers=ADMIN)
    assert r.status_code == 400 and "flow MiFlS.F_MK" in r.text


def test_object_delete_leaves_no_residue_and_recreation_inherits_nothing(client, sql):
    make_object(client, "MiRes", [{"field_name": "Name", "data_type": "STRING"}])
    grant(client, "MiRes", profile="PROF-STANDARD", allow_view_all=False, allow_modify_all=False)
    old = save(client, "MiRes", [{"Name": "alice's"}])[0]["record_id"]
    assert client.post("/api/security/share", headers=ALICE,
                       json={"object_name": "MiRes", "record_id": old, "target_user_id": "USER-BOB", "access_level": "READ"}).status_code == 200
    assert sql("select 1 from record_shares where record_id=$1", old)
    assert drop_object(client, "MiRes").status_code == 200
    assert not sql("select 1 from record_shares where record_id=$1", old)
    assert not sql("select 1 from erp_profiles where payload::text like '%MiRes%'")
    make_object(client, "MiRes", [{"field_name": "Name", "data_type": "STRING"}])
    new = save(client, "MiRes", [{"Name": "brand new"}])[0]["record_id"]
    assert new == old                                       # ids restart ...
    seen = client.post("/api/query", json={"object_name": "MiRes", "fields": ["Name"], "filters": []}, headers=BOB)
    assert seen.status_code >= 400 or seen.json()["data"] == []     # ... but nothing is inherited by Bob


def test_deleted_field_leaves_no_values_or_grants(client, sql):
    make_object(client, "MiPurge", [{"field_name": "Keep", "data_type": "STRING"}, {"field_name": "Gone", "data_type": "STRING"}])
    save(client, "MiPurge", [{"Keep": "k", "Gone": "secret"}])
    _post(client, "/api/security/permissions/field", {"profile_id": "PROF-STANDARD", "object_name": "MiPurge", "field_name": "Gone",
                                                      "allow_read": True, "allow_update": True})
    assert client.delete("/api/metadata/schema/MiPurge/field/Gone", headers=ADMIN).status_code == 200
    assert not sql("select 1 from erp_records where object_name='MiPurge' and payload ? 'Gone'")
    assert not sql("select 1 from erp_profiles where payload::text like '%MiPurge.Gone%'")
    assert add_field(client, "MiPurge", field_name="Gone", data_type="NUMBER").status_code == 200
    assert all(r.get("Gone") is None for r in rows(client, "MiPurge", ["Gone"]))


# ----------------------------------------------------------------------------------------------- rollups
@pytest.fixture()
def rollup_model(client):
    drop_group(client, "MiRP", "MiRK")
    make_object(client, "MiRP", [{"field_name": "Name", "data_type": "STRING"}])
    make_object(client, "MiRK", [{"field_name": "PId", "data_type": "REFERENCE", "target_object": "MiRP"},
                                 {"field_name": "Hours", "data_type": "NUMBER"}, {"field_name": "Billable", "data_type": "BOOLEAN"},
                                 {"field_name": "Label", "data_type": "STRING"}, {"field_name": "When", "data_type": "DATE"}])
    for name, op, target, extra in [("Sum", "SUM", "Hours", {}), ("Cnt", "COUNT", None, {}),
                                    ("BillSum", "SUM", "Hours", {"filter_expression": "Billable == True"})]:
        body = dict(field_name=name, data_type="ROLLUP_SUMMARY", child_object="MiRK", relationship_field="PId", operation=op, **extra)
        if target:
            body["target_field"] = target
        assert add_field(client, "MiRP", **body).status_code == 200, name
    yield
    drop_group(client, "MiRP", "MiRK")


def parent(client, name="p"):
    return save(client, "MiRP", [{"Name": name}])[0]["record_id"]


def test_rollup_recomputes_old_parent_when_a_child_moves_and_after_delete(client, rollup_model):
    p1, p2 = parent(client, "p1"), parent(client, "p2")
    moved = save(client, "MiRK", [{"PId": p1, "Hours": 10}])[0]["record_id"]
    save(client, "MiRK", [{"PId": p1, "Hours": 5}])
    assert one(client, "MiRP", p1, ["Sum", "Cnt"]) == {"Id": p1, "Sum": 15.0, "Cnt": 2.0}
    assert save(client, "MiRK", [{"Id": moved, "PId": p2}])[0]["success"]
    assert one(client, "MiRP", p1, ["Sum", "Cnt"]) == {"Id": p1, "Sum": 5.0, "Cnt": 1.0}      # old parent follows
    assert one(client, "MiRP", p2, ["Sum", "Cnt"]) == {"Id": p2, "Sum": 10.0, "Cnt": 1.0}
    assert client.request("DELETE", "/api/action/MiRK", json=[moved], headers=ALICE).json()["results"][0]["success"]
    assert one(client, "MiRP", p2, ["Sum", "Cnt"]) == {"Id": p2, "Sum": 0.0, "Cnt": 0.0}      # delete recomputes


def test_rollup_filter_expression_is_applied(client, rollup_model):
    p = parent(client)
    a = save(client, "MiRK", [{"PId": p, "Hours": 5, "Billable": True}, {"PId": p, "Hours": 3, "Billable": False}])
    assert one(client, "MiRP", p, ["Sum", "BillSum"]) == {"Id": p, "Sum": 8.0, "BillSum": 5.0}
    save(client, "MiRK", [{"Id": a[1]["record_id"], "Billable": True}])
    assert one(client, "MiRP", p, ["BillSum"])["BillSum"] == 8.0


@pytest.mark.parametrize("op,target", [("SUM", "Label"), ("MAX", "When"), ("MIN", "Label")])
def test_rollup_over_non_numeric_field_is_refused_at_definition(client, rollup_model, op, target):
    r = add_field(client, "MiRP", field_name="Bad", data_type="ROLLUP_SUMMARY", child_object="MiRK",
                  relationship_field="PId", operation=op, target_field=target)
    assert r.status_code == 400 and "numeric" in r.text


def test_blank_child_value_does_not_break_the_parent(client, rollup_model):
    p = parent(client)
    assert save(client, "MiRK", [{"PId": p, "Hours": 1}, {"PId": p, "Hours": ""}])[1]["success"]
    assert one(client, "MiRP", p, ["Sum", "Cnt"]) == {"Id": p, "Sum": 1.0, "Cnt": 2.0}


def test_concurrent_child_inserts_do_not_lose_rollup_updates(client, rollup_model):
    p = parent(client)

    def add(_):
        return save(client, "MiRK", [{"PId": p, "Hours": 10}])[0]["success"]

    with ThreadPoolExecutor(max_workers=6) as ex:           # <= pool size: this test is about the rollup, not the pool
        for _ in range(4):
            assert all(ex.map(add, range(6)))
    assert one(client, "MiRP", p, ["Sum", "Cnt"]) == {"Id": p, "Sum": 240.0, "Cnt": 24.0}


# ------------------------------------------------------------------------- atomicity & partial success
def test_record_reported_failed_leaves_no_trace(client, sql):
    make_object(client, "MiAt", [{"field_name": "Name", "data_type": "STRING"}])
    make_object(client, "MiAtC", [{"field_name": "Kind", "data_type": "PICKLIST", "allowed_values": ["X", "Y"], "required": True}])
    step = {"step_id": "mk", "function_name": "CREATE_RECORD", "config": {"target_object": "MiAtC", "field_mappings": [{"field": "Kind", "value": "INVALID"}]}}
    assert _post(client, "/api/metadata/flows", flow_body("F_AT", "MiAt", [step], execution_phase="AFTER_SAVE")).status_code == 200
    assert not save(client, "MiAt", [{"Name": "parent"}])[0]["success"]
    assert not sql("select 1 from erp_records where object_name='MiAt'")
    assert not sql("select 1 from erp_audit_ledger where object_name='MiAt'")


def test_partial_success_keeps_the_good_records(client, sql):
    make_object(client, "MiPs", [{"field_name": "N", "data_type": "NUMBER"}])
    res = save(client, "MiPs", [{"N": 1}, {"N": "bad"}, {"N": 3}])
    assert [r["success"] for r in res] == [True, False, True]
    assert len(sql("select 1 from erp_records where object_name='MiPs'")) == 2


def _wait_job(client, job_id, timeout=20):
    end = time.time() + timeout
    while time.time() < end:
        job = client.get(f"/api/v1/migration/jobs/{job_id}", headers=ALICE).json()
        if job.get("Status") in ("COMPLETED", "FAILED", "COMPLETED_WITH_ERRORS"):
            return job
        time.sleep(0.3)
    raise AssertionError("import job did not finish")


def test_csv_import_saves_good_rows_and_reports_bad_ones(client, sql):
    make_object(client, "MiCsv", [{"field_name": "Name", "data_type": "STRING"}, {"field_name": "Mail", "data_type": "EMAIL"}])
    csv = "Name,Mail\nGood1,a@example.com\nBad,not-an-email\nGood2,b@example.com\n"
    r = client.post("/api/v1/migration/MiCsv/import", headers=ALICE, files={"file": ("x.csv", csv, "text/csv")})
    job = _wait_job(client, r.json()["data"]["job_id"])
    assert job["Status"] == "COMPLETED_WITH_ERRORS"
    assert job["metrics"]["processed_rows"] == 2 and job["metrics"]["errors"][0]["row"] == 3
    assert len(sql("select 1 from erp_records where object_name='MiCsv'")) == 2


# ------------------------------------------------------------------------------------------------- flows
BAD_FLOWS = {
    "unknown trigger": dict(trigger_event="ON_FULL_MOON"),
    "unsupported ON_DELETE": dict(trigger_event="ON_DELETE"),
    "unknown phase": dict(execution_phase="DURING_SAVE"),
    "bad flow id": dict(flow_id="a b;c"),
    "no steps": dict(steps=[]),
    "unknown function": dict(steps=[{"step_id": "s", "function_name": "FORMAT_DISK", "config": {}}]),
    "duplicate step ids": dict(steps=[assign("Record.Note", "a", "s"), assign("Record.Note", "b", "s")]),
    "assign unknown field": dict(steps=[assign("Record.Nope", "a")]),
    "assign system field": dict(steps=[assign("Record.Id", "x")]),
    "assign owner": dict(steps=[assign("Record.OwnerId", "USER-BOB")]),
    "assign computed field": dict(steps=[assign("Record.Calc", 1)]),
    "undeclared variable": dict(steps=[assign("SomeVar", 1)]),
    "create in unknown object": dict(steps=[{"step_id": "c", "function_name": "CREATE_RECORD",
                                             "config": {"target_object": "NoObj", "field_mappings": [{"field": "X", "value": 1}]}}]),
    "modify without record id": dict(steps=[{"step_id": "m", "function_name": "MODIFY_RECORD",
                                             "config": {"target_object": "MiFl", "updates": [{"field": "Note", "value": "x"}]}}]),
    "fetch unknown object": dict(steps=[{"step_id": "f", "function_name": "FETCH_RECORDS",
                                         "config": {"target_object": "NoObj", "output_variable": "L", "filters": []}}]),
    "bad branch operator": dict(steps=[{"step_id": "b", "function_name": "LOGICAL_BRANCH", "true_steps": [],
                                        "config": {"condition": {"condition_logic": "AND", "conditions": [
                                            {"field": "Record.A", "operator": "~~", "value": 1}]}}}]),
    "branch unknown field": dict(steps=[{"step_id": "b", "function_name": "LOGICAL_BRANCH", "true_steps": [],
                                         "config": {"condition": {"condition_logic": "AND", "conditions": [
                                             {"field": "Record.Nope", "operator": "==", "value": 1}]}}}]),
    "branch bare field name": dict(steps=[{"step_id": "b", "function_name": "LOGICAL_BRANCH", "true_steps": [],
                                           "config": {"condition": "A > 5"}}]),
    "branch without condition": dict(steps=[{"step_id": "b", "function_name": "LOGICAL_BRANCH", "config": {}, "true_steps": []}]),
    "duplicate variables": dict(variables=[{"name": "v", "data_type": "STRING"}, {"name": "v", "data_type": "STRING"}]),
    "bad variable type": dict(variables=[{"name": "v", "data_type": "BANANA"}]),
    "attack in variable": dict(variables=[{"name": "v", "data_type": "STRING", "expression": "__import__('os').system('id')"}]),
}


@pytest.fixture(scope="module")
def flow_obj(client):
    make_object(client, "MiFl", [{"field_name": "A", "data_type": "NUMBER"}, {"field_name": "Note", "data_type": "STRING"},
                                 {"field_name": "Calc", "data_type": "FORMULA", "expression": "A * 2"}])
    make_object(client, "MiFlReq", [{"field_name": "Title", "data_type": "STRING", "required": True}])


@pytest.mark.parametrize("name", sorted(BAD_FLOWS))
def test_malformed_flows_are_rejected_at_definition(client, flow_obj, name):
    body = flow_body("F_BAD", "MiFl", [assign("Record.Note", "x")])
    body.update(BAD_FLOWS[name])
    assert _post(client, "/api/metadata/flows", body).status_code == 400, name


def test_create_record_step_must_set_required_fields(client, flow_obj):
    step = {"step_id": "c", "function_name": "CREATE_RECORD", "config": {"target_object": "MiFlReq", "field_mappings": [{"field": "Nope", "value": 1}]}}
    r = _post(client, "/api/metadata/flows", flow_body("F_REQ", "MiFl", [step], execution_phase="AFTER_SAVE"))
    assert r.status_code == 400


def test_valid_flows_are_still_accepted(client, flow_obj):
    cond = {"condition_logic": "OR", "conditions": [{"field": "Record.A", "operator": "CONTAINS", "value": "1"},
                                                    {"field": "Record.A", "operator": "IN", "value": [1, 2]}]}
    ok = [flow_body("F_OK1", "MiFl", [{"step_id": "b", "function_name": "LOGICAL_BRANCH", "config": {"condition": "Record.A > 5"},
                                        "true_steps": [assign("Record.Note", "big", "t")]}]),
          flow_body("F_OK2", "MiFl", [{"step_id": "b", "function_name": "LOGICAL_BRANCH", "config": {"condition": cond},
                                        "true_steps": [assign("Record.Note", "hit", "t")]}]),
          flow_body("F_OK3", "MiFl", [assign("Record.Note", "Tag", "a")], variables=[{"name": "Tag", "data_type": "STRING", "expression": "UPPER(Record.Note)"}])]
    ok[2]["steps"][0]["config"]["assignments"][0]["rightOperandType"] = "REFERENCE"
    for b in ok:
        r = _post(client, "/api/metadata/flows", b)
        assert r.status_code == 200, (b["flow_id"], r.text)


def test_inactive_flows_do_not_run_and_flows_and_rules_can_be_deleted(client):
    make_object(client, "MiAct", [{"field_name": "A", "data_type": "NUMBER"}, {"field_name": "Note", "data_type": "STRING"}])
    _post(client, "/api/metadata/flows", flow_body("F_ON", "MiAct", [assign("Record.Note", "on")]))
    _post(client, "/api/metadata/flows", flow_body("F_OFF", "MiAct", [assign("Record.Note", "off", "b1")], active=False))
    rid = save(client, "MiAct", [{"A": 1}])[0]["record_id"]
    assert one(client, "MiAct", rid, ["Note"])["Note"] == "on"
    assert client.delete("/api/metadata/flows/MiAct/F_ON", headers=ADMIN).status_code == 200
    assert client.delete("/api/metadata/flows/MiAct/F_ON", headers=ADMIN).status_code == 404
    rid = save(client, "MiAct", [{"A": 2}])[0]["record_id"]
    assert one(client, "MiAct", rid, ["Note"])["Note"] is None
    _post(client, "/api/metadata/schema/MiAct/validation-rule", {"rule_id": "R1", "error_condition_expr": "A > 5", "error_message": "big"})
    assert not save(client, "MiAct", [{"A": 9}])[0]["success"]
    assert client.delete("/api/metadata/schema/MiAct/validation-rule/R1", headers=ADMIN).status_code == 200
    assert save(client, "MiAct", [{"A": 9}])[0]["success"]
    assert client.delete("/api/metadata/schema/MiAct/validation-rule/R1", headers=ADMIN).status_code == 404


@pytest.mark.parametrize("op,left,right,expected", [("CONTAINS", "abcd", "bc", "hit"), ("BEGINS_WITH", "abcd", "ab", "hit"),
                                                    ("CONTAINS", "abcd", "zz", "miss"), ("IN", "a", ["a", "b"], "hit"), (">", "abc", 5, "miss")])
def test_flow_condition_operators(client, op, left, right, expected):
    drop_object(client, "MiOp")
    make_object(client, "MiOp", [{"field_name": "S", "data_type": "STRING"}, {"field_name": "Note", "data_type": "STRING"}])
    step = {"step_id": "b", "function_name": "LOGICAL_BRANCH",
            "config": {"condition": {"condition_logic": "AND", "conditions": [{"field": "Record.S", "operator": op, "value": right}]}},
            "true_steps": [assign("Record.Note", "hit", "t")], "false_steps": [assign("Record.Note", "miss", "f")]}
    assert _post(client, "/api/metadata/flows", flow_body("F_OP", "MiOp", [step])).status_code == 200
    rid = save(client, "MiOp", [{"S": left}])[0]["record_id"]
    assert one(client, "MiOp", rid, ["Note"])["Note"] == expected


def test_unsupported_operator_in_a_stored_flow_fails_loudly(client, sql):
    drop_object(client, "MiLeg")
    make_object(client, "MiLeg", [{"field_name": "S", "data_type": "STRING"}, {"field_name": "Note", "data_type": "STRING"}])
    step = {"step_id": "b", "function_name": "LOGICAL_BRANCH",
            "config": {"condition": {"condition_logic": "AND", "conditions": [{"field": "Record.S", "operator": "==", "value": "x"}]}},
            "true_steps": [assign("Record.Note", "hit", "t")]}
    assert _post(client, "/api/metadata/flows", flow_body("F_LEG", "MiLeg", [step])).status_code == 200
    sql("update erp_schemas set schema_json = replace(schema_json::text, '\"operator\": \"==\"', '\"operator\": \"~~\"')::jsonb "
        "where object_name='MiLeg'")
    res = save(client, "MiLeg", [{"S": "x"}])[0]
    assert not res["success"] and "operator" in res["errors"][0]


def test_self_triggering_flow_is_bounded(client, sql):
    make_object(client, "MiLoop", [{"field_name": "Amt", "data_type": "NUMBER"}, {"field_name": "Note", "data_type": "STRING"}])
    step = {"step_id": "m", "function_name": "MODIFY_RECORD",
            "config": {"target_object": "MiLoop", "record_id_expr": "Record.Id", "updates": [{"field": "Note", "value": "touched"}]}}
    assert _post(client, "/api/metadata/flows", flow_body("F_LOOP", "MiLoop", [step], trigger_event="ON_UPDATE", execution_phase="AFTER_SAVE")).status_code == 200
    rid = save(client, "MiLoop", [{"Amt": 1}])[0]["record_id"]
    t0 = time.time()
    res = save(client, "MiLoop", [{"Id": rid, "Amt": 2}])[0]
    assert time.time() - t0 < 5 and not res["success"]
    assert "loop" in res["errors"][0].lower() and len(res["errors"][0]) < 400
    assert one(client, "MiLoop", rid, ["Amt"])["Amt"] == 1                  # rolled back


def test_create_ping_pong_between_two_objects_is_bounded(client, sql):
    make_object(client, "MiPa", [{"field_name": "Tag", "data_type": "STRING"}])
    make_object(client, "MiPb", [{"field_name": "Tag", "data_type": "STRING"}])
    for src, dst in (("MiPa", "MiPb"), ("MiPb", "MiPa")):
        step = {"step_id": "c", "function_name": "CREATE_RECORD", "config": {"target_object": dst, "field_mappings": [{"field": "Tag", "value": "x"}]}}
        assert _post(client, "/api/metadata/flows", flow_body(f"F_{src}", src, [step], execution_phase="AFTER_SAVE")).status_code == 200
    t0 = time.time()
    res = save(client, "MiPa", [{"Tag": "seed"}])[0]
    assert time.time() - t0 < 5 and not res["success"] and "loop" in res["errors"][0].lower()
    assert not sql("select 1 from erp_records where object_name in ('MiPa','MiPb')")


# ----------------------------------------------------------------------- manifest & concurrent metadata
def test_malformed_manifest_deploys_nothing(client):
    manifest = {"objects": [{"object_name": "MiGood1", "label": "g", "fields": [{"field_name": "A", "data_type": "STRING"}]},
                            {"object_name": "MiBad", "label": "b", "fields": [{"field_name": "X", "data_type": "NOTATYPE"}]},
                            {"object_name": "MiGood3", "label": "g", "fields": [{"field_name": "A", "data_type": "STRING"}]}]}
    r = _post(client, "/api/metadata/orchestrate/import", manifest)
    assert r.status_code == 400 and "nothing was deployed" in r.text
    for name in ("MiGood1", "MiBad", "MiGood3"):
        assert client.get(f"/api/metadata/schema/{name}", headers=ADMIN).status_code == 404


def test_failed_deployment_restores_everything_it_touched(client):
    make_object(client, "MiKeep", [{"field_name": "A", "data_type": "STRING"}])
    manifest = {"objects": [
        {"object_name": "MiKeep", "label": "k", "fields": [{"field_name": "B", "data_type": "STRING"}]},        # would be added
        {"object_name": "MiNew", "label": "n", "fields": [{"field_name": "F", "data_type": "FORMULA", "expression": "Nope + 1"}]}]}
    # passes structural validation, fails when the formula's references are resolved -> must roll back MiKeep.B and MiNew
    r = _post(client, "/api/metadata/orchestrate/import", manifest)
    assert r.status_code == 400
    assert client.get("/api/metadata/schema/MiNew", headers=ADMIN).status_code == 404
    fields = [f["field_name"] for f in client.get("/api/metadata/schema/MiKeep", headers=ADMIN).json()["fields"]]
    assert "B" not in fields and "A" in fields


@pytest.mark.parametrize("name", ["ProjectCosting", "QuotesJobsInvoices", "LoanOrigination"])
def test_shipped_sample_manifests_still_deploy(client, name):
    with open(os.path.join(SCRIPTS, f"{name}.json")) as fh:
        r = _post(client, "/api/metadata/orchestrate/import", json.load(fh))
    assert r.status_code == 200, r.text


def test_concurrent_creates_of_one_object_have_a_single_winner(client):
    drop_object(client, "MiDup")
    with ThreadPoolExecutor(max_workers=6) as ex:
        codes = list(ex.map(lambda _: _post(client, "/api/metadata/objects", {"object_name": "MiDup", "label": "x"}).status_code, range(6)))
    assert codes.count(200) == 1


def test_concurrent_metadata_edits_lose_nothing(client):
    make_object(client, "MiCc", [{"field_name": "Seed", "data_type": "NUMBER"}])
    with ThreadPoolExecutor(max_workers=6) as ex:
        codes = list(ex.map(lambda i: add_field(client, "MiCc", field_name=f"F{i}", data_type="NUMBER").status_code, range(6)))
        assert codes == [200] * 6
        rules = list(ex.map(lambda i: _post(client, "/api/metadata/schema/MiCc/validation-rule",
                                            {"rule_id": f"R{i}", "error_condition_expr": "Seed > 999999", "error_message": "m"}).status_code, range(6)))
        assert rules == [200] * 6
    schema = client.get("/api/metadata/schema/MiCc", headers=ADMIN).json()
    names = {f["field_name"] for f in schema["fields"]}
    assert {f"F{i}" for i in range(6)} <= names
    assert {r["rule_id"] for r in schema["validation_rules"]} == {f"R{i}" for i in range(6)}


# --------------------------------------------------------------------- layering: injected flow function names
def test_flow_function_names_are_injected_not_imported():
    """foundation.metadata must not depend on foundation.flow: the composition root supplies the step names."""
    import ast
    import pathlib
    root = pathlib.Path(__file__).resolve().parent.parent / "foundation" / "metadata"
    for path in root.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else \
                    [node.module] if isinstance(node, ast.ImportFrom) and node.module else []
            assert not any(n == "foundation.flow" or n.startswith("foundation.flow.") for n in names), (path.name, names)

    from types import SimpleNamespace
    from foundation.expressions.expression_sanitizer import ExpressionError
    from foundation.metadata.flow_validator import validate_flow_definition
    owner = SimpleNamespace(fields={}, object_name="X")
    flow = {"flow_id": "F", "target_object": "X", "trigger_event": "ON_CREATE", "execution_phase": "BEFORE_SAVE",
            "variables": [], "steps": [{"step_id": "s", "function_name": "SOMETHING_NEW", "config": {}}]}
    validate_flow_definition(flow, {"X": owner}, None)                       # no provider: names are not judged
    with pytest.raises(ExpressionError, match="unknown function"):
        validate_flow_definition(flow, {"X": owner}, {"ASSIGN_VARIABLES"})   # provider says this one does not exist


def test_plugin_registered_flow_steps_are_known_to_the_engine(client):
    """SEND_EMAIL / GENERATE_PDF are registered by capability plugins after start-up; the injected lookup must see them."""
    make_object(client, "MiPlug", [{"field_name": "Email", "data_type": "EMAIL"}])
    step = {"step_id": "e", "function_name": "SEND_EMAIL", "config": {"template_code": "T1", "to_email": "Record.Email"}}
    r = _post(client, "/api/metadata/flows", flow_body("F_MAIL", "MiPlug", [step], execution_phase="AFTER_SAVE"))
    assert r.status_code == 200, r.text
