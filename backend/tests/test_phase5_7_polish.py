"""Concise unit coverage for Phase 5–7 polish fixes (#7, #12, #17, #18, #19)."""
import os
import sys
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault(
    "SQLALCHEMY_DATABASE_URL",
    "postgresql+psycopg2://postgres:postgres@127.0.0.1:5432/emtedad_test",
)
os.environ.setdefault("SECRET_KEY", "test-secret-key-for-phase5-7-polish-tests-32")

from app import main as mainmod
from app.services import bale_direct


def test_apply_certificate_template_clear_bg_and_logo_with_empty_string():
    cert = SimpleNamespace(
        id=1,
        content="body",
        background_url="https://cdn.example.com/bg.png",
        logo_url="https://cdn.example.com/logo.png",
    )
    db = MagicMock()

    mainmod._apply_certificate_template(
        db,
        cert,
        {"certificate_bg_url": "", "certificate_logo_url": ""},
    )

    assert cert.background_url is None
    assert cert.logo_url is None


def test_send_invoice_returns_none_without_provider_token(monkeypatch):
    monkeypatch.delenv("BALE_PROVIDER_TOKEN", raising=False)
    monkeypatch.setenv("BALE_PROVIDER_TOKEN", "")

    called = []

    def boom_post(*args, **kwargs):
        called.append(True)
        raise AssertionError("_post must not run without provider token")

    monkeypatch.setattr(bale_direct, "_post", boom_post)
    assert bale_direct.send_invoice(1, "title", "desc", "a" * 32, 10000) is None
    assert called == []


def test_bale_init_returns_503_without_provider_token(monkeypatch):
    monkeypatch.setattr(mainmod.bale_direct, "provider_token_configured", lambda: False)

    with pytest.raises(HTTPException) as exc:
        mainmod.init_bale_payment(
            mainmod.BaleInitRequest(amount=50000),
            MagicMock(),
            MagicMock(),
        )

    assert exc.value.status_code == 503


def test_cors_headers_echo_allowed_origin_with_vary(monkeypatch):
    monkeypatch.setattr(
        mainmod,
        "ALLOWED_ORIGINS",
        ["https://app.example.com", "http://localhost:3000"],
    )
    request = MagicMock()
    request.headers.get = lambda key, default=None: (
        "https://app.example.com" if key == "origin" else default
    )

    headers = mainmod._cors_headers_for_request(request)

    assert headers["Access-Control-Allow-Origin"] == "https://app.example.com"
    assert headers["Vary"] == "Origin"


def test_cors_headers_do_not_reflect_untrusted_origin(monkeypatch):
    monkeypatch.setattr(mainmod, "ALLOWED_ORIGINS", ["https://app.example.com"])
    request = MagicMock()
    request.headers.get = lambda key, default=None: (
        "https://evil.example" if key == "origin" else default
    )

    headers = mainmod._cors_headers_for_request(request)

    assert headers["Access-Control-Allow-Origin"] == "https://app.example.com"
    assert "Vary" not in headers


@pytest.mark.parametrize(
    "cert,expected",
    [
        (None, False),
        (SimpleNamespace(deleted_at=None, is_active=None), False),
        (SimpleNamespace(deleted_at=None, is_active=0), False),
        (
            SimpleNamespace(
                deleted_at=datetime.now(timezone.utc),
                is_active=1,
            ),
            False,
        ),
        (SimpleNamespace(deleted_at=None, is_active=1), True),
    ],
)
def test_certificate_enabled_strict(cert, expected):
    assert mainmod._certificate_enabled(cert) is expected


def test_certificate_signers_ignores_soft_deleted_signers():
    active = SimpleNamespace(deleted_at=None, name="active")
    soft_deleted = SimpleNamespace(
        deleted_at=datetime.now(timezone.utc),
        name="deleted",
    )
    cert = SimpleNamespace(
        certificate_signers=[
            SimpleNamespace(id=1, deleted_at=None, signer=active),
            SimpleNamespace(id=2, deleted_at=None, signer=soft_deleted),
            SimpleNamespace(
                id=3,
                deleted_at=datetime.now(timezone.utc),
                signer=active,
            ),
        ]
    )

    assert mainmod._certificate_signers(cert) == [active]
