"""Regression: unpaid users must not burn certificate serials via /certificate/link."""
import inspect
import os
import sys
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault(
    "SQLALCHEMY_DATABASE_URL",
    "postgresql+psycopg2://postgres:postgres@127.0.0.1:5432/emtedad_test",
)
os.environ.setdefault("SECRET_KEY", "test-secret-key-for-certificate-link-tests-32")

from app import main as mainmod
from app import models


def test_create_my_certificate_link_unpaid_returns_402_without_issuing(monkeypatch):
    db = MagicMock()
    user = MagicMock()
    user.id = "user-1"
    contest_id = 42
    added = []
    db.add = lambda obj: added.append(obj)
    db.commit = MagicMock()

    monkeypatch.setattr(mainmod, "_get_certificate_purchase", lambda *a, **k: None)

    def boom_issue(*args, **kwargs):
        raise AssertionError("_issue_user_certificate must not run before purchase")

    monkeypatch.setattr(mainmod, "_issue_user_certificate", boom_issue)

    with pytest.raises(HTTPException) as exc:
        mainmod.create_my_certificate_link(contest_id, db, user)

    assert exc.value.status_code == 402
    assert added == []
    db.commit.assert_not_called()
    assert not any(isinstance(obj, models.CertificateUser) for obj in added)


def test_create_my_certificate_link_order_eligibility_purchase_issue(monkeypatch):
    """Paid but no prior issuance: purchase verification always precedes issue."""
    db = MagicMock()
    user = MagicMock()
    user.id = "user-1"
    contest_id = 7
    order = []

    monkeypatch.setattr(
        mainmod,
        "_get_certificate_purchase",
        lambda *a, **k: order.append("purchase") or MagicMock(),
    )
    monkeypatch.setattr(
        mainmod,
        "_get_active_issuance_for_contest",
        lambda *a, **k: order.append("issuance_lookup") or None,
    )
    monkeypatch.setattr(
        mainmod,
        "_issue_user_certificate",
        lambda *a, **k: order.append("issue") or (MagicMock(), MagicMock(), None),
    )
    monkeypatch.setattr(
        mainmod,
        "_certificate_download_payload",
        lambda user, contest_id: {"path": "/x", "expires_in": 900},
    )

    result = mainmod.create_my_certificate_link(contest_id, db, user)

    assert order == ["purchase", "issuance_lookup", "issue"]
    assert result["path"] == "/x"


def test_create_my_certificate_link_paid_active_issuance_skips_eligibility(monkeypatch):
    """Already purchased + active issuance succeeds even if eligibility would fail."""
    db = MagicMock()
    user = MagicMock()
    user.id = "user-1"
    contest_id = 7
    issuance = MagicMock(certificate_id=99)
    cert = MagicMock()
    order = []

    monkeypatch.setattr(
        mainmod,
        "_get_certificate_purchase",
        lambda *a, **k: order.append("purchase") or MagicMock(),
    )
    monkeypatch.setattr(
        mainmod,
        "_get_active_issuance_for_contest",
        lambda *a, **k: order.append("issuance") or issuance,
    )

    def boom_issue(*args, **kwargs):
        raise AssertionError("must not re-issue when an active issuance already exists")

    def boom_eligibility(*args, **kwargs):
        raise AssertionError("eligibility must not run for paid + active issuance")

    monkeypatch.setattr(mainmod, "_issue_user_certificate", boom_issue)
    monkeypatch.setattr(mainmod, "_certificate_eligibility", boom_eligibility)
    db.query.return_value.filter.return_value.first.return_value = cert
    monkeypatch.setattr(
        mainmod,
        "_certificate_download_payload",
        lambda *a, **k: {"path": "/ok", "expires_in": 900},
    )

    result = mainmod.create_my_certificate_link(contest_id, db, user)

    assert order == ["purchase", "issuance"]
    assert result["path"] == "/ok"


def test_download_checks_purchase_before_issue():
    """download_my_certificate delegates to _resolve_purchased_certificate before render."""
    download_src = inspect.getsource(mainmod.download_my_certificate)
    resolve_idx = download_src.find("_resolve_purchased_certificate")
    render_idx = download_src.find("_build_certificate_render_data")
    assert resolve_idx != -1 and render_idx != -1
    assert resolve_idx < render_idx

    resolve_src = inspect.getsource(mainmod._resolve_purchased_certificate)
    purchase_idx = resolve_src.find("_get_certificate_purchase")
    issue_idx = resolve_src.find("_issue_user_certificate")
    assert purchase_idx != -1 and issue_idx != -1
    assert purchase_idx < issue_idx
