"""SSRF guards for certificate image URL loading/validation."""
import os
import sys
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Use a public-looking BACKEND_URL so 127.0.0.1 is NOT allowlisted by default.
os.environ["BACKEND_URL"] = "https://api.example.com"
os.environ.pop("ALLOWED_CERTIFICATE_IMAGE_HOSTS", None)
os.environ.setdefault("SECRET_KEY", "test-secret-key-for-certificate-ssrf-tests-32")
os.environ.setdefault(
    "SQLALCHEMY_DATABASE_URL",
    "postgresql+psycopg2://postgres:postgres@127.0.0.1:5432/emtedad_test",
)

from app.services.certificate_image_url import (
    UnsafeCertificateImageURL,
    assert_safe_certificate_image_url,
)
from app.main import safe_load_image


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8000/static/uploads/x.png",
        "http://169.254.169.254/latest/meta-data/",
        "http://redis:6379",
        "file:///etc/passwd",
    ],
)
def test_assert_safe_rejects_ssrf_targets(url):
    with pytest.raises(UnsafeCertificateImageURL):
        assert_safe_certificate_image_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8000/static/uploads/x.png",
        "http://169.254.169.254/latest/meta-data/",
        "http://redis:6379",
        "file:///etc/passwd",
    ],
)
def test_safe_load_image_rejects_ssrf_targets(url):
    """safe_load_image must never call requests.get for these URLs."""
    with patch("app.main.requests.get") as mock_get:
        result = safe_load_image(url)
        assert result is None
        mock_get.assert_not_called()


def test_assert_safe_allows_backend_host_public_resolution(monkeypatch):
    import socket
    import ipaddress

    # Simulate api.example.com resolving to a public IP.
    public_ip = "93.184.216.34"

    def fake_getaddrinfo(host, port, *a, **k):
        assert host == "api.example.com"
        return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", (public_ip, port))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    out = assert_safe_certificate_image_url("https://api.example.com/static/uploads/a.png")
    assert out.startswith("https://api.example.com/")


def test_assert_safe_allows_relative_static_path():
    assert assert_safe_certificate_image_url("/static/uploads/sign.png") == "/static/uploads/sign.png"


def test_assert_safe_rejects_extra_allowlisted_host_resolving_private(monkeypatch):
    import socket

    os.environ["ALLOWED_CERTIFICATE_IMAGE_HOSTS"] = "cdn.internal"
    try:
        def fake_getaddrinfo(host, port, *a, **k):
            return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("10.0.0.5", port))]

        monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
        with pytest.raises(UnsafeCertificateImageURL):
            assert_safe_certificate_image_url("https://cdn.internal/img.png")
    finally:
        os.environ.pop("ALLOWED_CERTIFICATE_IMAGE_HOSTS", None)
