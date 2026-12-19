"""
Schemas of the tools that close the gap between what the platform can do and what the assistant could reach:
sharing, record history, record conversations, data jobs, field changes, flow/rule management and identity
administration. Handlers live in api/ai/handlers.py; the registry in api/ai/registry.py binds the two.
"""


def _tool(name: str, description: str, properties: dict, required: list) -> dict:
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": properties, "required": required}}}


_S = {"type": "string"}

# ------------------------------------------------------------------------------------- any user
SHARE_RECORD_TOOL = _tool(
    "share_record",
    "Gives another user of the same company access to one record. Only someone who can edit the record can share it.",
    {"object_name": _S, "record_id": _S, "target_user_id": _S,
     "access_level": {"type": "string", "enum": ["READ", "EDIT"], "description": "READ lets them view it, EDIT lets them change it. Default READ."}},
    ["object_name", "record_id", "target_user_id"])

GET_RECORD_HISTORY_TOOL = _tool(
    "get_record_history",
    "Shows who changed a record and when: every create, update and delete with the old and new value of each changed field (newest 50 entries).",
    {"object_name": _S, "record_id": _S}, ["object_name", "record_id"])

LIST_RECORD_MESSAGES_TOOL = _tool(
    "list_record_messages",
    "Reads the conversation (internal notes and messages) attached to a record (newest 50).",
    {"parent_object": _S, "parent_record_id": _S}, ["parent_object", "parent_record_id"])

POST_RECORD_MESSAGE_TOOL = _tool(
    "post_record_message",
    "Adds a note or message to the conversation of a record.",
    {"parent_object": _S, "parent_record_id": _S, "body": {"type": "string", "description": "The message text."}},
    ["parent_object", "parent_record_id", "body"])

LIST_DATA_JOBS_TOOL = _tool(
    "list_data_jobs",
    "Lists the most recent data import / export jobs and their status.", {}, [])

GET_DATA_JOB_TOOL = _tool(
    "get_data_job",
    "Shows the status of one import / export job, including how many rows were saved and the errors for rows that were not (by row number).",
    {"job_id": _S}, ["job_id"])

# ------------------------------------------------------------------------------------ admin only
UPDATE_FIELD_TOOL = _tool(
    "update_field",
    "Changes an existing field without recreating it: make it required or optional, replace a picklist's allowed values, or change a "
    "formula's expression. The data type cannot be changed. Existing records are not rewritten, so making a field required only "
    "affects later saves.",
    {"object_name": _S, "field_name": _S,
     "required": {"type": "boolean"},
     "allowed_values": {"type": "array", "items": _S, "description": "PICKLIST fields only: the complete new list."},
     "expression": {"type": "string", "description": "FORMULA fields only."},
     "return_type": {"type": "string", "enum": ["STRING", "NUMBER", "CURRENCY", "PERCENT", "DATE", "DATETIME", "BOOLEAN"],
                     "description": "FORMULA fields only; required together with expression."}},
    ["object_name", "field_name"])

DELETE_VALIDATION_RULE_TOOL = _tool(
    "delete_validation_rule", "Removes a validation rule from an object. Ask the user to confirm first.",
    {"object_name": _S, "rule_id": _S}, ["object_name", "rule_id"])

GET_FLOW_TOOL = _tool(
    "get_flow",
    "Returns the complete definition of one flow (trigger, phase, variables and every step). Use it before changing a flow: create_flow "
    "REPLACES a flow with the same flow_id, so you must start from the existing steps.",
    {"object_name": _S, "flow_id": _S}, ["object_name", "flow_id"])

SET_FLOW_ACTIVE_TOOL = _tool(
    "set_flow_active", "Switches an existing flow on or off without changing it.",
    {"object_name": _S, "flow_id": _S, "active": {"type": "boolean"}}, ["object_name", "flow_id", "active"])

DELETE_FLOW_TOOL = _tool(
    "delete_flow", "Permanently removes a flow from an object. To only pause it use set_flow_active. Ask the user to confirm first.",
    {"object_name": _S, "flow_id": _S}, ["object_name", "flow_id"])

LIST_USERS_TOOL = _tool(
    "list_users", "Lists the users of this company with their profile.", {}, [])

CREATE_USER_TOOL = _tool(
    "create_user", "Adds a user and assigns them a profile (the profile must already exist).",
    {"user_id": _S, "profile_id": _S, "name": {"type": "string", "description": "Display name; defaults to the user id."}},
    ["user_id", "profile_id"])

UPDATE_USER_TOOL = _tool(
    "update_user", "Renames a user or moves them to another profile. The last administrator cannot be moved off the admin profile.",
    {"user_id": _S, "name": _S, "profile_id": _S}, ["user_id"])

GET_PROFILE_TOOL = _tool(
    "get_profile", "Shows what a profile may do: its object permissions (including View All / Modify All) and field permissions.",
    {"profile_id": _S}, ["profile_id"])

CREATE_PROFILE_TOOL = _tool(
    "create_profile",
    "Creates an empty profile (no permissions yet). Grant access afterwards with update_object_permissions and update_field_security.",
    {"profile_id": _S, "profile_name": _S}, ["profile_id", "profile_name"])

START_FULL_EXPORT_TOOL = _tool(
    "start_full_export",
    "Starts a background export of every object's data as CSV files in one archive. Returns a job id; follow it with get_data_job.",
    {}, [])
