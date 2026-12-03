import io
from unittest.mock import AsyncMock, patch

from PIL import Image
from starlette.testclient import TestClient

from app.config import UPLOAD_DIR
from app.main import app
from tests.test_security_remediation import get_admin_token


client = TestClient(app)


def _auth_headers():
    token = get_admin_token()
    return {"Authorization": f"Bearer {token}"}


def test_valid_svg_upload_to_media_converts_to_webp_only():
    svg = (
        b'<svg xmlns="http://www.w3.org/2000/svg" width="120" height="80" viewBox="0 0 120 80">'
        b'<defs><linearGradient id="goldGrad" x1="0%" y1="0%" x2="100%" y2="0%">'
        b'<stop offset="0%" stop-color="#D4AF7C"/><stop offset="100%" stop-color="#9B753D"/></linearGradient></defs>'
        b'<rect width="120" height="80" rx="12" fill="url(#goldGrad)"/>'
        b'<circle cx="60" cy="40" r="22" fill="#FFFFFF"/>'
        b'</svg>'
    )
    res = client.post(
        "/api/media/upload",
        files={"file": ("necklace_badge.svg", svg, "image/svg+xml")},
        headers=_auth_headers(),
    )
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["mime_type"] == "image/webp"
    assert data["filename"].endswith(".webp")
    assert data["url"].endswith(".webp")

    # Verify stored file on disk is genuine WEBP, NOT raw SVG
    saved_path = UPLOAD_DIR / data["filename"]
    assert saved_path.exists()
    raw_saved = saved_path.read_bytes()
    assert raw_saved.startswith(b"RIFF") and raw_saved[8:12] == b"WEBP"
    assert b"<svg" not in raw_saved.lower()
    with Image.open(io.BytesIO(raw_saved)) as img:
        assert img.format == "WEBP"
        assert img.size == (120, 80)

    try:
        saved_path.unlink()
    except Exception:
        pass


def test_valid_svg_upload_to_cloudinary_endpoint_sends_webp_bytes():
    svg = (
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 200 150">'
        b'<circle cx="100" cy="75" r="60" fill="#D4AF7C"/>'
        b'</svg>'
    )
    mock_cloud = AsyncMock(
        return_value={
            "secure_url": "https://res.cloudinary.com/demo/image/upload/v1/dazzle_by_dua/products/ring_vec.webp",
            "public_id": "dazzle_by_dua/products/ring_vec",
            "format": "webp",
            "bytes": 2048,
            "width": 200,
            "height": 150,
            "created_at": "2026-12-03T18:00:00Z",
        }
    )

    with patch("app.routers.upload.upload_image_to_cloudinary", mock_cloud):
        res = client.post(
            "/api/upload/image",
            files={"file": ("ring_vec.svg", svg, "image/svg+xml")},
            data={"folder": "dazzle_by_dua/products"},
            headers=_auth_headers(),
        )

    assert res.status_code == 200, res.text
    body = res.json()
    assert body["success"] is True
    assert body["filename"].endswith(".webp")
    assert body["secure_url"].endswith(".webp")
    assert body["format"] == "webp"

    mock_cloud.assert_awaited_once()
    call_kwargs = mock_cloud.await_args.kwargs
    assert call_kwargs["filename"].endswith(".webp")
    uploaded_bytes = call_kwargs["file_content"]
    assert uploaded_bytes.startswith(b"RIFF") and uploaded_bytes[8:12] == b"WEBP"
    assert b"<svg" not in uploaded_bytes.lower()


def test_svg_rejects_xxe_and_billion_laughs():
    xxe_svg = (
        b'<?xml version="1.0"?>'
        b'<!DOCTYPE svg [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
        b'<svg xmlns="http://www.w3.org/2000/svg" width="100" height="100"><text>&xxe;</text></svg>'
    )
    r_xxe = client.post(
        "/api/upload/image",
        files={"file": ("xxe.svg", xxe_svg, "image/svg+xml")},
        headers=_auth_headers(),
    )
    assert r_xxe.status_code == 400
    assert "doctype" in r_xxe.json()["detail"].lower() or "xxe" in r_xxe.json()["detail"].lower()

    laughs_svg = (
        b'<!DOCTYPE lolz [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;&lol;">]>'
        b'<svg xmlns="http://www.w3.org/2000/svg"><text>&lol2;</text></svg>'
    )
    r_laughs = client.post(
        "/api/media/upload",
        files={"file": ("laughs.svg", laughs_svg, "image/svg+xml")},
        headers=_auth_headers(),
    )
    assert r_laughs.status_code == 400


def test_svg_rejects_scripts_event_handlers_foreignobject_iframe_and_unsafe_urls():
    malicious_payloads = [
        ("script.svg", b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'),
        ("onload.svg", b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"><rect width="10" height="10"/></svg>'),
        ("onclick.svg", b'<svg xmlns="http://www.w3.org/2000/svg"><circle cx="10" cy="10" r="5" onclick="fetch(\'https://evil.com\')"/></svg>'),
        ("foreign.svg", b'<svg xmlns="http://www.w3.org/2000/svg"><foreignObject width="100" height="100"><body xmlns="http://www.w3.org/1999/xhtml"><script>alert(1)</script></body></foreignObject></svg>'),
        ("iframe.svg", b'<svg xmlns="http://www.w3.org/2000/svg"><iframe src="https://evil.com"></iframe></svg>'),
        ("ext_use.svg", b'<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink"><use xlink:href="https://evil.com/payload.svg#x"/></svg>'),
        ("ext_image.svg", b'<svg xmlns="http://www.w3.org/2000/svg"><image href="https://evil.com/ssrf.png" width="10" height="10"/></svg>'),
        ("css_import.svg", b'<svg xmlns="http://www.w3.org/2000/svg"><style>@import url("https://evil.com/x.css");</style><rect width="10" height="10"/></svg>'),
        ("js_uri.svg", b'<svg xmlns="http://www.w3.org/2000/svg"><use href="javascript:alert(1)"/></svg>'),
        ("smil.svg", b'<svg xmlns="http://www.w3.org/2000/svg"><rect width="10" height="10"><animate attributeName="href" to="javascript:alert(1)"/></rect></svg>'),
    ]

    for fname, payload in malicious_payloads:
        res = client.post(
            "/api/upload/image",
            files={"file": (fname, payload, "image/svg+xml")},
            headers=_auth_headers(),
        )
        assert res.status_code == 400, f"Expected 400 rejection for {fname}, got {res.status_code}"
        assert "unsafe svg" in res.json()["detail"].lower()


def test_svg_rejects_malformed_and_spoofed_files():
    # Malformed XML
    r_bad = client.post(
        "/api/media/upload",
        files={"file": ("broken.svg", b"<svg><circle cx='10'", "image/svg+xml")},
        headers=_auth_headers(),
    )
    assert r_bad.status_code == 400
    assert "malformed svg" in r_bad.json()["detail"].lower()

    # Non-SVG executable claiming image/svg+xml
    r_exe = client.post(
        "/api/media/upload",
        files={"file": ("fake.svg", b"MZ\x90\x00\x03\x00\x00\x00", "image/svg+xml")},
        headers=_auth_headers(),
    )
    assert r_exe.status_code == 400

    # Raw SVG claiming to be JPEG must still fail magic-byte check
    r_spoof_jpg = client.post(
        "/api/media/upload",
        files={"file": ("fake.jpg", b'<svg xmlns="http://www.w3.org/2000/svg"><circle r="5"/></svg>', "image/jpeg")},
        headers=_auth_headers(),
    )
    assert r_spoof_jpg.status_code == 400


def test_svg_rejects_oversized_dimensions_complexity_and_file_size():
    # Exceeds 5000px dimension limit
    r_wide = client.post(
        "/api/media/upload",
        files={"file": ("wide.svg", b'<svg xmlns="http://www.w3.org/2000/svg" width="5001" height="100"><rect width="10" height="10"/></svg>', "image/svg+xml")},
        headers=_auth_headers(),
    )
    assert r_wide.status_code == 400
    assert "exceed maximum allowed limit" in r_wide.json()["detail"].lower()

    # Exceeds >5000 element complexity cap
    many_rects = b"".join(b'<rect x="1" y="1" width="2" height="2"/>' for _ in range(5005))
    r_complex = client.post(
        "/api/media/upload",
        files={"file": ("complex.svg", b'<svg xmlns="http://www.w3.org/2000/svg" width="50" height="50">' + many_rects + b'</svg>', "image/svg+xml")},
        headers=_auth_headers(),
    )
    assert r_complex.status_code == 400
    assert "complexity" in r_complex.json()["detail"].lower()

    # Cyclic <use> bomb
    cyclic_svg = (
        b'<svg xmlns="http://www.w3.org/2000/svg" width="50" height="50">'
        b'<defs><g id="a"><use href="#b"/></g><g id="b"><use href="#a"/></g></defs>'
        b'<use href="#a"/></svg>'
    )
    r_cycle = client.post(
        "/api/media/upload",
        files={"file": ("cycle.svg", cyclic_svg, "image/svg+xml")},
        headers=_auth_headers(),
    )
    assert r_cycle.status_code == 400
    assert "cyclic" in r_cycle.json()["detail"].lower()

    # >10 MB upload limit still triggers 413
    huge_svg = b'<svg xmlns="http://www.w3.org/2000/svg">' + (b" " * (10 * 1024 * 1024 + 50)) + b"</svg>"
    r_huge = client.post(
        "/api/media/upload",
        files={"file": ("huge.svg", huge_svg, "image/svg+xml")},
        headers=_auth_headers(),
    )
    assert r_huge.status_code == 413
    assert "10 mb" in r_huge.json()["detail"].lower()


def test_svg_rasterization_failure_returns_clean_400_error():
    valid_svg = b'<svg xmlns="http://www.w3.org/2000/svg" width="50" height="50"><rect width="50" height="50"/></svg>'
    with patch("app.svg_sanitizer.resvg_py.svg_to_bytes", side_effect=ValueError("internal parser panic")):
        res = client.post(
            "/api/upload/image",
            files={"file": ("fail.svg", valid_svg, "image/svg+xml")},
            headers=_auth_headers(),
        )
    assert res.status_code == 400
    assert "failed to rasterize svg" in res.json()["detail"].lower()
