"""Idempotent bulk setup + issuance for contest 17 (مرحله هجدهم).

Safe to re-run: updates certificate template/signer in place and only inserts
missing CertificateUser rows. Contest has no certificate_type DB column —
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

TARGET_CONTEST_ID = 23
MIN_SCORE = 70
# Empty = use the generated blank ornamental plate (do NOT point at a previously
# rendered certificate PNG — those bake old text into the "background").
BACKGROUND_URL = None
SIGN_URL = "/static/uploads/sign.png"
SIGNER_NAME = "محمد مهدی مهدیار"
SIGNER_TITLE = "موسسه فرهنگی هنری سپهر اندیشه تمدن\nکانون فرهنگی تبلیغی امتداد امام"

CERTIFICATE_SERIAL_SEQ_DIGITS = 6
CERTIFICATE_SERIAL_SEQ_MOD = 10 ** CERTIFICATE_SERIAL_SEQ_DIGITS

CERTIFICATE_CONTENT = (
    "بسمه تعالی\n"
    "«اکنون فرصت تازه‌ای برای معرفی عملی و تحقق بخشیدن به مکتب خمینی کبیر و خامنه‌ای عزیز - شهید به عنوان رهبران مظلوم اما مقتدر و البته پیروز انقلاب اسلامی - در سراسر جهان فراهم شده است. این نقش مهم بر عهده آحاد ملت، خصوصاً جوانان، نخبگان و اهالی فکر و اندیشه و هنر است تا بر اساس همین مکتب، با اعتماد به وعده‌های خداوند، در سایه توجهات سرورمان عجل‌الله‌تعالی‌فرجه‌الشریف و در مسیر اسلام ناب - یعنی خط نورانی ترسیم‌شده در دوران دویست‌وپنجاه‌ساله حضور صاحبان عصمت و ولایت کبری صلوات‌الله‌وسلامه‌علیهم‌اجمعین - آینده درخشان ایران عزیز را بسازند.»\n"
    "سید مجتبی خامنه‌ای\n\n"
    "گواهی پایان دوره علمی و معارفی\n"
    "جناب آقای / سرکار خانم: {{name}} (کد ملی: {{national_id}})\n\n"
    "بدین‌وسیله گواهی می‌شود جناب‌عالی با حضور فعال و مشارکت مؤثر در دوره معارفی «امتداد امام»، مرحله هجدهم با عنوان «امت مبعوث»، با موفقیت به پایان رسانده و با احراز شرایط علمی دوره با رتبه «{{rank}}»، شایستگی و اهتمام خود را در مسیر شناخت، تحلیل و تعمیق معارف و اندیشه‌های ولایت فقیه به اثبات رسانده‌اید."
)


def generate_serial_number(contest_id: int, sequence: int) -> int:
    year = str(jdatetime.date.today().year)
    return int(f"{year}{contest_id:04d}{sequence:0{CERTIFICATE_SERIAL_SEQ_DIGITS}d}")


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

        # 3) Signer — Signer has no is_active column; soft-delete via deleted_at only.
        signer = (
            db.query(Signer)
            .filter(Signer.sign_url == SIGN_URL, Signer.deleted_at.is_(None))
            .order_by(Signer.id)
            .first()
        )
        if not signer:
            signer = Signer(name=SIGNER_NAME, title=SIGNER_TITLE, sign_url=SIGN_URL)
            db.add(signer)
            db.flush()
        else:
            signer.name = SIGNER_NAME
            signer.title = SIGNER_TITLE
            signer.sign_url = SIGN_URL
            db.flush()

        # Replace this certificate's signer links with exactly this one signer.
        db.query(CertificateSigners).filter(
            CertificateSigners.certificate_id == cert.id
        ).delete(synchronize_session=False)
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

        existing = {
            row.user_id
            for row in db.query(CertificateUser.user_id).filter(
                CertificateUser.certificate_id == cert.id
            ).all()
        }

        # Match live API: sequence is max across all certificates for this contest.
        last_seq = (
            db.query(func.max(CertificateUser.serial_number % CERTIFICATE_SERIAL_SEQ_MOD))
            .join(Certificate, Certificate.id == CertificateUser.certificate_id)
            .filter(Certificate.contest_id == TARGET_CONTEST_ID)
            .scalar()
        ) or 0
        current_seq = int(last_seq) + 1

        for sub in eligible_subs:
            if sub.user_id in existing:
                continue
            if current_seq >= CERTIFICATE_SERIAL_SEQ_MOD:
                raise RuntimeError(
                    f"Certificate serial sequence exhausted for contest {TARGET_CONTEST_ID}"
                )
            try:
                with db.begin_nested():
                    db.add(
                        CertificateUser(
                            serial_number=generate_serial_number(TARGET_CONTEST_ID, current_seq),
                            certificate_id=cert.id,
                            user_id=sub.user_id,
                            is_viewed=0,
                            is_active=1,
                        )
                    )
                    db.flush()
            except IntegrityError:
                # Another issuer (API) won unique (user, certificate) or serial — skip & resync seq.
                existing.add(sub.user_id)
                last_seq = (
                    db.query(func.max(CertificateUser.serial_number % CERTIFICATE_SERIAL_SEQ_MOD))
                    .join(Certificate, Certificate.id == CertificateUser.certificate_id)
                    .filter(Certificate.contest_id == TARGET_CONTEST_ID)
                    .scalar()
                ) or 0
                current_seq = int(last_seq) + 1
                skipped_race += 1
                continue
            existing.add(sub.user_id)
            current_seq += 1
            success_count += 1

        db.commit()
        print(
            f"Success! Contest {TARGET_CONTEST_ID}: template/signer synced; "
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
