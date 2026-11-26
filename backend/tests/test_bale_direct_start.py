"""Unit tests: empty /start must never attach another user's pending invoice."""
import os
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault(
    "SQLALCHEMY_DATABASE_URL",
    "postgresql+psycopg2://postgres:postgres@127.0.0.1:5432/emtedad_test",
)
os.environ.setdefault("SECRET_KEY", "test-secret-key-for-bale-start-unit-tests-32")

from app.services import bale_direct


PAYLOAD_A = "a" * 32
PAYLOAD_B = "b" * 32


def _pending_row(payload_id: str, amount_irt: int = 50000):
    return SimpleNamespace(
        payload_id=payload_id,
        amount_irt=amount_irt,
        status=bale_direct.models.BaleDirectPaymentStatus.pending.value,
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )


@pytest.fixture
def fake_db(monkeypatch):
    db = MagicMock()
    db.rollback = MagicMock()
    db.close = MagicMock()
    monkeypatch.setattr(bale_direct.database, "SessionLocal", lambda: db)
    return db


@pytest.fixture
def capture_outbound(monkeypatch):
    messages = []
    invoices = []

    monkeypatch.setattr(
        bale_direct,
        "send_message",
        lambda chat_id, text: messages.append({"chat_id": chat_id, "text": text}) or {"ok": True},
    )
    monkeypatch.setattr(
        bale_direct,
        "send_invoice",
        lambda chat_id, title, description, payload_id, amount_irr: (
            invoices.append(
                {
                    "chat_id": chat_id,
                    "title": title,
                    "description": description,
                    "payload_id": payload_id,
                    "amount_irr": amount_irr,
                }
            )
            or {"ok": True}
        ),
    )
    return messages, invoices


def test_extract_payload_id_from_text():
    assert bale_direct.extract_payload_id_from_text("/start") == (None, True)
    assert bale_direct.extract_payload_id_from_text("/start ") == (None, True)
    assert bale_direct.extract_payload_id_from_text(f"/start {PAYLOAD_A}") == (PAYLOAD_A, False)
    dashed = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    assert bale_direct.extract_payload_id_from_text(f"/start {dashed}") == (PAYLOAD_A, False)
    assert bale_direct.extract_payload_id_from_text(PAYLOAD_A) == (PAYLOAD_A, False)
    assert bale_direct.extract_payload_id_from_text("/start not-a-payload") == (None, True)
    assert bale_direct.extract_payload_id_from_text("hello") == (None, False)


def test_empty_start_never_returns_other_users_pending(fake_db, capture_outbound, monkeypatch):
    """Regression for critical mis-routing: empty /start must not query/global-attach invoices."""
    messages, invoices = capture_outbound
    other_users_invoice = _pending_row(PAYLOAD_B)

    def boom_get_by_payload(db, payload_id):
        raise AssertionError(f"empty /start must not look up payload_id={payload_id!r}")

    monkeypatch.setattr(bale_direct, "get_by_payload", boom_get_by_payload)

    # If the old global fallback reappears, any DB query for pending would be unsafe.
    fake_db.query.side_effect = AssertionError("empty /start must not query BaleDirectPayment globally")

    bale_direct.process_update_dict(
        {"message": {"chat": {"id": 111}, "text": "/start"}}
    )

    assert invoices == []
    assert len(messages) == 1
    assert messages[0]["chat_id"] == 111
    assert "شناسه فاکتور" in messages[0]["text"]
    assert other_users_invoice.payload_id not in messages[0]["text"]


def test_start_with_payload_sends_that_invoice(fake_db, capture_outbound, monkeypatch):
    messages, invoices = capture_outbound
    row = _pending_row(PAYLOAD_A)

    def fake_get(db, payload_id):
        assert payload_id == PAYLOAD_A
        return row

    monkeypatch.setattr(bale_direct, "get_by_payload", fake_get)
    monkeypatch.setattr(bale_direct, "is_expired", lambda r, now=None: False)

    bale_direct.process_update_dict(
        {"message": {"chat": {"id": 222}, "text": f"/start {PAYLOAD_A}"}}
    )

    assert len(invoices) == 1
    assert invoices[0]["chat_id"] == 222
    assert invoices[0]["payload_id"] == PAYLOAD_A
    assert messages == []


def test_plain_payload_text_sends_invoice(fake_db, capture_outbound, monkeypatch):
    messages, invoices = capture_outbound
    row = _pending_row(PAYLOAD_A)

    monkeypatch.setattr(bale_direct, "get_by_payload", lambda db, payload_id: row if payload_id == PAYLOAD_A else None)
    monkeypatch.setattr(bale_direct, "is_expired", lambda r, now=None: False)

    bale_direct.process_update_dict(
        {"message": {"chat": {"id": 333}, "text": PAYLOAD_A}}
    )

    assert len(invoices) == 1
    assert invoices[0]["payload_id"] == PAYLOAD_A
    assert invoices[0]["chat_id"] == 333
    assert messages == []


def test_plain_payload_does_not_send_unrelated_pending(fake_db, capture_outbound, monkeypatch):
    messages, invoices = capture_outbound
    other = _pending_row(PAYLOAD_B)

    monkeypatch.setattr(
        bale_direct,
        "get_by_payload",
        lambda db, payload_id: other if payload_id == PAYLOAD_B else None,
    )

    bale_direct.process_update_dict(
        {"message": {"chat": {"id": 444}, "text": PAYLOAD_A}}
    )

    assert invoices == []
    assert len(messages) == 1
    assert "یافت نشد" in messages[0]["text"]
