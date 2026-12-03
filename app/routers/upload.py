import re
import uuid
import datetime
import logging
from typing import Optional
from fastapi import APIRouter, HTTPException, UploadFile, File, Form, Depends
from pydantic import BaseModel
from app.database import get_database
from app.security import get_current_admin
from app.cloudinary_service import (
    upload_image_to_cloudinary,
    delete_image_from_cloudinary,
    get_cloudinary_health
)
from app.routers.media import (
    is_allowed_upload_mime_or_svg,
    process_and_sanitize_uploaded_image,
)

router = APIRouter(prefix="/api/upload", tags=["Cloudinary Upload"])
logger = logging.getLogger("dazzle.upload")

ALLOWED_UPLOAD_FOLDERS = {
    "dazzle_by_dua",
    "dazzle_by_dua/products",
    "dazzle_by_dua/media",
    "dazzle_by_dua/combos",
    "dazzle_by_dua/categories",
    "dazzle_by_dua/homepage",
}


class DeleteImageRequest(BaseModel):
    public_id: str


@router.get("/status")
async def get_upload_status(admin: dict = Depends(get_current_admin)):
    """Check if Cloudinary image upload system is configured and verified (admin-only)."""
    health = get_cloudinary_health()
    return {
        "status": health["status"],
        "cloudinary_configured": health["configured"],
        "cloudinary_verified": health["verified"],
        "cloud_name": health["cloud_name"],
        "storage": "cloudinary" if health["verified"] else ("unverified" if health["configured"] else "not_configured")
    }


@router.post("/image")
async def upload_image(
    file: UploadFile = File(...),
    folder: str = Form("dazzle_by_dua"),
    title: Optional[str] = Form(None),
    admin: dict = Depends(get_current_admin)
):
    """
    Upload an image from device directly to Cloudinary.
    Validates MIME-type, enforces 10MB chunked streaming limit,
    verifies magic bytes + Pillow decoding, re-encodes to strip EXIF/polyglots,
    validates target folder, and saves metadata to MongoDB.
    """
    clean_folder = (folder or "dazzle_by_dua").strip().strip("/")
    if clean_folder not in ALLOWED_UPLOAD_FOLDERS:
        raise HTTPException(status_code=400, detail="Invalid upload folder.")

    raw_name = (file.filename or "image.jpg").replace("\\", "/").split("/")[-1]
    if not is_allowed_upload_mime_or_svg(file.content_type or "", raw_name):
        raise HTTPException(
            status_code=400,
            detail="Only image files (JPEG, PNG, WEBP, GIF, AVIF, SVG) are allowed."
        )

    MAX_FILE_SIZE = 10 * 1024 * 1024
    CHUNK_SIZE = 64 * 1024
    chunks = []
    total_size = 0

    while True:
        chunk = await file.read(CHUNK_SIZE)
        if not chunk:
            break
        total_size += len(chunk)
        if total_size > MAX_FILE_SIZE:
            raise HTTPException(
                status_code=413,
                detail="Image size exceeds the 10 MB limit (uploaded: >10 MB). Please choose a smaller file."
            )
        chunks.append(chunk)

    if total_size == 0:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")

    file_bytes = b"".join(chunks)
    clean_bytes, detected_format = process_and_sanitize_uploaded_image(
        file_bytes,
        content_type=file.content_type or "",
        filename=raw_name,
    )

    safe_base = re.sub(r"[^a-zA-Z0-9_-]", "_", raw_name.rsplit(".", 1)[0]).lower()[:40] or "image"
    server_filename = f"{safe_base}_{uuid.uuid4().hex[:10]}.{detected_format}"
    display_title = (title or raw_name.rsplit(".", 1)[0].replace("_", " ").title())[:120]

    cloud_result = await upload_image_to_cloudinary(
        file_content=clean_bytes,
        filename=server_filename,
        folder=clean_folder
    )

    secure_url = cloud_result["secure_url"]
    public_id = cloud_result["public_id"]

    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    try:
        db = get_database()
        last_m = await db.media.find({}).sort("id", -1).limit(1).to_list(1)
        mid = (last_m[0]["id"] + 1) if last_m and "id" in last_m[0] else 1

        media_doc = {
            "id": mid,
            "filename": server_filename,
            "original_filename": raw_name[:120],
            "title": display_title,
            "type": "Cloudinary Asset",
            "url": secure_url,
            "secure_url": secure_url,
            "public_id": public_id,
            "size": cloud_result.get("bytes", len(clean_bytes)),
            "mime_type": f"image/{detected_format}",
            "created_at": now_iso
        }
        await db.media.insert_one(media_doc)
    except Exception as db_err:
        logger.warning(f"Could not record media asset to database: {type(db_err).__name__}")

    return {
        "success": True,
        "secure_url": secure_url,
        "url": secure_url,
        "public_id": public_id,
        "filename": server_filename,
        "format": cloud_result.get("format"),
        "size": cloud_result.get("bytes"),
        "width": cloud_result.get("width"),
        "height": cloud_result.get("height"),
        "created_at": now_iso
    }


@router.delete("/image")
async def delete_image(
    payload: DeleteImageRequest,
    admin: dict = Depends(get_current_admin)
):
    """
    Delete a tracked Dazzle image from Cloudinary by public_id and remove from MongoDB.
    """
    public_id = (payload.public_id or "").strip()
    if not public_id or ".." in public_id:
        raise HTTPException(status_code=400, detail="Valid public_id is required.")

    db = get_database()
    tracked = await db.media.find_one({"public_id": public_id})
    if not tracked and not public_id.startswith("dazzle_by_dua/"):
        raise HTTPException(
            status_code=403,
            detail="Cannot delete untracked external image outside Dazzle storage namespace."
        )

    cloud_res = await delete_image_from_cloudinary(public_id)
    await db.media.delete_many({"public_id": public_id})

    return {
        "success": True,
        "message": "Image deleted from Cloudinary.",
        "result": cloud_res
    }
