"""
Secure SVG validation, sanitization, and WEBP rasterization.

Prevents XML External Entity (XXE) injection, DTD/Billion-Laughs bombs,
embedded JavaScript/SMIL/HTML/foreignObject XSS, event-handler injection,
SSRF/external references, and oversized/complex vector DoS payloads.

Valid SVGs are NEVER stored or served in raw XML form; they are rasterized
in-memory via resvg-py and verified/re-encoded to WEBP via Pillow.
"""

import io
import math
import re
import xml.etree.ElementTree as ET
from typing import Dict, Optional, Set, Tuple

import resvg_py
from defusedxml import DefusedXmlException
from defusedxml import ElementTree as DefusedET
from fastapi import HTTPException
from PIL import Image, UnidentifiedImageError

SVG_NAMESPACE = "http://www.w3.org/2000/svg"
XLINK_NAMESPACE = "http://www.w3.org/1999/xlink"
XML_NAMESPACE = "http://www.w3.org/XML/1998/namespace"

MAX_SVG_FILE_BYTES = 5 * 1024 * 1024  # 5 MB raw XML markup cap inside 10 MB upload cap
MAX_SVG_WIDTH = 5000
MAX_SVG_HEIGHT = 5000
MAX_SVG_PIXELS = 25_000_000
MAX_SVG_ELEMENTS = 5000
MAX_SVG_DEPTH = 32
MAX_SVG_USE_ELEMENTS = 100
MAX_SVG_PATH_LENGTH = 250_000
MAX_SVG_STYLE_BYTES = 50_000
DEFAULT_SVG_DIMENSION = 512

ALLOWED_SVG_TAGS: Set[str] = {
    "svg",
    "g",
    "defs",
    "symbol",
    "title",
    "desc",
    "path",
    "circle",
    "ellipse",
    "rect",
    "line",
    "polyline",
    "polygon",
    "text",
    "tspan",
    "textpath",
    "lineargradient",
    "radialgradient",
    "stop",
    "clippath",
    "mask",
    "pattern",
    "filter",
    "fegaussianblur",
    "feoffset",
    "feblend",
    "fecolormatrix",
    "femerge",
    "femergenode",
    "fedropshadow",
    "feflood",
    "fecomposite",
    "marker",
    "use",
    "style",
    "switch",
}

SCRIPT_TAGS: Set[str] = {"script", "handler", "listener"}
EMBEDDED_HTML_TAGS: Set[str] = {
    "foreignobject",
    "iframe",
    "frame",
    "frameset",
    "html",
    "head",
    "body",
    "object",
    "embed",
    "applet",
    "meta",
    "link",
    "base",
    "form",
    "input",
    "button",
    "textarea",
    "select",
    "audio",
    "video",
    "source",
    "canvas",
}
EXTERNAL_OR_DYNAMIC_TAGS: Set[str] = {
    "animate",
    "animatemotion",
    "animatetransform",
    "animatecolor",
    "set",
    "image",
    "feimage",
    "mpath",
}

FORBIDDEN_ATTR_NAMES: Set[str] = {
    "src",
    "srcdoc",
    "action",
    "formaction",
    "poster",
    "data",
    "dynsrc",
    "lowsrc",
}

SAFE_FRAGMENT_RE = re.compile(r"^#[A-Za-z_][A-Za-z0-9_.:-]*$")
CSS_URL_FUNC_RE = re.compile(r"url\s*\(([^)]*)\)", re.IGNORECASE)
UNSAFE_SCHEME_OR_EXPR_RE = re.compile(
    r"(?:javascript\s*:|vbscript\s*:|data\s*:|file\s*:|blob\s*:|https?\s*:|//|@import|expression\s*\(|-moz-binding|behavior\s*:|<\s*script|<\s*iframe|<\s*foreignobject)",
    re.IGNORECASE,
)
DTD_OR_ENTITY_RE = re.compile(r"<!\s*(?:DOCTYPE|ENTITY|ELEMENT|ATTLIST|NOTATION)\b", re.IGNORECASE)
DISALLOWED_PI_RE = re.compile(r"<\?\s*(?:import|xml-stylesheet)\b", re.IGNORECASE)
LENGTH_RE = re.compile(r"^\s*([+-]?(?:\d+(?:\.\d+)?|\.\d+))\s*(px|pt|pc|cm|mm|in|%)?\s*$", re.IGNORECASE)

UNIT_TO_PX: Dict[str, float] = {
    "": 1.0,
    "px": 1.0,
    "pt": 96.0 / 72.0,
    "pc": 16.0,
    "in": 96.0,
    "cm": 96.0 / 2.54,
    "mm": 96.0 / 25.4,
}


def _split_xml_tag(tag: str) -> Tuple[str, str]:
    if not isinstance(tag, str):
        raise HTTPException(status_code=400, detail="Malformed SVG XML node.")
    if tag.startswith("{"):
        end_idx = tag.find("}")
        if end_idx == -1:
            raise HTTPException(status_code=400, detail="Malformed SVG XML namespace.")
        return tag[1:end_idx], tag[end_idx + 1 :]
    return "", tag


def _normalize_for_scan(val: str) -> str:
    # Remove ASCII control characters and spaces to catch obfuscated schemes like "java\nscript:"
    return re.sub(r"[\x00-\x20]+", "", str(val or ""))


def _validate_css_urls_and_expressions(val: str, context_label: str) -> None:
    compact = _normalize_for_scan(val)
    if UNSAFE_SCHEME_OR_EXPR_RE.search(val) or UNSAFE_SCHEME_OR_EXPR_RE.search(compact):
        raise HTTPException(
            status_code=400,
            detail=f"Unsafe SVG rejected: disallowed URL scheme, external reference, or active content in {context_label}.",
        )
    for match in CSS_URL_FUNC_RE.finditer(val):
        inner = match.group(1).strip().strip("\"'").strip()
        if not SAFE_FRAGMENT_RE.match(inner):
            raise HTTPException(
                status_code=400,
                detail=f"Unsafe SVG rejected: external or invalid url(...) reference in {context_label}.",
            )


def _validate_attributes(elem: ET.Element, local_tag: str) -> Tuple[Dict[str, str], Optional[str]]:
    clean_attrs: Dict[str, str] = {}
    use_target_id: Optional[str] = None

    for raw_name, raw_val in elem.attrib.items():
        attr_ns, attr_local = _split_xml_tag(raw_name)
        if attr_ns not in ("", XLINK_NAMESPACE, XML_NAMESPACE):
            raise HTTPException(
                status_code=400,
                detail="Unsafe SVG rejected: unsupported XML attribute namespace.",
            )

        attr_lower = attr_local.lower()
        val_str = str(raw_val or "")

        if attr_lower.startswith("on"):
            raise HTTPException(
                status_code=400,
                detail=f"Unsafe SVG rejected: event handler attribute '{attr_local}' is not allowed.",
            )

        if attr_lower in FORBIDDEN_ATTR_NAMES:
            raise HTTPException(
                status_code=400,
                detail=f"Unsafe SVG rejected: attribute '{attr_local}' is not allowed.",
            )

        if attr_lower == "d" and len(val_str) > MAX_SVG_PATH_LENGTH:
            raise HTTPException(
                status_code=400,
                detail="SVG path data exceeds maximum safe complexity limit.",
            )

        if attr_lower == "style" and len(val_str) > MAX_SVG_STYLE_BYTES:
            raise HTTPException(
                status_code=400,
                detail="SVG inline style exceeds maximum allowed size.",
            )

        if attr_lower in ("href", "from", "to", "values"):
            stripped_ref = val_str.strip()
            if attr_lower == "href" or attr_ns == XLINK_NAMESPACE:
                if not SAFE_FRAGMENT_RE.match(stripped_ref):
                    raise HTTPException(
                        status_code=400,
                        detail="Unsafe SVG rejected: external references and unsafe href URLs are not allowed.",
                    )
                use_target_id = stripped_ref[1:]
            else:
                _validate_css_urls_and_expressions(val_str, f"attribute '{attr_local}'")
        else:
            _validate_css_urls_and_expressions(val_str, f"attribute '{attr_local}'")

        if attr_ns == XLINK_NAMESPACE:
            clean_attrs[f"{{{XLINK_NAMESPACE}}}{attr_local}"] = val_str
        elif attr_ns == XML_NAMESPACE:
            clean_attrs[f"{{{XML_NAMESPACE}}}{attr_local}"] = val_str
        else:
            clean_attrs[attr_local] = val_str

    return clean_attrs, use_target_id


def _parse_viewbox(raw_vb: Optional[str]) -> Optional[Tuple[float, float]]:
    if not raw_vb:
        return None
    parts = [p for p in re.split(r"[\s,]+", raw_vb.strip()) if p]
    if len(parts) != 4:
        raise HTTPException(status_code=400, detail="Invalid SVG viewBox format.")
    try:
        nums = [float(p) for p in parts]
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid SVG viewBox coordinates.")
    if any(not math.isfinite(n) for n in nums):
        raise HTTPException(status_code=400, detail="Invalid non-finite SVG viewBox values.")
    vb_w, vb_h = nums[2], nums[3]
    if vb_w <= 0 or vb_h <= 0:
        raise HTTPException(status_code=400, detail="SVG viewBox width and height must be positive.")
    if vb_w > MAX_SVG_WIDTH or vb_h > MAX_SVG_HEIGHT or (vb_w * vb_h) > MAX_SVG_PIXELS:
        raise HTTPException(
            status_code=400,
            detail=f"SVG viewBox dimensions exceed maximum allowed limit of {MAX_SVG_WIDTH}x{MAX_SVG_HEIGHT}px.",
        )
    return vb_w, vb_h


def _parse_svg_length(raw_len: Optional[str], vb_dim: Optional[float]) -> Optional[float]:
    if raw_len is None or not str(raw_len).strip():
        return None
    m = LENGTH_RE.match(str(raw_len))
    if not m:
        raise HTTPException(status_code=400, detail=f"Invalid or unsupported SVG dimension '{raw_len}'.")
    val = float(m.group(1))
    unit = (m.group(2) or "").lower()
    if not math.isfinite(val) or val <= 0:
        raise HTTPException(status_code=400, detail="SVG width and height must be positive numbers.")
    if unit == "%":
        if not vb_dim or vb_dim <= 0:
            return None
        return vb_dim * (val / 100.0)
    return val * UNIT_TO_PX[unit]


def _resolve_render_dimensions(root: ET.Element) -> Tuple[int, int]:
    vb_dims = _parse_viewbox(root.attrib.get("viewBox") or root.attrib.get("viewbox"))
    vb_w, vb_h = vb_dims if vb_dims else (None, None)

    w_px = _parse_svg_length(root.attrib.get("width"), vb_w)
    h_px = _parse_svg_length(root.attrib.get("height"), vb_h)

    if w_px is not None and h_px is None:
        if vb_w and vb_h:
            h_px = w_px * (vb_h / vb_w)
        else:
            h_px = w_px
    elif h_px is not None and w_px is None:
        if vb_w and vb_h:
            w_px = h_px * (vb_w / vb_h)
        else:
            w_px = h_px
    elif w_px is None and h_px is None:
        if vb_w and vb_h:
            w_px, h_px = vb_w, vb_h
        else:
            w_px, h_px = float(DEFAULT_SVG_DIMENSION), float(DEFAULT_SVG_DIMENSION)

    if not math.isfinite(w_px) or not math.isfinite(h_px) or w_px <= 0 or h_px <= 0:
        raise HTTPException(status_code=400, detail="Invalid SVG image dimensions.")

    if w_px > MAX_SVG_WIDTH or h_px > MAX_SVG_HEIGHT:
        raise HTTPException(
            status_code=400,
            detail=f"Image dimensions exceed maximum allowed limit of {MAX_SVG_WIDTH}x{MAX_SVG_HEIGHT}px (uploaded SVG: {int(round(w_px))}x{int(round(h_px))}px).",
        )

    if (w_px * h_px) > MAX_SVG_PIXELS:
        raise HTTPException(
            status_code=400,
            detail="SVG pixel count exceeds maximum safe limit (decompression bomb protection).",
        )

    return max(1, int(round(w_px))), max(1, int(round(h_px)))


def sanitize_svg_markup(content: bytes) -> Tuple[str, int, int]:
    """
    Validate raw SVG bytes against XXE, XSS, active content, external URLs,
    complexity limits, and oversized dimensions. Return (clean_svg_xml, width, height).
    """
    if not content or len(content) < 7:
        raise HTTPException(status_code=400, detail="Invalid SVG file: content too short or empty.")

    if len(content) > MAX_SVG_FILE_BYTES:
        raise HTTPException(
            status_code=400,
            detail=f"SVG file exceeds maximum allowed complexity size of {MAX_SVG_FILE_BYTES // (1024 * 1024)} MB.",
        )

    if b"\x00" in content:
        raise HTTPException(status_code=400, detail="Malformed SVG file: null bytes are not permitted.")

    for byte in content:
        if byte < 32 and byte not in (9, 10, 13):
            raise HTTPException(status_code=400, detail="Malformed SVG file: invalid control characters detected.")

    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError:
        raise HTTPException(status_code=400, detail="Malformed SVG file: SVG must be valid UTF-8 text.")

    if text.startswith("\ufeff"):
        text = text[1:]

    if DTD_OR_ENTITY_RE.search(text):
        raise HTTPException(
            status_code=400,
            detail="Unsafe SVG rejected: XML DOCTYPE and ENTITY declarations are not allowed (XXE protection).",
        )

    if DISALLOWED_PI_RE.search(text):
        raise HTTPException(
            status_code=400,
            detail="Unsafe SVG rejected: XML stylesheet or import processing instructions are not allowed.",
        )

    try:
        parsed_root = DefusedET.fromstring(
            text,
            forbid_dtd=True,
            forbid_entities=True,
            forbid_external=True,
        )
    except DefusedXmlException:
        raise HTTPException(
            status_code=400,
            detail="Unsafe SVG rejected: XML entities or external references are not allowed (XXE protection).",
        )
    except Exception:
        raise HTTPException(status_code=400, detail="Malformed SVG file: invalid XML structure.")

    root_ns, root_local = _split_xml_tag(parsed_root.tag)
    if root_ns not in ("", SVG_NAMESPACE) or root_local.lower() != "svg":
        raise HTTPException(
            status_code=400,
            detail="Invalid SVG file: root element must be <svg> in the SVG namespace.",
        )

    state = {"elements": 0, "uses": 0, "text_bytes": 0}
    defined_ids: Set[str] = set()
    use_edges: Dict[str, Set[str]] = {}

    def _walk(node: ET.Element, depth: int, current_def_id: Optional[str]) -> ET.Element:
        if depth > MAX_SVG_DEPTH:
            raise HTTPException(status_code=400, detail="SVG nesting depth exceeds maximum safe limit.")

        state["elements"] += 1
        if state["elements"] > MAX_SVG_ELEMENTS:
            raise HTTPException(status_code=400, detail="SVG element count exceeds maximum safe complexity limit.")

        ns, local_tag = _split_xml_tag(node.tag)
        if ns not in ("", SVG_NAMESPACE):
            raise HTTPException(
                status_code=400,
                detail="Unsafe SVG rejected: non-SVG XML namespaces (such as embedded XHTML) are not allowed.",
            )

        tag_lower = local_tag.lower()
        if tag_lower in SCRIPT_TAGS:
            raise HTTPException(
                status_code=400,
                detail=f"Unsafe SVG rejected: <{local_tag}> script execution elements are not allowed.",
            )
        if tag_lower in EMBEDDED_HTML_TAGS:
            raise HTTPException(
                status_code=400,
                detail=f"Unsafe SVG rejected: embedded HTML/frame element <{local_tag}> is not allowed.",
            )
        if tag_lower in EXTERNAL_OR_DYNAMIC_TAGS:
            raise HTTPException(
                status_code=400,
                detail=f"Unsafe SVG rejected: element <{local_tag}> is not allowed for security reasons.",
            )
        if tag_lower not in ALLOWED_SVG_TAGS:
            raise HTTPException(
                status_code=400,
                detail=f"Unsafe SVG rejected: unsupported SVG element <{local_tag}>.",
            )

        if tag_lower == "use":
            state["uses"] += 1
            if state["uses"] > MAX_SVG_USE_ELEMENTS:
                raise HTTPException(status_code=400, detail="SVG <use> element count exceeds maximum safe limit.")

        clean_attrs, use_target_id = _validate_attributes(node, tag_lower)
        node_id = clean_attrs.get("id")
        if node_id:
            defined_ids.add(node_id)

        active_def_id = node_id or current_def_id
        if tag_lower == "use" and use_target_id:
            if active_def_id == use_target_id:
                raise HTTPException(status_code=400, detail="Unsafe SVG rejected: self-referencing <use> element.")
            if active_def_id:
                use_edges.setdefault(active_def_id, set()).add(use_target_id)

        out_tag = f"{{{SVG_NAMESPACE}}}{local_tag}"
        clean_elem = ET.Element(out_tag, clean_attrs)

        if node.text:
            state["text_bytes"] += len(node.text)
            if state["text_bytes"] > MAX_SVG_STYLE_BYTES * 2:
                raise HTTPException(status_code=400, detail="SVG text/style payload exceeds maximum allowed size.")
            if tag_lower == "style":
                if len(node.text) > MAX_SVG_STYLE_BYTES:
                    raise HTTPException(status_code=400, detail="SVG <style> block exceeds maximum allowed size.")
                _validate_css_urls_and_expressions(node.text, "<style> block")
            elif UNSAFE_SCHEME_OR_EXPR_RE.search(node.text) or UNSAFE_SCHEME_OR_EXPR_RE.search(_normalize_for_scan(node.text)):
                raise HTTPException(status_code=400, detail="Unsafe SVG rejected: suspicious content in text node.")
            clean_elem.text = node.text

        if node.tail:
            state["text_bytes"] += len(node.tail)
            if UNSAFE_SCHEME_OR_EXPR_RE.search(node.tail):
                raise HTTPException(status_code=400, detail="Unsafe SVG rejected: suspicious trailing XML content.")
            clean_elem.tail = node.tail

        for child in list(node):
            clean_elem.append(_walk(child, depth + 1, active_def_id))

        return clean_elem

    clean_root = _walk(parsed_root, 1, None)

    # Detect cyclic <use> amplification chains (e.g. A -> B -> A)
    visiting: Set[str] = set()
    visited: Set[str] = set()

    def _has_cycle(node_id: str) -> bool:
        if node_id in visiting:
            return True
        if node_id in visited:
            return False
        visiting.add(node_id)
        for nxt in use_edges.get(node_id, ()):
            if _has_cycle(nxt):
                return True
        visiting.remove(node_id)
        visited.add(node_id)
        return False

    for src_id in list(use_edges.keys()):
        if _has_cycle(src_id):
            raise HTTPException(status_code=400, detail="Unsafe SVG rejected: cyclic <use> reference detected.")

    target_w, target_h = _resolve_render_dimensions(parsed_root)

    ET.register_namespace("", SVG_NAMESPACE)
    ET.register_namespace("xlink", XLINK_NAMESPACE)
    clean_svg_xml = ET.tostring(clean_root, encoding="unicode")
    return clean_svg_xml, target_w, target_h


def sanitize_and_rasterize_svg_to_webp(content: bytes) -> Tuple[bytes, int, int]:
    """
    Validate and sanitize SVG markup, rasterize safely in memory via resvg-py,
    verify rendered pixel dimensions with Pillow, and re-encode as WEBP.
    """
    clean_svg_xml, target_w, target_h = sanitize_svg_markup(content)

    try:
        png_bytes = resvg_py.svg_to_bytes(
            svg_string=clean_svg_xml,
            width=target_w,
            height=target_h,
            skip_system_fonts=True,
            resources_dir=None,
        )
    except Exception:
        raise HTTPException(
            status_code=400,
            detail="Failed to rasterize SVG file into a valid image. Please upload a clean vector SVG or standard raster image.",
        )

    if not png_bytes or not png_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        raise HTTPException(
            status_code=400,
            detail="SVG conversion failed to produce a valid raster output.",
        )

    try:
        with Image.open(io.BytesIO(png_bytes)) as img:
            img.verify()
        with Image.open(io.BytesIO(png_bytes)) as img:
            w, h = img.size
            if w <= 0 or h <= 0 or w > MAX_SVG_WIDTH or h > MAX_SVG_HEIGHT or (w * h) > MAX_SVG_PIXELS:
                raise HTTPException(
                    status_code=400,
                    detail="Converted SVG dimensions exceed maximum safe image limits.",
                )
            out = io.BytesIO()
            img_for_webp = img if img.mode in ("RGB", "RGBA") else img.convert("RGBA")
            img_for_webp.save(out, format="WEBP", quality=92, method=6)
            webp_bytes = out.getvalue()
            if not webp_bytes:
                raise HTTPException(status_code=400, detail="Converted WEBP image is empty.")
            return webp_bytes, w, h
    except Image.DecompressionBombError:
        raise HTTPException(status_code=400, detail="SVG rejected: decompression bomb detected after rasterization.")
    except HTTPException:
        raise
    except (UnidentifiedImageError, SyntaxError, ValueError, Exception):
        raise HTTPException(status_code=400, detail="Failed to convert rasterized SVG output to WEBP.")
