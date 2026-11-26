# backend/prestart.py
import logging
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError
from app import database, models

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("emtedad_prestart")

def upgrade_certificate_users() -> None:
    """create_all never alters existing tables; bring certificate_users up to the issuance schema."""
    with database.engine.begin() as conn:
        serial_type = conn.execute(text(
            "SELECT data_type FROM information_schema.columns "
            "WHERE table_name = 'certificate_users' AND column_name = 'serial_number'"
        )).scalar()
        if serial_type == "integer":
            logger.info("Widening certificate_users.serial_number to BIGINT...")
            conn.execute(text("ALTER TABLE certificate_users ALTER COLUMN serial_number TYPE BIGINT"))
        conn.execute(text(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_certificate_users_user_certificate "
            "ON certificate_users (user_id, certificate_id)"
        ))
        # حذف جدول قدیمی تراکنش‌های دستی
        conn.execute(text("DROP TABLE IF EXISTS transactions CASCADE"))


def upgrade_wallet_balance() -> None:
    """Widen users.wallet_balance so large Bale top-ups cannot overflow INTEGER."""
    with database.engine.begin() as conn:
        balance_type = conn.execute(text(
            "SELECT data_type FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = 'users' AND column_name = 'wallet_balance'"
        )).scalar()
        if balance_type == "integer":
            logger.info("Widening users.wallet_balance to BIGINT...")
            conn.execute(text("ALTER TABLE users ALTER COLUMN wallet_balance TYPE BIGINT"))


def main() -> None:
    logger.info("Ensuring database tables exist...")
    try:
        models.Base.metadata.create_all(bind=database.engine)
    except ProgrammingError as e:
        if "already exists" in str(e):
            logger.warning("Ignored duplicate index creation error.")
        else:
            raise e
            
    upgrade_certificate_users()
    upgrade_wallet_balance()
    database.engine.dispose()
    logger.info("Database tables ready.")

if __name__ == "__main__":
    main()
