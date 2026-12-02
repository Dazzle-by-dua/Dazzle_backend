import time
import logging
import datetime
from typing import Dict, Any, Optional
from fastapi import APIRouter, HTTPException, Depends, status, Header, Request
from app.config import IS_PRODUCTION
from app.database import export_all_data, import_all_data, reset_all_data, get_database
from app.rate_limiter import _get_client_ip
from app.security import get_current_admin, verify_password, ADMIN_ALLOWED_ROLES

router = APIRouter(prefix="/api/backup", tags=["Database Backup & Restore"])
security_logger = logging.getLogger("dazzle.security")

RECENT_AUTH_WINDOW_SECONDS = 300  # 5 minutes


async def _verify_destructive_authorization(
    admin: dict,
    request: Request,
    admin_password: Optional[str],
    require_confirm_header: bool = False,
    confirm_header: Optional[str] = None,
):
    """
    Enforce role-based authorization AND either recent authentication (<5m) or explicit password verification
    before executing destructive backup/restore/reset operations.
    """
    role = str(admin.get("role") or "").strip().lower()
    if role not in ADMIN_ALLOWED_ROLES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Insufficient privileges for destructive database operations."
        )

    if require_confirm_header and confirm_header is not None and confirm_header.strip().lower() not in ("true", "1", "yes", "confirm"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Explicit confirmation is required for this destructive operation."
        )

    if admin_password is not None:
        db = get_database()
        admin_doc = await db.admins.find_one({"username": admin["username"]})
        if not admin_doc or not verify_password(admin_password, admin_doc.get("password_hash", "")):
            security_logger.warning(
                f"Failed password confirmation on destructive backup op by '{admin['username']}' from IP {_get_client_ip(request)}."
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Admin password confirmation failed."
            )
        return

    token_iat = admin.get("token_iat")
    if token_iat is None or (time.time() - float(token_iat)) > RECENT_AUTH_WINDOW_SECONDS:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Recent authentication (within 5 minutes) or X-Admin-Password confirmation is required for this operation."
        )


@router.get("/export")
async def export_store_backup(request: Request, admin: dict = Depends(get_current_admin)) -> Dict[str, Any]:
    """Exports complete store data (admin-only, audited)."""
    security_logger.info(f"Admin '{admin['username']}' exported full store backup from IP {_get_client_ip(request)}.")
    return await export_all_data()


@router.post("/import")
async def import_store_backup(
    payload: Dict[str, Any],
    request: Request,
    x_admin_password: Optional[str] = Header(None, alias="X-Admin-Password"),
    x_admin_confirm: Optional[str] = Header(None, alias="X-Admin-Confirm"),
    admin: dict = Depends(get_current_admin),
):
    """Imports complete store data after validation, recent-auth/password verification, and audit logging."""
    pw = x_admin_password or (payload.get("_confirm_password") if isinstance(payload, dict) else None)
    await _verify_destructive_authorization(
        admin=admin,
        request=request,
        admin_password=pw,
        require_confirm_header=True,
        confirm_header=x_admin_confirm,
    )

    clean_payload = {k: v for k, v in payload.items() if not str(k).startswith("_")}
    success = await import_all_data(clean_payload)
    if not success:
        raise HTTPException(status_code=400, detail="Failed to import store data. Backup structure validation failed.")

    db = get_database()
    await db.security_audit_logs.insert_one({
        "action": "backup_import",
        "admin_username": admin["username"],
        "ip": _get_client_ip(request),
        "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat()
    })
    security_logger.info(f"Admin '{admin['username']}' restored store data from backup (IP {_get_client_ip(request)}).")
    return {"success": True, "message": "Store data successfully restored from backup!"}


@router.post("/reset")
async def reset_store_to_defaults(
    request: Request,
    x_admin_password: Optional[str] = Header(None, alias="X-Admin-Password"),
    x_admin_confirm: Optional[str] = Header(None, alias="X-Admin-Confirm"),
    admin: dict = Depends(get_current_admin),
):
    """Resets store data to default demo state (disabled in production, requires recent-auth/password)."""
    if IS_PRODUCTION:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Database reset to factory demo state is strictly disabled in production environments."
        )

    await _verify_destructive_authorization(
        admin=admin,
        request=request,
        admin_password=x_admin_password,
        require_confirm_header=True,
        confirm_header=x_admin_confirm,
    )

    await reset_all_data()
    security_logger.info(f"Admin '{admin['username']}' reset database to demo defaults (IP {_get_client_ip(request)}).")
    return {"success": True, "message": "Store successfully reset to initial factory demo state."}
