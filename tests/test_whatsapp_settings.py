import asyncio
from unittest.mock import patch

import pytest
from starlette.testclient import TestClient

from app.database import get_database, init_db
from app.main import app
from app.routers.settings import normalize_whatsapp_number
from tests.conftest import TEST_ADMIN_PASSWORD, TEST_ADMIN_USERNAME


client = TestClient(app)


@pytest.fixture(autouse=True)
def reset_settings_db():
    asyncio.run(init_db())
    client.cookies.clear()

    async def _clean():
        db = get_database()
        await db.settings.delete_many({})
        await db.admin_login_attempts.delete_many({})
        await db.rate_limits.delete_many({})

    asyncio.run(_clean())
    yield
    client.cookies.clear()


def test_normalize_whatsapp_number_handles_indian_and_intl_formats():
    assert normalize_whatsapp_number("+91 63091 39498") == "916309139498"
    assert normalize_whatsapp_number("https://wa.me/916309139498?text=hi") == "916309139498"
    assert normalize_whatsapp_number("6309139498") == "916309139498"
    assert normalize_whatsapp_number("063091-39498") == "916309139498"
    assert normalize_whatsapp_number("(91) 63091 39498") == "916309139498"


def test_public_settings_exposes_default_business_whatsapp_number_without_secrets():
    res = client.get("/api/settings")
    assert res.status_code == 200
    body = res.json()
    assert body["whatsappNumber"] == "916309139498"
    assert body["social"]["whatsapp"] == "https://wa.me/916309139498"
    assert "SECRET_KEY" not in body
    assert "RAZORPAY_KEY_SECRET" not in body


def test_public_settings_replaces_legacy_placeholder_and_respects_admin_update():
    async def _seed_legacy_placeholder():
        db = get_database()
        await db.settings.update_one(
            {"key": "main"},
            {
                "$set": {
                    "key": "main",
                    "data": {
                        "siteName": "Dazzle by Dua",
                        "tagline": "Fine Jewellery",
                        "email": "contact@dazzlebydua.com",
                        "phone": "+91 98765 43210",
                        "address": "Mumbai",
                        "currency": "₹",
                        "freeShippingThreshold": 2500,
                        "social": {"whatsapp": "https://wa.me/919876543210"},
                    },
                }
            },
            upsert=True,
        )

    asyncio.run(_seed_legacy_placeholder())
    res_legacy = client.get("/api/settings")
    assert res_legacy.status_code == 200
    assert res_legacy.json()["whatsappNumber"] == "916309139498"

    # Admin updates business WhatsApp to a custom number
    login = client.post(
        "/api/auth/login",
        json={"username": TEST_ADMIN_USERNAME, "password": TEST_ADMIN_PASSWORD},
        headers={"X-Auth-Mode": "cookie"},
    )
    assert login.status_code == 200
    csrf_tok = login.json()["csrf_token"]

    put_res = client.put(
        "/api/settings",
        json={
            "siteName": "Dazzle by Dua",
            "tagline": "Fine Jewellery",
            "email": "contact@dazzlebydua.com",
            "phone": "+91 77777 88888",
            "address": "Mumbai",
            "currency": "₹",
            "freeShippingThreshold": 2500,
            "social": {"whatsapp": "https://wa.me/917777788888"},
        },
        headers={"Origin": "https://dazzlebydua.com", "X-CSRF-Token": csrf_tok},
    )
    assert put_res.status_code == 200
    assert put_res.json()["whatsappNumber"] == "917777788888"

    res_updated = client.get("/api/settings")
    assert res_updated.status_code == 200
    assert res_updated.json()["whatsappNumber"] == "917777788888"


def test_whatsapp_env_var_override():
    with patch("app.routers.settings.WHATSAPP_BUSINESS_NUMBER", "+91 (91234)-56789"):
        res = client.get("/api/settings")
        assert res.status_code == 200
        assert res.json()["whatsappNumber"] == "919123456789"
