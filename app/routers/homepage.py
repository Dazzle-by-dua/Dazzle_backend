from typing import Dict, Any
from fastapi import APIRouter, Depends, HTTPException
from app.database import get_database
from app.models.schemas import HomepageConfig
from app.security import get_current_admin

router = APIRouter(prefix="/api/homepage", tags=["Homepage Configuration"])

ALLOWED_SECTIONS = {
    "announcement", "hero", "categories", "newArrivals",
    "featured", "whyChooseUs", "reviewsSection", "instagram", "footer"
}

@router.get("")
async def get_homepage_config() -> Dict[str, Any]:
    db = get_database()
    items = await db.homepage.find({}).to_list(length=100)
    return {doc["section_key"]: doc["data"] for doc in items if "section_key" in doc and "data" in doc}

@router.put("")
async def update_homepage_config(payload: HomepageConfig, admin: dict = Depends(get_current_admin)):
    db = get_database()
    validated = payload.model_dump(exclude_none=True)
    for sec_key, sec_data in validated.items():
        await db.homepage.update_one(
            {"section_key": sec_key},
            {"$set": {"section_key": sec_key, "data": sec_data}},
            upsert=True
        )
    return await get_homepage_config()

@router.patch("/{section_key}")
async def update_homepage_section(section_key: str, payload: Dict[str, Any], admin: dict = Depends(get_current_admin)):
    if section_key not in ALLOWED_SECTIONS:
        raise HTTPException(status_code=400, detail="Invalid homepage section key.")
    db = get_database()
    existing = await db.homepage.find_one({"section_key": section_key})
    current_data = dict(existing["data"]) if existing and "data" in existing else {}
    current_data.update(payload)

    # Validate merged section via HomepageConfig
    validated_sec = HomepageConfig(**{section_key: current_data}).model_dump(exclude_none=True)[section_key]

    await db.homepage.update_one(
        {"section_key": section_key},
        {"$set": {"section_key": section_key, "data": validated_sec}},
        upsert=True
    )
    return {section_key: validated_sec}
