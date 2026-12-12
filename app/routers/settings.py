import copy
import logging
import re
from fastapi import APIRouter, Depends, Request
from app.config import WHATSAPP_BUSINESS_NUMBER
from app.database import get_database
from app.models.schemas import StoreSettings, MaintenanceStatusOut, MaintenanceModeUpdate
from app.rate_limiter import _get_client_ip
from app.security import get_current_admin
from app.seed_data import DEFAULT_SETTINGS

router = APIRouter(prefix="/api/settings", tags=["Store Settings"])
security_logger = logging.getLogger("dazzle.security")

DEFAULT_BUSINESS_WHATSAPP_NUMBER = "916309139498"
_LEGACY_PLACEHOLDER_NUMBERS = {"919876543210", "9876543210"}


async def is_maintenance_mode_enabled(db=None) -> bool:
    """Return True strictly when persisted store settings explicitly enable maintenanceMode."""
    try:
        database = db if db is not None else get_database()
        row = await database.settings.find_one({"key": "main"})
        if row and isinstance(row.get("data"), dict):
            return bool(row["data"].get("maintenanceMode", False))
    except Exception:
        pass
    return False


def normalize_whatsapp_number(raw: str) -> str:
    """Normalize a phone or wa.me link into international digits (defaults 10-digit Indian numbers to 91)."""
    text = str(raw or "").strip()
    if not text:
        return ""
    text = text.split("?")[0].split("#")[0]
    digits = re.sub(r"[^\d]", "", text)
    if not digits:
        return ""
    if len(digits) == 10:
        return f"91{digits}"
    if len(digits) == 11 and digits.startswith("0"):
        return f"91{digits[1:]}"
    return digits


def _resolve_public_whatsapp_number(settings_data: dict) -> str:
    """Resolve the public business WhatsApp number from env var or store settings."""
    env_num = normalize_whatsapp_number(WHATSAPP_BUSINESS_NUMBER)
    if env_num:
        return env_num

    explicit_num = normalize_whatsapp_number(settings_data.get("whatsappNumber") or "")
    if explicit_num and explicit_num not in _LEGACY_PLACEHOLDER_NUMBERS:
        return explicit_num

    social = settings_data.get("social") if isinstance(settings_data.get("social"), dict) else {}
    social_num = normalize_whatsapp_number(social.get("whatsapp") or "")
    if social_num and social_num not in _LEGACY_PLACEHOLDER_NUMBERS:
        return social_num

    phone_num = normalize_whatsapp_number(settings_data.get("phone") or "")
    if phone_num and phone_num not in _LEGACY_PLACEHOLDER_NUMBERS:
        return phone_num

    return normalize_whatsapp_number(DEFAULT_SETTINGS.get("social", {}).get("whatsapp") or "") or DEFAULT_BUSINESS_WHATSAPP_NUMBER


def _enrich_public_settings(settings_data: dict) -> dict:
    enriched = copy.deepcopy(settings_data)
    social = dict(enriched.get("social") or {})
    wa_num = _resolve_public_whatsapp_number(enriched)
    enriched["whatsappNumber"] = wa_num
    existing_wa_digits = normalize_whatsapp_number(social.get("whatsapp") or "")
    if not existing_wa_digits or existing_wa_digits in _LEGACY_PLACEHOLDER_NUMBERS:
        social["whatsapp"] = f"https://wa.me/{wa_num}"
    enriched["social"] = social
    enriched["maintenanceMode"] = bool(enriched.get("maintenanceMode", False))
    return enriched


@router.get("/maintenance", response_model=MaintenanceStatusOut)
async def get_maintenance_status():
    """Public read-only check returning whether Maintenance Mode is currently enabled."""
    db = get_database()
    enabled = await is_maintenance_mode_enabled(db)
    return {"maintenanceMode": enabled}


@router.patch("/maintenance", response_model=MaintenanceStatusOut)
@router.put("/maintenance", response_model=MaintenanceStatusOut)
async def set_maintenance_status(
    payload: MaintenanceModeUpdate,
    request: Request,
    admin: dict = Depends(get_current_admin),
):
    """Enable or disable Maintenance Mode persistently (authenticated admin only)."""
    db = get_database()
    row = await db.settings.find_one({"key": "main"})
    current_data = (
        copy.deepcopy(row["data"])
        if (row and isinstance(row.get("data"), dict))
        else copy.deepcopy(DEFAULT_SETTINGS)
    )
    next_state = bool(payload.maintenanceMode)
    current_data["maintenanceMode"] = next_state
    await db.settings.update_one(
        {"key": "main"},
        {"$set": {"key": "main", "data": current_data}},
        upsert=True,
    )
    security_logger.info(
        f"Admin '{admin['username']}' set maintenanceMode={'ON' if next_state else 'OFF'} from IP {_get_client_ip(request)}."
    )
    return {"maintenanceMode": next_state}


@router.get("", response_model=StoreSettings)
async def get_store_settings():
    db = get_database()
    row = await db.settings.find_one({"key": "main"})
    raw_data = row["data"] if (row and isinstance(row.get("data"), dict)) else DEFAULT_SETTINGS
    return _enrich_public_settings(raw_data)


@router.put("", response_model=StoreSettings)
async def update_store_settings(payload: StoreSettings, admin: dict = Depends(get_current_admin)):
    db = get_database()
    data_dict = payload.model_dump()
    if "maintenanceMode" not in payload.model_fields_set:
        existing_row = await db.settings.find_one({"key": "main"})
        if existing_row and isinstance(existing_row.get("data"), dict):
            data_dict["maintenanceMode"] = bool(existing_row["data"].get("maintenanceMode", False))
        else:
            data_dict["maintenanceMode"] = False
    else:
        data_dict["maintenanceMode"] = bool(data_dict.get("maintenanceMode", False))

    if not data_dict.get("whatsappNumber"):
        data_dict["whatsappNumber"] = _resolve_public_whatsapp_number(data_dict)
    else:
        data_dict["whatsappNumber"] = normalize_whatsapp_number(data_dict["whatsappNumber"])
    await db.settings.update_one(
        {"key": "main"},
        {"$set": {"key": "main", "data": data_dict}},
        upsert=True
    )
    return _enrich_public_settings(data_dict)
