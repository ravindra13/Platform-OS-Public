"""
Guarded identity administration (users, profiles, sharing), shared by the REST endpoints and the AI tools.

Both front ends used to carry their own copy of these rules and they drifted: the REST delete endpoints checked
that the user existed and was not the caller, the AI tools did neither. One implementation, two thin adapters.

Errors: ``LookupError`` = not found, ``ConflictError`` = already exists, ``ValueError`` = a rule forbids it,
``PermissionError`` = the caller may not do it, ``RuntimeError`` = it only partly happened (the message says what).
"""
import re
from typing import Any, Dict, List, Optional

from foundation.core.security_types import Profile, User

ADMIN_PROFILE_ID = "PROF-ADMIN"
PROTECTED_PROFILES = frozenset({ADMIN_PROFILE_ID})
SHARE_LEVELS = ("READ", "EDIT")
_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:@+\-]{0,127}")


class ConflictError(ValueError):
    """The thing being created already exists."""


def _check_id(value: Any, what: str) -> str:
    if not isinstance(value, str) or not _ID_RE.fullmatch(value):
        raise ValueError(f"Invalid {what} {value!r}: 1-128 characters (letters, digits and . _ : @ + -), starting with a letter or digit.")
    return value


def _delete_problems(results: List[Any]) -> List[str]:
    """Failures of a record delete, ignoring 'does not exist' (the identity layer can hold users with no record)."""
    out: List[str] = []
    for r in results or []:
        if not getattr(r, "success", True):
            text = "; ".join(getattr(r, "errors", []) or ["unknown error"])
            if "does not exist" not in text.lower():
                out.append(text)
    return out


class IdentityAdmin:
    def __init__(self, sec_repo: Any, security_core: Any, action_pipeline: Any):
        self.repo = sec_repo
        self.core = security_core
        self.pipeline = action_pipeline

    # ---- reads ----------------------------------------------------------------------------------
    async def list_users(self, tenant_id: str) -> List[Dict[str, Any]]:
        users = await self.repo.get_all_users()
        return [{"user_id": u.user_id, "name": u.name, "profile_id": u.profile_id}
                for u in users if u.tenant_id == tenant_id]

    async def get_profile(self, profile_id: str) -> Dict[str, Any]:
        profile = await self.repo.get_profile(profile_id)
        if not profile:
            raise LookupError(f"Profile '{profile_id}' not found.")
        return {
            "profile_id": profile.profile_id,
            "profile_name": profile.profile_name,
            "object_permissions": {o: {k: v for k, v in vars(p).items() if k.startswith("allow_")}
                                   for o, p in profile.object_permissions.items()},
            "field_permissions": {k: {a: b for a, b in vars(p).items() if a.startswith("allow_")}
                                  for k, p in profile.field_permissions.items()},
        }

    # ---- create / update --------------------------------------------------------------------------
    async def create_profile(self, profile_id: str, profile_name: str) -> None:
        _check_id(profile_id, "profile id")
        if not isinstance(profile_name, str) or not profile_name.strip() or len(profile_name) > 120:
            raise ValueError("profile_name must be 1-120 characters.")
        if await self.repo.get_profile(profile_id):
            raise ConflictError(f"Profile '{profile_id}' already exists.")
        await self.repo.save_profile(Profile(profile_id=profile_id, profile_name=profile_name.strip()))

    async def create_user(self, user_id: str, profile_id: str, tenant_id: str, name: Optional[str] = None) -> None:
        _check_id(user_id, "user id")
        if not await self.repo.get_profile(profile_id):
            raise LookupError(f"Cannot assign user: Profile '{profile_id}' does not exist.")
        if await self.repo.get_user(user_id, tenant_id):
            raise ConflictError(f"User '{user_id}' already exists.")
        await self.repo.save_user(User(user_id=user_id, name=(name or user_id).strip()[:120], profile_id=profile_id, tenant_id=tenant_id))

    async def update_user(self, user_id: str, tenant_id: str, caller_id: str,
                          name: Optional[str] = None, profile_id: Optional[str] = None) -> None:
        user = await self.repo.get_user(user_id, tenant_id)
        if not user or user.tenant_id != tenant_id:
            raise LookupError("User not found.")
        if name:
            user.name = name.strip()[:120]
        if profile_id and profile_id != user.profile_id:
            if not await self.repo.get_profile(profile_id):
                raise ValueError("Target profile does not exist.")
            if user.profile_id == ADMIN_PROFILE_ID:
                admins = [u for u in await self.repo.get_all_users() if u.profile_id == ADMIN_PROFILE_ID]
                if len(admins) <= 1:
                    raise ValueError("Cannot move the last administrator to another profile.")
            user.profile_id = profile_id
        await self.repo.save_user(user)

    # ---- delete -------------------------------------------------------------------------------------
    async def delete_user(self, user_id: str, caller_id: str, context: Any) -> None:
        tenant_id = context.user.tenant_id
        target = await self.repo.get_user(user_id, tenant_id)
        if not target or target.tenant_id != tenant_id:
            raise LookupError(f"User '{user_id}' not found.")
        if user_id == caller_id:
            raise ValueError("You cannot delete your own account.")
        if target.profile_id == ADMIN_PROFILE_ID:
            admins = [u for u in await self.repo.get_all_users() if u.profile_id == ADMIN_PROFILE_ID]
            if len(admins) <= 1:
                raise ValueError("Cannot delete the last administrator: nobody could manage the system afterwards.")

        await self.repo.delete_user(user_id)                       # login access is revoked first
        problems = _delete_problems(await self.pipeline.execute_delete("User", [user_id], context))
        if problems:
            raise RuntimeError(f"Login access for '{user_id}' was removed, but the User record could not be deleted: {'; '.join(problems)}")

    async def delete_profile(self, profile_id: str, caller_id: str, context: Any) -> None:
        tenant_id = context.user.tenant_id
        if profile_id in PROTECTED_PROFILES:
            raise ValueError(f"Profile '{profile_id}' is protected and cannot be deleted.")
        if not await self.repo.get_profile(profile_id):
            raise LookupError(f"Profile '{profile_id}' not found.")
        users = [u for u in await self.repo.get_all_users() if u.tenant_id == tenant_id and u.profile_id == profile_id]
        if users:
            shown = ", ".join(u.user_id for u in users[:10]) + (f" (+{len(users) - 10} more)" if len(users) > 10 else "")
            raise ValueError(f"Profile '{profile_id}' is still assigned to {len(users)} user(s): {shown}. Move them to another profile first.")

        await self.repo.delete_profile(profile_id)
        problems = _delete_problems(await self.pipeline.execute_delete("Profile", [profile_id], context))
        if problems:
            raise RuntimeError(f"Profile '{profile_id}' was removed from the security layer, but its record could not be deleted: {'; '.join(problems)}")

    # ---- sharing ---------------------------------------------------------------------------------------
    async def share_record(self, object_name: str, record_id: str, target_user_id: str, access_level: str,
                           caller_id: str, tenant_id: str) -> None:
        level = str(access_level or "READ").upper()
        if level not in SHARE_LEVELS:
            raise ValueError(f"access_level must be one of {', '.join(SHARE_LEVELS)}.")
        target = await self.repo.get_user(target_user_id, tenant_id)
        if not target or target.tenant_id != tenant_id:
            raise LookupError("Target user not found in your tenant.")
        await self.core.grant_access(object_name=object_name, record_id=record_id, shared_with_id=target_user_id,
                                     access_level=level, actor_id=caller_id)

    async def revoke_share(self, record_id: str, target_user_id: str, caller_id: str) -> None:
        shares = await self.repo.get_record_shares(record_id)
        if not any(getattr(s, "user_id", None) == target_user_id for s in shares):
            raise LookupError(f"Record '{record_id}' is not shared with '{target_user_id}'.")
        await self.core.revoke_access(record_id=record_id, shared_with_id=target_user_id, actor_id=caller_id)
