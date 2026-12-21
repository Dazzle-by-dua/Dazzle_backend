import copy
import logging
import re
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from app.config import WHATSAPP_BUSINESS_NUMBER
from app.database import get_database
from app.models.schemas import (
    StoreSettings,
    MaintenanceStatusOut,
    MaintenanceModeUpdate,
    MaintenanceMessageContent,
)
from app.rate_limiter import _get_client_ip
from app.security import get_current_admin
from app.seed_data import DEFAULT_SETTINGS

router = APIRouter(prefix="/api/settings", tags=["Store Settings"])
security_logger = logging.getLogger("dazzle.security")

DEFAULT_BUSINESS_WHATSAPP_NUMBER = "916309139498"
_LEGACY_PLACEHOLDER_NUMBERS = {"919876543210", "9876543210"}

DEFAULT_MAINTENANCE_MESSAGE = {
    "heading": "We\u2019re polishing things up!",
    "description": "We\u2019re currently making a few improvements to bring you a better shopping experience.",
    "additionalMessage": "Our website will be back shortly. Thank you for your patience and understanding.",
    "closingText": "With love, Team Dazzle by Dua.",
}


def _normalize_custom_maintenance_message(raw) -> Optional[dict]:
    if not isinstance(raw, dict):
        return None
    try:
        validated = MaintenanceMessageContent(**raw)
        return validated.model_dump()
    except Exception:
        return None


def _build_maintenance_payload(settings_data: Optional[dict]) -> dict:
    data = settings_data if isinstance(settings_data, dict) else {}
    custom_msg = _normalize_custom_maintenance_message(data.get("maintenanceCustomMessage"))
    raw_tpl = str(data.get("maintenanceTemplate") or "default").strip().lower()
    active_tpl = "custom" if (raw_tpl == "custom" and custom_msg is not None) else "default"
    active_msg = copy.deepcopy(custom_msg) if active_tpl == "custom" else copy.deepcopy(DEFAULT_MAINTENANCE_MESSAGE)
    return {
        "maintenanceMode": bool(data.get("maintenanceMode", False)),
        "maintenanceTemplate": active_tpl,
        "maintenanceMessage": active_msg,
        "maintenanceCustomMessage": copy.deepcopy(custom_msg) if custom_msg is not None else None,
    }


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
    maint_payload = _build_maintenance_payload(enriched)
    enriched["maintenanceMode"] = maint_payload["maintenanceMode"]
    enriched["maintenanceTemplate"] = maint_payload["maintenanceTemplate"]
    enriched["maintenanceCustomMessage"] = maint_payload["maintenanceCustomMessage"]
    return enriched


@router.get("/maintenance", response_model=MaintenanceStatusOut)
async def get_maintenance_status():
    """Public read-only check returning Maintenance Mode status and active template message."""
    db = get_database()
    row = await db.settings.find_one({"key": "main"})
    raw_data = row["data"] if (row and isinstance(row.get("data"), dict)) else DEFAULT_SETTINGS
    return _build_maintenance_payload(raw_data)


@router.head("/maintenance", status_code=200)
async def head_maintenance_status():
    """Public HEAD check returning HTTP 200 with an empty body for uptime monitoring."""
    return Response(status_code=200)


@router.patch("/maintenance", response_model=MaintenanceStatusOut)
@router.put("/maintenance", response_model=MaintenanceStatusOut)
async def set_maintenance_status(
    payload: MaintenanceModeUpdate,
    request: Request,
    admin: dict = Depends(get_current_admin),
):
    """Update Maintenance Mode ON/OFF, active template, and/or saved custom message (admin only)."""
    db = get_database()
    row = await db.settings.find_one({"key": "main"})
    current_data = (
        copy.deepcopy(row["data"])
        if (row and isinstance(row.get("data"), dict))
        else copy.deepcopy(DEFAULT_SETTINGS)
    )

    if payload.maintenanceMode is not None:
        current_data["maintenanceMode"] = bool(payload.maintenanceMode)

    if payload.maintenanceCustomMessage is not None:
        current_data["maintenanceCustomMessage"] = payload.maintenanceCustomMessage.model_dump()

    if payload.maintenanceTemplate is not None:
        if payload.maintenanceTemplate == "custom":
            if _normalize_custom_maintenance_message(current_data.get("maintenanceCustomMessage")) is None:
                raise HTTPException(
                    status_code=400,
                    detail="Please save a custom message with heading and description before activating Custom Message."
                )
            current_data["maintenanceTemplate"] = "custom"
        else:
            # Switching to or restoring permanent Default Template preserves saved maintenanceCustomMessage
            current_data["maintenanceTemplate"] = "default"
    elif "maintenanceTemplate" not in current_data:
        current_data["maintenanceTemplate"] = "default"

    await db.settings.update_one(
        {"key": "main"},
        {"$set": {"key": "main", "data": current_data}},
        upsert=True,
    )
    out = _build_maintenance_payload(current_data)
    security_logger.info(
        f"Admin '{admin['username']}' updated maintenance settings "
        f"(mode={'ON' if out['maintenanceMode'] else 'OFF'}, template={out['maintenanceTemplate']}) "
        f"from IP {_get_client_ip(request)}."
    )
    return out


@router.get("", response_model=StoreSettings)
async def get_store_settings():
    db = get_database()
    row = await db.settings.find_one({"key": "main"})
    raw_data = row["data"] if (row and isinstance(row.get("data"), dict)) else DEFAULT_SETTINGS
    return _enrich_public_settings(raw_data)


@router.put("", response_model=StoreSettings)
async def update_store_settings(payload: StoreSettings, admin: dict = Depends(get_current_admin)):
    db = get_database()
    existing_row = await db.settings.find_one({"key": "main"})
    existing_data = existing_row["data"] if (existing_row and isinstance(existing_row.get("data"), dict)) else {}

    data_dict = payload.model_dump()
    if "maintenanceMode" not in payload.model_fields_set:
        data_dict["maintenanceMode"] = bool(existing_data.get("maintenanceMode", False))
    else:
        data_dict["maintenanceMode"] = bool(data_dict.get("maintenanceMode", False))

    if "maintenanceCustomMessage" not in payload.model_fields_set:
        data_dict["maintenanceCustomMessage"] = _normalize_custom_maintenance_message(existing_data.get("maintenanceCustomMessage"))
    elif data_dict.get("maintenanceCustomMessage") is not None:
        data_dict["maintenanceCustomMessage"] = _normalize_custom_maintenance_message(data_dict["maintenanceCustomMessage"])

    if "maintenanceTemplate" not in payload.model_fields_set:
        existing_tpl = str(existing_data.get("maintenanceTemplate") or "default").strip().lower()
        data_dict["maintenanceTemplate"] = "custom" if (existing_tpl == "custom" and data_dict["maintenanceCustomMessage"] is not None) else "default"
    else:
        req_tpl = str(data_dict.get("maintenanceTemplate") or "default").strip().lower()
        data_dict["maintenanceTemplate"] = "custom" if (req_tpl == "custom" and data_dict["maintenanceCustomMessage"] is not None) else "default"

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
