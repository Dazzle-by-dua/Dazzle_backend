import io
import re
import uuid
import datetime
from typing import List
from pathlib import Path
from PIL import Image, UnidentifiedImageError
from fastapi import APIRouter, HTTPException, UploadFile, File, Form, Depends
from app.config import UPLOAD_DIR
from app.database import get_database, clean_doc
from app.models.schemas import MediaOut
from app.security import get_current_admin
from app.cloudinary_service import (
    is_cloudinary_configured,
    upload_image_to_cloudinary,
    delete_image_from_cloudinary
)
from app.svg_sanitizer import sanitize_and_rasterize_svg_to_webp

router = APIRouter(prefix="/api/media", tags=["Media Assets"])

MAX_IMAGE_WIDTH = 5000
MAX_IMAGE_HEIGHT = 5000
MAX_IMAGE_PIXELS = 25_000_000
Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
ALLOWED_IMAGE_FORMATS = {"JPEG", "PNG", "GIF", "WEBP", "AVIF"}
RASTER_CONTENT_TYPES = {"image/jpeg", "image/jpg", "image/png", "image/gif", "image/webp", "image/avif"}


def is_allowed_upload_mime_or_svg(content_type: str, filename: str = "") -> bool:
    ct = (content_type or "").split(";")[0].strip().lower()
    fname = (filename or "").strip().lower()
    if ct.startswith("image/"):
        return True
    if not ct and fname.endswith(".svg"):
        return True
    return False


def is_svg_upload_candidate(content_type: str, filename: str = "") -> bool:
    ct = (content_type or "").split(";")[0].strip().lower()
    fname = (filename or "").strip().lower()
    if ct in RASTER_CONTENT_TYPES:
        return False
    return ct == "image/svg+xml" or (fname.endswith(".svg") and ct in ("", "image/svg+xml"))


def process_and_sanitize_uploaded_image(content: bytes, content_type: str = "", filename: str = "") -> tuple[bytes, str]:
    """
    Validate and sanitize either a standard raster image or an SVG image.
    SVG inputs are strictly parsed/validated against XSS/XXE/SSRF and rasterized to WEBP.
    Raster inputs pass through magic-byte + Pillow validation and metadata-stripping re-encoding.
    Returns (clean_bytes, normalized_format).
    """
    if is_svg_upload_candidate(content_type, filename):
        webp_bytes, _, _ = sanitize_and_rasterize_svg_to_webp(content)
        return webp_bytes, "webp"

    detected_format = validate_image_signature(content)
    clean_bytes = sanitize_and_reencode_image(content, detected_format)
    return clean_bytes, detected_format


@router.get("", response_model=List[MediaOut])
async def get_media_list():
    """Retrieve all tracked media assets (read-only)."""
    db = get_database()
    media_records = await db.media.find({}).sort("id", -1).to_list(length=500)
    return [clean_doc(m) for m in media_records]


def validate_image_signature(content: bytes) -> str:
    """
    Validate magic byte signatures and perform full image decoding verification using Pillow.
    Rejects empty/truncated streams, SVG/XML/HTML payloads (Stored XSS), decompression bombs,
    and oversized dimensions (>5000px or >25MP).
    Returns detected format in lowercase ("jpeg", "png", "gif", "webp", "avif").
    """
    if len(content) < 12:
        raise HTTPException(
            status_code=400,
            detail="Invalid image file: content too short or corrupted."
        )

    lower_head = content[:1024].lower()
    if b"<svg" in lower_head or b"<?xml" in lower_head or b"<!doctype svg" in lower_head or b"<html" in lower_head or b"<script" in lower_head:
        raise HTTPException(
            status_code=400,
            detail="SVG uploads are disabled for security reasons (script injection risk). Please use standard raster formats (JPEG, PNG, WEBP, GIF, AVIF)."
        )

    is_magic_ok = False
    if content.startswith(b"\xff\xd8\xff"):
        is_magic_ok = True
    elif content.startswith(b"\x89PNG\r\n\x1a\n"):
        is_magic_ok = True
    elif content.startswith(b"GIF87a") or content.startswith(b"GIF89a"):
        is_magic_ok = True
    elif content.startswith(b"RIFF") and len(content) >= 12 and content[8:12] == b"WEBP":
        is_magic_ok = True
    elif len(content) >= 12 and content[4:8] == b"ftyp" and content[8:12] in (b"avif", b"avis", b"mif1"):
        is_magic_ok = True

    if not is_magic_ok:
        raise HTTPException(
            status_code=400,
            detail="Invalid image contents: file signature does not match any allowed image format (JPEG, PNG, WEBP, GIF, AVIF)."
        )

    try:
        with Image.open(io.BytesIO(content)) as img:
            img.verify()
            fmt = (img.format or "").upper()
            if fmt not in ALLOWED_IMAGE_FORMATS:
                raise HTTPException(
                    status_code=400,
                    detail=f"Unsupported image format '{fmt}'. Allowed formats: JPEG, PNG, WEBP, GIF, AVIF."
                )

        with Image.open(io.BytesIO(content)) as img:
            width, height = img.size
            if width <= 0 or height <= 0:
                raise HTTPException(status_code=400, detail="Invalid image dimensions.")
            if width > MAX_IMAGE_WIDTH or height > MAX_IMAGE_HEIGHT:
                raise HTTPException(
                    status_code=400,
                    detail=f"Image dimensions exceed maximum allowed limit of {MAX_IMAGE_WIDTH}x{MAX_IMAGE_HEIGHT}px (uploaded: {width}x{height}px)."
                )
            if (width * height) > MAX_IMAGE_PIXELS:
                raise HTTPException(
                    status_code=400,
                    detail="Image pixel count exceeds maximum safe limit (decompression bomb protection)."
                )
            return fmt.lower()
    except Image.DecompressionBombError:
        raise HTTPException(status_code=400, detail="Image rejected: decompression bomb detected.")
    except (UnidentifiedImageError, SyntaxError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid image contents: unable to decode image.")
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=400, detail="Failed to decode and verify image file integrity.")


def sanitize_and_reencode_image(content: bytes, detected_format: str) -> bytes:
    """
    Re-encode decoded raster image via Pillow to strip EXIF metadata, comments,
    and any trailing polyglot payloads.
    """
    fmt_upper = detected_format.upper()
    if fmt_upper == "JPG":
        fmt_upper = "JPEG"
    with Image.open(io.BytesIO(content)) as img:
        if fmt_upper == "GIF" and getattr(img, "is_animated", False):
            # Verify all frames decode cleanly
            for frame_idx in range(getattr(img, "n_frames", 1)):
                img.seek(frame_idx)
                img.load()
            return content

        out = io.BytesIO()
        if fmt_upper == "JPEG":
            rgb_img = img.convert("RGB") if img.mode not in ("RGB", "L") else img
            rgb_img.save(out, format="JPEG", quality=92, optimize=True)
        elif fmt_upper == "PNG":
            img.save(out, format="PNG", optimize=True)
        elif fmt_upper == "WEBP":
            img.save(out, format="WEBP", quality=92)
        elif fmt_upper == "GIF":
            img.save(out, format="GIF")
        else:
            # AVIF or other supported Pillow raster format
            img.save(out, format=fmt_upper)
        return out.getvalue()


@router.post("/upload", response_model=MediaOut)
async def upload_media(
    file: UploadFile = File(...),
    title: str = Form(None),
    asset_type: str = Form("Product Asset"),
    admin: dict = Depends(get_current_admin)
):
    """
    Upload media to Cloudinary (if configured) or local storage as fallback.
    Validates file MIME-type, enforces 10MB limit via chunked streaming,
    verifies magic bytes + Pillow decoding, re-encodes to strip metadata/polyglots,
    and generates safe server-side filenames.
    """
    db = get_database()
    raw_name = (file.filename or "media.jpg").replace("\\", "/").split("/")[-1]
    disp_title = (title or raw_name.rsplit(".", 1)[0].replace("_", " ").title())[:120]
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()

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
    detected_mime = f"image/{detected_format}"

    safe_base = re.sub(r"[^a-zA-Z0-9_-]", "_", raw_name.rsplit(".", 1)[0]).lower()[:40] or "image"
    server_filename = f"{safe_base}_{uuid.uuid4().hex[:10]}.{detected_format}"

    if is_cloudinary_configured():
        cloud_res = await upload_image_to_cloudinary(
            file_content=clean_bytes,
            filename=server_filename,
            folder="dazzle_by_dua"
        )
        url = cloud_res["secure_url"]
        public_id = cloud_res["public_id"]
        fsize = cloud_res.get("bytes", len(clean_bytes))
        asset_kind = "Cloudinary Asset"
    else:
        UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
        target_path = (UPLOAD_DIR / server_filename).resolve()
        if not str(target_path).startswith(str(UPLOAD_DIR.resolve())):
            raise HTTPException(status_code=400, detail="Invalid upload path.")
        try:
            with target_path.open("wb") as buffer:
                buffer.write(clean_bytes)
            fsize = target_path.stat().st_size
            url = f"/uploads/{server_filename}"
            public_id = None
            asset_kind = asset_type
        except Exception as upload_err:
            if target_path.exists():
                try:
                    target_path.unlink()
                except Exception:
                    pass
            raise upload_err

    last_m = await db.media.find({}).sort("id", -1).limit(1).to_list(1)
    mid = (last_m[0]["id"] + 1) if last_m and "id" in last_m[0] else 1

    doc = {
        "id": mid,
        "filename": server_filename,
        "original_filename": raw_name[:120],
        "title": disp_title,
        "type": asset_kind,
        "url": url,
        "secure_url": url,
        "public_id": public_id,
        "size": fsize,
        "mime_type": detected_mime,
        "created_at": now_iso
    }
    await db.media.insert_one(doc)

    return {
        "id": mid,
        "filename": server_filename,
        "title": disp_title,
        "type": asset_kind,
        "url": url,
        "size": fsize,
        "mime_type": detected_mime,
        "created_at": now_iso
    }


@router.delete("/{identifier:path}")
async def delete_media(identifier: str, admin: dict = Depends(get_current_admin)):
    """Delete media asset from Cloudinary / disk and MongoDB."""
    db = get_database()
    clean_ident = identifier.strip()
    if ".." in clean_ident:
        raise HTTPException(status_code=400, detail="Invalid media identifier.")

    query = {"$or": [
        {"filename": clean_ident},
        {"public_id": clean_ident}
    ]}
    if clean_ident.isdigit():
        query["$or"].append({"id": int(clean_ident)})

    record = await db.media.find_one(query)

    if record:
        if record.get("public_id") and is_cloudinary_configured():
            try:
                await delete_image_from_cloudinary(record["public_id"])
            except Exception:
                pass

        if record.get("filename"):
            clean_name = Path(record["filename"]).name
            target_path = (UPLOAD_DIR / clean_name).resolve()
            if str(target_path).startswith(str(UPLOAD_DIR.resolve())) and target_path.exists():
                try:
                    target_path.unlink()
                except Exception:
                    pass

        await db.media.delete_one({"_id": record["_id"]})
        return {"success": True, "message": "Media asset deleted."}

    clean_name = Path(clean_ident).name
    target_path = (UPLOAD_DIR / clean_name).resolve()
    if str(target_path).startswith(str(UPLOAD_DIR.resolve())) and target_path.exists():
        try:
            target_path.unlink()
        except Exception:
            pass

    await db.media.delete_one({"filename": clean_name})
    return {"success": True, "message": "Media asset deleted."}
