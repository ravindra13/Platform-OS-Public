"""
Tenant-isolated file storage helpers shared by the capability plugins.

Generated artefacts (PDFs, bulk exports) live under ``<root>/<tenant_id>/``. Any
file path that arrives from tenant-controlled data (a flow's ``attachment_path``,
a job record's ``file_path``) must be resolved through ``resolve_within`` before
the server opens it, otherwise one tenant could read another tenant's files, or
arbitrary files on the host.
"""
import os

from foundation.tenancy import validate_tenant_id

PDF_STORAGE_ROOT = os.environ.get("PDF_STORAGE_PATH", "/tmp/flow_engine_storage")
EXPORT_STORAGE_ROOT = os.environ.get("EXPORT_STORAGE_PATH", "./storage/exports")


def tenant_storage_dir(root: str, tenant_id: str, create: bool = True) -> str:
    """``<root>/<tenant_id>`` (tenant ids are validated, so they are safe path segments)."""
    path = os.path.join(root, validate_tenant_id(tenant_id))
    if create:
        os.makedirs(path, exist_ok=True)
    return path


def resolve_within(base_dir: str, candidate: str) -> str:
    """
    Returns the real path of ``candidate`` if it lies inside ``base_dir`` (symlinks and
    ``..`` resolved), otherwise raises PermissionError.
    """
    if not candidate:
        raise PermissionError("No file path supplied.")
    base = os.path.realpath(base_dir)
    real = os.path.realpath(candidate)
    try:
        inside = os.path.commonpath([base, real]) == base
    except ValueError:  # e.g. different drives on Windows
        inside = False
    if not inside:
        raise PermissionError("File is outside this tenant's storage area.")
    return real
