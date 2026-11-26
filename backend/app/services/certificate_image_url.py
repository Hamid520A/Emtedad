"""SSRF-safe validation for certificate background/logo/signature image URLs."""
from __future__ import annotations

import ipaddress
import os
import socket
from typing import Optional, Set
from urllib.parse import urlparse

CERTIFICATE_IMAGE_MAX_BYTES = 10 * 1024 * 1024
CERTIFICATE_IMAGE_TIMEOUT = 5


class UnsafeCertificateImageURL(ValueError):
    """Raised when a certificate image URL is not safe to fetch or store."""


def backend_url() -> str:
    return os.getenv("BACKEND_URL", "http://127.0.0.1:8000").rstrip("/")


def backend_hostname() -> Optional[str]:
    host = urlparse(backend_url()).hostname
    return host.lower() if host else None


def allowed_certificate_image_hosts() -> Set[str]:
    hosts: Set[str] = set()
    bh = backend_hostname()
    if bh:
        hosts.add(bh)
    extra = os.getenv("ALLOWED_CERTIFICATE_IMAGE_HOSTS", "")
    for part in extra.split(","):
        h = part.strip().lower()
        if h:
            hosts.add(h)
    return hosts


def is_app_static_path(url_str: str) -> bool:
    """True for relative app paths that map under /static/ (disk-only, never HTTP)."""
    raw = (url_str or "").strip()
    if not raw or raw.startswith("//"):
        return False
    if raw.startswith("/"):
        return "/static/" in raw or raw.startswith("/static")
    parsed = urlparse(raw)
    return parsed.scheme in ("http", "https") and (
        "/static/" in (parsed.path or "") or (parsed.path or "").startswith("/static")
    )


def _is_blocked_ip(ip: ipaddress._BaseAddress) -> bool:
    return bool(
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def assert_safe_certificate_image_url(url_str: str) -> str:
    """Validate a certificate image URL for storage/fetch.

    Returns the normalized URL string (absolute http(s) or relative /static/... path).
    Raises UnsafeCertificateImageURL on rejection.
    """
    raw = (url_str or "").strip()
    if not raw:
        raise UnsafeCertificateImageURL("آدرس تصویر خالی است.")

    # Relative /static/... paths are loaded from disk only — never fetched over HTTP.
    if raw.startswith("/") and not raw.startswith("//"):
        if is_app_static_path(raw):
            if ".." in raw.split("/"):
                raise UnsafeCertificateImageURL("آدرس تصویر استاتیک نامعتبر است.")
            return raw
        # Non-static relative path → rewrite to BACKEND_URL for host checks.
        raw = f"{backend_url()}{raw}"

    parsed = urlparse(raw)
    scheme = (parsed.scheme or "").lower()
    if scheme == "file" or scheme not in ("http", "https"):
        raise UnsafeCertificateImageURL("فقط آدرس‌های http و https مجاز هستند.")

    host = (parsed.hostname or "").lower()
    if not host:
        raise UnsafeCertificateImageURL("میزبان آدرس تصویر مشخص نیست.")

    allowed = allowed_certificate_image_hosts()
    if host not in allowed:
        raise UnsafeCertificateImageURL("میزبان آدرس تصویر در فهرست مجاز نیست.")

    port = parsed.port or (443 if scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as e:
        raise UnsafeCertificateImageURL(f"رفع نام میزبان ناموفق بود: {e}") from e

    if not infos:
        raise UnsafeCertificateImageURL("رفع نام میزبان ناموفق بود.")

    allow_private = host == backend_hostname()
    for info in infos:
        ip_str = info[4][0]
        try:
            ip = ipaddress.ip_address(ip_str)
        except ValueError as e:
            raise UnsafeCertificateImageURL(f"آدرس IP نامعتبر: {ip_str}") from e
        if _is_blocked_ip(ip) and not allow_private:
            raise UnsafeCertificateImageURL(
                f"دسترسی به شبکه داخلی/خصوصی از طریق آدرس تصویر مجاز نیست ({ip})."
            )

    return raw
