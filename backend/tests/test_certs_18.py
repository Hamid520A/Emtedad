"""Idempotent bulk setup + issuance for contest 8 (مرحله هجدهم).

Safe to re-run: updates certificate template and both signers in place and only
inserts missing CertificateUser rows. Contest has no certificate_type DB column —
activation is Certificate.is_active=1 (which drives has_certificate in profile).

Uses the same PostgreSQL advisory lock as the live API
(`certificate:issue:<contest_id>`) so bulk runs cannot race serial allocation.
"""
from sqlalchemy import func, text
from sqlalchemy.exc import IntegrityError

from app.database import SessionLocal
from app.models import (
    Contest,
    Subscription,
    Certificate,
    CertificateLevel,
    CertificateUser,
    Signer,
    CertificateSigners,
)
import jdatetime

TARGET_CONTEST_ID = 8
MIN_SCORE = 70
# None = use the generated white + metallic gold ornamental plate.
BACKGROUND_URL = None

SIGNERS = [
    {
        "name": "محمد مهدی مهدی یار",
        "title": "موسسه فرهنگی هنری سپهر اندیشه تمدن",
        "sign_url": "/static/uploads/sign_mahdyar_stamped.png",
    },
    {
        "name": "داود فراهانی",
        "title": "کانون فرهنگی تبلیغی امتداد امام",
        "sign_url": "/static/uploads/sign_farahani_stamped.png",
    },
]

CERTIFICATE_SERIAL_SUFFIX_MIN = 100000
CERTIFICATE_SERIAL_SUFFIX_SPAN = 900000  # 100000..999999
CERTIFICATE_SERIAL_MULT = 274517         # coprime with 900000 → full bijection
CERTIFICATE_SERIAL_OFFSET = 373823
CERTIFICATE_SERIAL_CONTEST_SALT = 19489

CERTIFICATE_CONTENT = (
    "بسمه تعالی\n\n"
    "اکنون فرصت تازه‌ای برای معرفی عملی و تحقق بخشیدن به مکتب خمینی کبیر و خامنه‌ای عزیز - شهید به عنوان رهبران مظلوم اما مقتدر و البته پیروز انقلاب اسلامی - در سراسر جهان فراهم شده است.\n\n"
    "این نقش مهم بر عهده آحاد ملت، خصوصاً جوانان، نخبگان و اهالی فکر و اندیشه و هنر است.\n"
    "امام سید مجتبی حسینی خامنه‌ای\n\n"
    "گواهی پایان دوره علمی معارف\n"
    "^^جناب آقای / سرکار خانم:^^ {{name}} (کد ملی: {{national_id}})\n\n"
    "بدین‌وسیله گواهی می‌شود حضرت‌عالی با حضور فعال و مشارکت مؤثر در مرحله هجدهم دوره معارفی «امتداد امام» با عنوان «امت مبعوث» را با موفقیت به پایان رسانده و با احراز شرایط علمی دوره با رتبه **«{{rank}}»** شایستگی و اهتمام خود را در مسیر شناخت، تحلیل و تعمیق معارف و اندیشه‌های ولی فقیه به اثبات رسانده‌اید.\n"
    "امید است در نصرت ولی، برای تحقق اسلام ناب و ظهور حضرت حجت ^^(عجل الله تعالی فرجه)^^ مؤثر باشید."
)


def generate_serial_number(contest_id: int, sequence: int) -> int:
    year = jdatetime.date.today().year
    scrambled = CERTIFICATE_SERIAL_SUFFIX_MIN + (
        (sequence * CERTIFICATE_SERIAL_MULT + CERTIFICATE_SERIAL_OFFSET + contest_id * CERTIFICATE_SERIAL_CONTEST_SALT)
        % CERTIFICATE_SERIAL_SUFFIX_SPAN
    )
    return int(f"{year}{contest_id}{scrambled:06d}")


def _next_available_serial(contest_id: int, start_seq: int, used_serials: set) -> tuple[int, int]:
    seq = start_seq
    for _ in range(CERTIFICATE_SERIAL_SUFFIX_SPAN):
        candidate = generate_serial_number(contest_id, seq)
        if candidate not in used_serials:
            return candidate, seq + 1
        seq += 1
    raise RuntimeError(f"Certificate serial space exhausted for contest {contest_id}")


def setup_and_issue_certs():
    db = SessionLocal()
    success_count = 0
    skipped_race = 0
    try:
        contest = db.query(Contest).filter(
            Contest.id == TARGET_CONTEST_ID,
            Contest.deleted_at.is_(None),
        ).first()
        if not contest:
            print(f"Error: Contest with ID {TARGET_CONTEST_ID} not found!")
            return

        # 1) Certificate template (create or update). No Contest.certificate_type column.
        cert = db.query(Certificate).filter(
            Certificate.contest_id == TARGET_CONTEST_ID,
            Certificate.deleted_at.is_(None),
        ).order_by(Certificate.id).first()

        if not cert:
            cert = Certificate(
                title="گواهی پایان‌دوره مسابقه هجدهم",
                content=CERTIFICATE_CONTENT,
                contest_id=TARGET_CONTEST_ID,
                background_url=BACKGROUND_URL or None,
                is_active=1,
            )
            db.add(cert)
            db.flush()
        else:
            cert.title = "گواهی پایان‌دوره مسابقه هجدهم"
            cert.content = CERTIFICATE_CONTENT
            cert.background_url = BACKGROUND_URL or None
            cert.is_active = 1
            cert.deleted_at = None
            db.flush()

        # 2) Pass-level row (kept for admin/analytics; download eligibility uses score >= 70).
        level = db.query(CertificateLevel).filter(
            CertificateLevel.certificate_id == cert.id,
            CertificateLevel.deleted_at.is_(None),
        ).first()
        if not level:
            level = CertificateLevel(
                certificate_id=cert.id,
                min_score=MIN_SCORE,
                max_score=100,
                is_active=1,
            )
            db.add(level)
            db.flush()
            cert.level_id = level.id
        else:
            level.min_score = MIN_SCORE
            level.max_score = 100
            level.is_active = 1
            db.flush()

        # 3) Upsert all configured signers and replace this certificate's signer links in order.
        db.query(CertificateSigners).filter(
            CertificateSigners.certificate_id == cert.id
        ).delete(synchronize_session=False)

        for spec in SIGNERS:
            signer = (
                db.query(Signer)
                .filter(Signer.sign_url == spec["sign_url"], Signer.deleted_at.is_(None))
                .order_by(Signer.id)
                .first()
            )
            if not signer:
                signer = Signer(
                    name=spec["name"],
                    title=spec["title"],
                    sign_url=spec["sign_url"],
                )
                db.add(signer)
                db.flush()
            else:
                signer.name = spec["name"]
                signer.title = spec["title"]
                signer.sign_url = spec["sign_url"]
                db.flush()

            db.add(CertificateSigners(certificate_id=cert.id, signer_id=signer.id))
        db.flush()

        # Hold the same xact advisory lock the live API uses before allocating serials.
        db.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
            {"key": f"certificate:issue:{TARGET_CONTEST_ID}"},
        )

        # 4) Issue for eligible participants who don't already have a row.
        eligible_subs = db.query(Subscription).filter(
            Subscription.contest_id == TARGET_CONTEST_ID,
            Subscription.score >= MIN_SCORE,
            Subscription.deleted_at.is_(None),
        ).all()

        existing_users = {
            row.user_id
            for row in db.query(CertificateUser.user_id).filter(
                CertificateUser.certificate_id == cert.id
            ).all()
        }

        used_serials = {
            row.serial_number
            for row in db.query(CertificateUser.serial_number).all()
            if row.serial_number is not None
        }

        issued_count = (
            db.query(func.count(CertificateUser.id))
            .join(Certificate, Certificate.id == CertificateUser.certificate_id)
            .filter(Certificate.contest_id == TARGET_CONTEST_ID)
            .scalar()
        ) or 0
        current_seq = int(issued_count) + 1

        for sub in eligible_subs:
            if sub.user_id in existing_users:
                continue

            serial_number, current_seq = _next_available_serial(
                TARGET_CONTEST_ID, current_seq, used_serials
            )
            try:
                with db.begin_nested():
                    db.add(
                        CertificateUser(
                            serial_number=serial_number,
                            certificate_id=cert.id,
                            user_id=sub.user_id,
                            is_viewed=0,
                            is_active=1,
                        )
                    )
                    db.flush()
            except IntegrityError:
                existing_users.add(sub.user_id)
                used_serials.add(serial_number)
                skipped_race += 1
                continue

            existing_users.add(sub.user_id)
            used_serials.add(serial_number)
            success_count += 1

        db.commit()
        print(
            f"Success! Contest {TARGET_CONTEST_ID}: template & {len(SIGNERS)} signer(s) synced; "
            f"issued {success_count} new certificate(s)"
            + (f", skipped {skipped_race} race(s)" if skipped_race else "")
            + f". Eligible total={len(eligible_subs)}, "
            f"already had={len(eligible_subs) - success_count}."
        )

    except Exception as e:
        db.rollback()
        print(f"Error: {e}")
        raise
    finally:
        db.close()


if __name__ == "__main__":
    setup_and_issue_certs()