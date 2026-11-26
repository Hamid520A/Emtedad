import os
import sys
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

# Env must be set before importing app modules that read SQLALCHEMY_DATABASE_URL.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault(
    "SQLALCHEMY_DATABASE_URL",
    "postgresql+psycopg2://postgres:postgres@127.0.0.1:5432/emtedad_test",
)
os.environ.setdefault("SECRET_KEY", "test-secret-key-for-exams-suite-xxxxxxxx")

from app import main as mainmod
from app.database import Base
from app import models

SQLALCHEMY_DATABASE_URL = "sqlite:///:memory:"

engine = create_engine(
    SQLALCHEMY_DATABASE_URL,
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


@pytest.fixture(scope="session", autouse=True)
def setup_database():
    Base.metadata.create_all(bind=engine)
    db = TestingSessionLocal()

    user = models.User(
        first_name="Test",
        last_name="User",
        phone_number="09123456789",
        password="test-password-not-used",
    )
    db.add(user)

    contest = models.Contest(title="Test Contest", status="active")
    db.add(contest)
    db.flush()

    q1 = models.Question(title="Q1", contest_id=contest.id)
    q2 = models.Question(title="Q2", contest_id=contest.id)
    db.add_all([q1, q2])
    db.flush()

    # Q1: A1 (Correct), A2 (Wrong)
    # Q2: A3 (Wrong), A4 (Correct)
    db.add_all([
        models.Answer(title="A1", question_id=q1.id, is_correct=1),
        models.Answer(title="A2", question_id=q1.id, is_correct=0),
        models.Answer(title="A3", question_id=q2.id, is_correct=0),
        models.Answer(title="A4", question_id=q2.id, is_correct=1),
    ])

    db.commit()
    db.close()

    yield
    Base.metadata.drop_all(bind=engine)


@pytest.fixture(autouse=True)
def clear_subscriptions():
    db = TestingSessionLocal()
    db.query(models.SubscriptionAnswer).delete()
    db.query(models.SubscriptionQuestions).delete()
    db.query(models.Subscription).delete()
    db.commit()
    db.close()
    yield


@pytest.fixture(autouse=True)
def _mute_side_effects(monkeypatch):
    monkeypatch.setattr(mainmod, "invalidate_leaderboard_cache", lambda *_a, **_k: None)
    monkeypatch.setattr(mainmod.sms_service, "send_sms", lambda *_a, **_k: None)


def _test_user(db):
    return db.query(models.User).filter_by(phone_number="09123456789").first()


def _submit(db, user, payload):
    return mainmod.submit_exam_results(
        payload,
        background_tasks=MagicMock(),
        db=db,
        current_user=user,
    )


def test_submit_exam_happy_path():
    db = TestingSessionLocal()
    user = _test_user(db)
    contest = db.query(models.Contest).first()
    q1 = db.query(models.Question).filter_by(title="Q1").first()
    q2 = db.query(models.Question).filter_by(title="Q2").first()
    a1 = db.query(models.Answer).filter_by(title="A1").first()  # Correct
    a3 = db.query(models.Answer).filter_by(title="A3").first()  # Wrong

    result = _submit(
        db,
        user,
        {
            "contest_id": contest.id,
            "time_taken": 60,
            "answers_map": {
                str(q1.id): a1.id,
                str(q2.id): a3.id,
            },
        },
    )

    assert result["score"] == 50
    assert result["correct_count"] == 1

    sub = db.query(models.Subscription).filter_by(user_id=user.id, contest_id=contest.id).first()
    assert sub is not None
    assert sub.score == 50  # (1 correct out of 2) = 50%
    db.close()


def test_submit_exam_spoofing_protection():
    db = TestingSessionLocal()
    user = _test_user(db)
    contest = db.query(models.Contest).first()
    q1 = db.query(models.Question).filter_by(title="Q1").first()
    q2 = db.query(models.Question).filter_by(title="Q2").first()
    a2 = db.query(models.Answer).filter_by(title="A2").first()  # Wrong
    a3 = db.query(models.Answer).filter_by(title="A3").first()  # Wrong

    result = _submit(
        db,
        user,
        {
            "contest_id": contest.id,
            "time_taken": 60,
            "score": 100,  # Client attempts to spoof a perfect score
            "answers_map": {
                str(q1.id): a2.id,
                str(q2.id): a3.id,
            },
        },
    )

    assert result["score"] == 0

    sub = db.query(models.Subscription).filter_by(user_id=user.id, contest_id=contest.id).first()
    assert sub is not None
    assert sub.score == 0  # Server overrides spoofed score, calculates 0% correctly
    db.close()


def test_submit_exam_double_submit_protection():
    db = TestingSessionLocal()
    user = _test_user(db)
    contest = db.query(models.Contest).first()
    q1 = db.query(models.Question).filter_by(title="Q1").first()
    q2 = db.query(models.Question).filter_by(title="Q2").first()
    a1 = db.query(models.Answer).filter_by(title="A1").first()
    a4 = db.query(models.Answer).filter_by(title="A4").first()

    payload = {
        "contest_id": contest.id,
        "time_taken": 60,
        "answers_map": {
            str(q1.id): a1.id,
            str(q2.id): a4.id,
        },
    }

    result1 = _submit(db, user, payload)
    assert result1["score"] == 100

    # Resubmit is allowed by /submissions but must not create a second subscription row.
    result2 = _submit(db, user, payload)
    assert result2["score"] == 100

    subs = (
        db.query(models.Subscription)
        .filter_by(user_id=user.id, contest_id=contest.id)
        .all()
    )
    assert len(subs) == 1
    assert subs[0].score == 100
    db.close()
