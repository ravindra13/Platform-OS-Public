"""
Tool SCHEMAS live in the tools_* modules. Which tools exist, who may run them and what they run is decided in
api/ai/registry.py - the lists below are derived from it so they can never disagree with the dispatcher.

They are resolved lazily (module ``__getattr__``) because the registry itself imports the schema modules of this package.
"""
from .tools_read import LIST_METADATA_OBJECTS_TOOL, GET_OBJECT_SCHEMA_TOOL
from .tools_data import EXECUTE_DATA_QUERY_TOOL, SAVE_DATA_RECORDS_TOOL, DELETE_RECORDS_TOOL, REVOKE_RECORD_SHARE_TOOL
from .tools_admin import (
    UPDATE_VALIDATION_RULE_TOOL, UPDATE_SYSTEM_LAYOUT_TOOL, CREATE_CUSTOM_VIEW_TOOL, get_create_flow_tool,
    CREATE_OBJECT_TOOL, ADD_FIELD_TOOL, ADD_VALIDATION_RULE_TOOL, UPDATE_OBJECT_PERMISSIONS_TOOL,
    UPDATE_OBJECT_CAPABILITIES_TOOL, UPDATE_FIELD_SECURITY_TOOL, DELETE_OBJECT_TOOL, DELETE_FIELD_TOOL,
    DELETE_USER_TOOL, DELETE_PROFILE_TOOL, DEPLOY_MODULE_BLUEPRINT_TOOL,
)
from .tools_builder import MODULE_BUILDER_TOOL


def get_admin_tools():
    """Tools offered to administrators, built at request time so plugin-registered flow steps are included."""
    from api.ai.registry import admin_tools
    return admin_tools()


def __getattr__(name):            # USER_TOOLS / BUILDER_TOOLS keep working for existing imports
    if name == "USER_TOOLS":
        from api.ai.registry import user_tools
        return user_tools()
    if name == "BUILDER_TOOLS":
        from api.ai.registry import builder_tools
        return builder_tools()
    raise AttributeError(name)
