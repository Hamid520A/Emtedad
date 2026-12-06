# =====================================================================
# بخش اول فایل main.py: ایمپورت‌ها، کانفیگ‌ها و موتورهای گرافیکی پروژه
# =====================================================================
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.security import OAuth2PasswordRequestForm
from fastapi.encoders import jsonable_encoder
from fastapi import FastAPI, Depends, HTTPException, status, UploadFile, File, Request, BackgroundTasks, Query
from sqlalchemy.orm import Session, joinedload, contains_eager, aliased
from sqlalchemy import func, text, desc, asc, insert, case, update, extract, or_
from sqlalchemy.exc import IntegrityError
from typing import List, Optional, Dict, Any
from . import schemas, models, auth, database
import asyncio, shutil, os, random, redis, json, io, requests, traceback, uuid, re, logging, contextvars, jdatetime, ipaddress, secrets, mimetypes, hashlib, qrcode
from fastapi.concurrency import run_in_threadpool
from app.services.sms_service import sms_service
from app.services.wallet_code import generate_unique_wallet_code
from app.services import bale_direct
from app.services.certificate_image_url import (
    CERTIFICATE_IMAGE_MAX_BYTES,
    CERTIFICATE_IMAGE_TIMEOUT,
    UnsafeCertificateImageURL,
    assert_safe_certificate_image_url,
)
from pydantic import BaseModel, Field, field_validator, ValidationError
from datetime import datetime, timedelta, date, time, timezone
from PIL import Image, ImageDraw, ImageFont, features as pil_features
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlparse, unquote
from fastapi.responses import JSONResponse, StreamingResponse, Response, FileResponse
from jose import JWTError, jwt
from prometheus_fastapi_instrumentator import Instrumentator, metrics
from prometheus_client import Gauge
from contextlib import asynccontextmanager
from uuid import UUID

@asynccontextmanager
async def lifespan(app: FastAPI):
    # این لاگر در خطوط پایین‌تر فایل ساخته می‌شود و هنگام استارت در دسترس است
    global r_async
    logger.info("Application is warming up...")
    r_async = redis.asyncio.Redis(
        host=RATELIMIT_REDIS_HOST,
        port=RATELIMIT_REDIS_PORT,
        db=RATELIMIT_REDIS_DB,
        decode_responses=True,
        socket_timeout=5,
    )
    bale_task = asyncio.create_task(_bale_background_worker())
    yield
    bale_task.cancel()
    logger.info("Initiating graceful shutdown...")
    try:
        r.close()
        logger.info("Closed RateLimiter Redis connection.")
    except Exception as e:
        logger.error(f"Error closing RateLimiter Redis: {e}")

    try:
        if r_async is not None:
            await r_async.aclose()
            logger.info("Closed async RateLimiter Redis connection.")
    except Exception as e:
        logger.error(f"Error closing async RateLimiter Redis: {e}")
        
    try:
        r_eitaa.close()
        logger.info("Closed Eitaa Session Redis connection.")
    except Exception as e:
        logger.error(f"Error closing Eitaa Session Redis: {e}")
        
    try:
        database.engine.dispose()
        logger.info("Disposed SQLAlchemy engine.")
    except Exception as e:
        logger.error(f"Error disposing SQLAlchemy engine: {e}")

async def _bale_background_worker():
    """ورکر پس‌زمینه مجهز به Offset مشترک در Redis برای جلوگیری از تکرار پیام‌ها"""
    worker_id = uuid.uuid4().hex
    webhook_cleared = False
    last_sweep = 0.0

    # کمی صبر برای بالا آمدن کامل ورکرها
    await asyncio.sleep(2)

    while True:
        try:
            if r_async is None:
                await asyncio.sleep(2)
                continue

            # قفل ۶۰ ثانیه‌ای در Redis تا فقط یک ورکر در کل سیستم Polling انجام دهد
            locked = await r_async.set("bale:poller:lock", worker_id, nx=True, ex=60)
            if not locked:
                current_holder = await r_async.get("bale:poller:lock")
                if current_holder != worker_id:
                    await asyncio.sleep(5)
                    continue
                await r_async.expire("bale:poller:lock", 60)

            # ۱. منقضی کردن فاکتورهای قدیمی هر ۳۰ ثانیه
            now_ts = asyncio.get_running_loop().time()
            if now_ts - last_sweep >= 30:
                last_sweep = now_ts
                def _sweep():
                    with database.SessionLocal() as db:
                        bale_direct.expire_overdue(db)
                await run_in_threadpool(_sweep)

            # ۲. دریافت آپدیت‌ها در حالت لوکال با ذخیره offset در Redis
            if bale_direct.use_polling() and os.getenv("BALE_BOT_TOKEN"):
                if not webhook_cleared:
                    await run_in_threadpool(bale_direct.delete_webhook)
                    webhook_cleared = True
                    logger.info("Bale Poller active (Single Worker Locked)")

                raw_offset = await r_async.get("bale:poller:offset")
                offset = int(raw_offset) if raw_offset and str(raw_offset).isdigit() else 0

                updates = await run_in_threadpool(bale_direct.get_updates, offset, 5)
                for upd in updates:
                    if not isinstance(upd, dict):
                        continue
                    uid = upd.get("update_id")
                    try:
                        # Process first — only advance offset after success so a crash
                        # does not permanently drop a paid successful_payment update.
                        await run_in_threadpool(bale_direct.process_update_dict, upd)
                    except Exception as e:
                        logger.error(
                            f"Bale poller failed on update_id={uid}; "
                            f"offset NOT advanced (will retry): {e}"
                        )
                        await asyncio.sleep(3)
                        break
                    if isinstance(uid, int):
                        next_offset = uid + 1
                        await r_async.set("bale:poller:offset", str(next_offset))
                        offset = next_offset

                if not updates:
                    await asyncio.sleep(1)
            else:
                await asyncio.sleep(15)

        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error(f"Bale background worker error: {e}")
            await asyncio.sleep(3)

app = FastAPI(lifespan=lifespan)


# Metrics are not in the OpenAPI schema. MetricsAccessASGIMiddleware limits /metrics
# to a direct peer on the container network (Prometheus). Public and proxied calls are rejected.
# Custom instrumentations replace metrics.default(), whose duration histogram has no status label.
_LATENCY_HIGHR_BUCKETS = (
    0.01, 0.025, 0.05, 0.075, 0.1, 0.25, 0.5, 0.75,
    1, 1.5, 2, 2.5, 3, 3.5, 4, 4.5, 5, 7.5, 10, 30, 60,
)
Instrumentator(
    should_group_status_codes=True,
    should_ignore_untemplated=False,
    should_group_untemplated=True,  # /contests/123 → grouped, not per-ID series
    should_respect_env_var=False,
    excluded_handlers=["/metrics", "/health", "/ready"],
).add(
    metrics.latency(
        should_include_handler=True,
        should_include_method=True,
        should_include_status=True,
        buckets=(0.1, 0.5, 1),
    ),
    metrics.latency(
        metric_name="http_request_duration_highr_seconds",
        metric_doc="Latency with many buckets but no API specific labels. Made for more accurate percentile calculations.",
        should_include_handler=False,
        should_include_method=False,
        should_include_status=False,
        buckets=_LATENCY_HIGHR_BUCKETS,
    ),
    metrics.requests(),
    metrics.request_size(
        should_include_handler=True,
        should_include_method=False,
        should_include_status=False,
    ),
    metrics.response_size(
        should_include_handler=True,
        should_include_method=False,
        should_include_status=False,
    ),
).instrument(app).expose(app, include_in_schema=False)

# In-flight requests currently held by Uvicorn workers (detect pool exhaustion)
HTTP_REQUESTS_IN_PROGRESS = Gauge(
    "http_requests_in_progress",
    "Number of HTTP requests currently being processed",
    multiprocess_mode="livesum",
)

# 🌟 متغیر کانتکست ایمن برای لاگین یکپارچه
request_id_context = contextvars.ContextVar("request_id", default="unknown")

class JSONLogFormatter(logging.Formatter):
    def format(self, record):
        log_record = {
            "timestamp": datetime.utcnow().isoformat() + "Z",
            "level": record.levelname,
            "request_id": request_id_context.get(),
            "message": record.getMessage()
        }
        return json.dumps(log_record)

# 🌟 پیکربندی لاگر ساختاریافته JSON
logger = logging.getLogger("emtedad_backend")
logger.setLevel(logging.INFO)
for handler in logger.handlers:
    logger.removeHandler(handler)
log_handler = logging.StreamHandler()
log_handler.setFormatter(JSONLogFormatter())
logger.addHandler(log_handler)
# غیرفعال‌سازی لاگ‌های دیفالت uvicorn برای جلوگیری از اسپم متنی
logging.getLogger("uvicorn.access").disabled = True

# ۱. اتصال به سرور دیتابیس Redis برای Rate Limiting
SECRET_KEY = os.getenv("SECRET_KEY", "fallback_temporary_secret_key_for_development")
DEBUG_MODE = os.getenv("DEBUG_MODE", "False").lower() in ("true", "1", "yes")

if not SECRET_KEY or SECRET_KEY == "fallback_temporary_secret_key_for_development":
    raise RuntimeError("FATAL SECURITY ERROR: Running with a fallback SECRET_KEY is strictly forbidden.")

ALGORITHM = os.getenv("ALGORITHM", "HS256")
RATELIMIT_REDIS_HOST = os.getenv("REDIS_HOST", "redis")
RATELIMIT_REDIS_PORT = int(os.getenv("REDIS_PORT", 6379))
RATELIMIT_REDIS_DB = int(os.getenv("REDIS_DB", 0))
r = redis.Redis(host=RATELIMIT_REDIS_HOST, port=RATELIMIT_REDIS_PORT, db=RATELIMIT_REDIS_DB, decode_responses=True, socket_timeout=5)
r_async = None  # assigned in lifespan for RateLimiterASGIMiddleware

# ۲. اتصال اختصاصی به سرور Redis برای سشن‌های ایتا (پورت ۶۳۸۹ و آی‌پِی ۱۰.۱۰.۲۰.۵۱)
EITAA_REDIS_HOST = os.getenv("EITAA_REDIS_HOST", "redis")
EITAA_REDIS_PORT = int(os.getenv("EITAA_REDIS_PORT", 6389))
EITAA_REDIS_DB = int(os.getenv("EITAA_REDIS_DB", 0))
ACCOUNT_KEY = os.getenv("ACCOUNT_KEY", "latest_session:default")
r_eitaa = redis.Redis(host=EITAA_REDIS_HOST, port=EITAA_REDIS_PORT, db=EITAA_REDIS_DB, decode_responses=True, socket_timeout=5)

allowed_origins_env = os.getenv("ALLOWED_ORIGINS", "http://localhost:3000")
ALLOWED_ORIGINS = [origin.strip() for origin in allowed_origins_env.split(",") if origin.strip()]
ALLOWED_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".pdf"}

if "*" in ALLOWED_ORIGINS:
    raise RuntimeError("FATAL SECURITY ERROR: CORS ALLOWED_ORIGINS cannot contain '*' when allow_credentials is True.")
if not ALLOWED_ORIGINS:
    raise RuntimeError("FATAL SECURITY ERROR: ALLOWED_ORIGINS must list at least one origin.")


def _cors_headers_for_request(request: Optional[Request] = None) -> Dict[str, str]:
    """Echo a matching Origin (with Vary) instead of always pinning ALLOWED_ORIGINS[0]."""
    headers = {
        "Access-Control-Allow-Credentials": "true",
        "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type, Authorization",
    }
    origin = request.headers.get("origin") if request is not None else None
    if origin and origin in ALLOWED_ORIGINS:
        headers["Access-Control-Allow-Origin"] = origin
        headers["Vary"] = "Origin"
    else:
        headers["Access-Control-Allow-Origin"] = ALLOWED_ORIGINS[0]
    return headers

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Pure ASGI request tracing (no BaseHTTPMiddleware / call_next)
class RequestTracingASGIMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        header_map = {
            k.decode("latin-1").lower(): v.decode("latin-1")
            for k, v in scope.get("headers", [])
        }
        req_id = header_map.get("x-correlation-id") or str(uuid.uuid4())
        token = request_id_context.set(req_id)

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                headers.append((b"x-request-id", req_id.encode("latin-1")))
                message = {**message, "headers": headers}
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            request_id_context.reset(token)


# Pure ASGI Content-Disposition injector for ?download=true static files
class DownloadHeadersASGIMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = (scope.get("path") or "").lower()
        query = (scope.get("query_string") or b"").decode("latin-1")
        attachment_exts = (".pdf", ".doc", ".docx", ".zip", ".rar", ".mp4")
        needs_attachment = (
            path.startswith("/static/")
            and path.endswith(attachment_exts)
            and "download=true" in query
        )
        if not needs_attachment:
            await self.app(scope, receive, send)
            return

        filename = os.path.basename(scope.get("path") or "download")

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                headers.append((
                    b"content-disposition",
                    f'attachment; filename="{filename}"'.encode("latin-1"),
                ))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_wrapper)

# ۲. هماهنگ‌سازی کلیدهای JWT با فایل auth
BACKEND_URL = os.getenv("BACKEND_URL", "http://127.0.0.1:8000")
EITAA_API_URL = os.getenv("EITAA_API_URL", "http://127.0.0.1:3000/send")
EITAA_DISABLED = os.getenv("EITAA_DISABLED", "true").lower() in ("true", "1", "yes")
ACCESS_TOKEN_EXPIRE_MINUTES = int(os.getenv("ACCESS_TOKEN_EXPIRE_MINUTES", "180"))
REFRESH_TOKEN_EXPIRE_DAYS = int(os.getenv("REFRESH_TOKEN_EXPIRE_DAYS", "7"))
LIMIT_WINDOW = 60       # پنجره زمانی بر اساس ثانیه (۱ دقیقه)
MAX_REQUESTS = 60       # حداکثر تعداد درخواست مجاز در یک دقیقه برای صفحات عمومی
BLOCK_DURATION = 900    # زمان بلاک شدن IP در صورت اصرار بر تخلف (۱۵ دقیقه به ثانیه)

class StatusUpdate(BaseModel):
    status: str

# ساخت خودکار پوشه آپلودها در صورت عدم وجود
UPLOAD_DIR = "static/uploads"
if not os.path.exists(UPLOAD_DIR):
    os.makedirs(UPLOAD_DIR)
app.mount("/static", StaticFiles(directory="static"), name="static")

@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    logger.error(f"Unhandled exception on {request.method} {request.url}: {exc}\n{traceback.format_exc()}")
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal Server Error. The incident has been logged."}
    )

@app.get("/health", tags=["System"])
def liveness_probe():
    return {"status": "ok"}

@app.get("/ready", tags=["System"])
def readiness_probe(db: Session = Depends(database.get_db)):
    health_status = {
        "status": "ok",
        "database": "ok",
        "redis_ratelimit": "ok",
        "redis_eitaa": "ok"
    }
    
    # Check Database
    try:
        db.execute(text("SELECT 1"))
    except Exception as e:
        logger.error(f"HealthCheck DB Error: {str(e)}")
        health_status["database"] = "error"
        health_status["status"] = "error"
        
    # Check Redis Ratelimit
    try:
        if not r.ping():
            raise Exception("Redis ping returned False")
    except Exception as e:
        logger.error(f"HealthCheck Redis Ratelimit Error: {str(e)}")
        health_status["redis_ratelimit"] = "error"
        health_status["status"] = "error"
        
    # Check Redis Eitaa
    if EITAA_DISABLED:
        health_status["redis_eitaa"] = "skipped"
    else:
        try:
            if not r_eitaa.ping():
                raise Exception("Redis Eitaa ping returned False")
        except Exception as e:
            logger.error(f"HealthCheck Redis Eitaa Error: {str(e)}")
            health_status["redis_eitaa"] = "error"
            health_status["status"] = "error"
        
    if health_status["status"] == "error":
        raise HTTPException(status_code=503, detail=health_status)
        
    return health_status

def get_current_user_optional(request: Request, db: Session = Depends(database.get_db)):
    """تابع کمکی برای احراز هویت اختیاری؛ اگر کاربر توکن فرستاده بود هویتش مشخص می‌شود، در غیر این صورت None برمی‌گرداند"""
    auth_header = request.headers.get("Authorization")
    if not auth_header or not auth_header.startswith("Bearer "):
        return None
        
    return auth.user_from_access_token(db, auth_header.split(" ")[1])

def require_admin(current_user: models.User = Depends(auth.get_current_user), db: Session = Depends(database.get_db)):
    """بررسی سطح دسترسی مدیر در سنگر نهایی بک‌ند بر اساس جدول جدید admins"""
    if not current_user:
        raise HTTPException(status_code=401, detail="ابتدا وارد حساب کاربری خود شوید")
        
    if not getattr(current_user, "is_active", 1):
        raise HTTPException(status_code=403, detail="حساب کاربری شما غیرفعال است")
    
    # 🌟 سنگر نهایی تفکیک چند ادمینه: بررسی وجود رکورد متصل در جدول مستقل admins
    if not current_user.admin or current_user.admin.is_active == 0:
        raise HTTPException(
            status_code=403, 
            detail="خطای امنیتی: شما دسترسی لازم برای این بخش را ندارید!"
        )
        
    return current_user

def create_jwt_token(data: dict, expires_delta: timedelta):
    # Strip any sensitive PII explicitly
    safe_data = {k: v for k, v in data.items() if k not in ("password", "national_id", "hashed_password")}
    expire = datetime.utcnow() + expires_delta
    safe_data.update({"exp": expire})
    return jwt.encode(safe_data, SECRET_KEY, algorithm=ALGORITHM)

# Contest start_time/end_time are naive DateTime columns holding UTC wall-clock time.
def utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)

def to_utc_naive(value: Optional[datetime]) -> Optional[datetime]:
    if value is None or value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)

def iso_utc(value: Optional[datetime]) -> Optional[str]:
    value = to_utc_naive(value)
    return value.isoformat() + "Z" if value else None

def invalidate_contest_list_cache() -> None:
    """Drop public GET /contests cache keys after contest mutations."""
    try:
        for key in r.scan_iter(match="cache:contests:all:*", count=100):
            r.delete(key)
    except redis.RedisError as e:
        logger.warning(f"Contest list cache invalidation failed: {e}")

def invalidate_leaderboard_cache(contest_id: int) -> None:
    """Drop leaderboard cache after score-changing mutations."""
    if contest_id is None:
        return
    try:
        r.delete(f"cache:leaderboard:{contest_id}")
    except redis.RedisError as e:
        logger.warning(
            f"Leaderboard cache invalidation failed for contest {contest_id}: {e}"
        )

CERTIFICATE_TYPE_LABELS = {
    "general": "عمومی",
    "excellent": "عالی", 
    "very_good": "خیلی خوب", 
    "good": "خوب"
}
CERTIFICATE_SIGNER_SLOTS = (
    ("signer_name", "signer_title", "signer_signature_url"),
    ("signer_2_name", "signer_2_title", "signer_2_signature_url"),
    ("signer_3_name", "signer_3_title", "signer_3_signature_url"),
)
CERTIFICATE_SIGNER_KEYS = {key for slot in CERTIFICATE_SIGNER_SLOTS for key in slot}
CERTIFICATE_TEMPLATE_KEYS = {
    "certificate_text_template", "certificate_bg_url", "certificate_logo_url",
} | CERTIFICATE_SIGNER_KEYS


def _contest_certificate(contest) -> Optional[models.Certificate]:
    """The contest's certificate row, enabled or not. Prefers an enabled row if duplicates exist."""
    certs = [c for c in (contest.certificates or []) if c.deleted_at is None]
    if not certs:
        return None
    return min(certs, key=lambda c: (c.is_active == 0, c.id))


def _certificate_enabled(cert: Optional[models.Certificate]) -> bool:
    return (
        cert is not None
        and cert.deleted_at is None
        and cert.is_active == 1
    )


def _certificate_signers(cert: models.Certificate) -> List[models.Signer]:
    links = sorted(
        (
            cs
            for cs in cert.certificate_signers
            if cs.deleted_at is None
            and cs.signer is not None
            and cs.signer.deleted_at is None
        ),
        key=lambda cs: cs.id,
    )
    return [cs.signer for cs in links[:3]]


def _certificate_admin_payload(cert: models.Certificate) -> Dict[str, Any]:
    return {
        "content": cert.content or "",
        "background_url": cert.background_url or "",
        "logo_url": cert.logo_url or "",
        "signers": [
            {"name": s.name or "", "title": s.title or "", "sign_url": s.sign_url or ""}
            for s in _certificate_signers(cert)
        ],
    }


def _lock_contest_certificate(db: Session, contest_id: int) -> None:
    """Serialize certificate writes per contest: certificates.contest_id and certificate_signers have no unique constraints."""
    db.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
        {"key": f"certificate:contest:{contest_id}"},
    )


def _clean_template_str(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def _validated_certificate_image_url(url: str, field_label: str) -> str:
    """Validate admin-supplied image URL; raise 400 on SSRF-unsafe values."""
    try:
        return assert_safe_certificate_image_url(url)
    except UnsafeCertificateImageURL as e:
        raise HTTPException(
            status_code=400,
            detail=f"آدرس تصویر «{field_label}» نامعتبر یا ناامن است: {e}",
        ) from e


def _apply_certificate_template(db: Session, cert: models.Certificate, data: Dict[str, Any]) -> None:
    """Apply certificate template fields.

    - Text: blank strings are ignored (never wipe the body by accident).
    - Background/logo: key presence matters — `""` clears to None; omitted keys
      (exclude_unset) leave the stored URL unchanged.
    - Signers: replaced only when signer keys are present in `data`.
    """
    text_template = _clean_template_str(data.get("certificate_text_template"))
    if text_template:
        cert.content = text_template

    if "certificate_bg_url" in data:
        bg_url = _clean_template_str(data.get("certificate_bg_url"))
        cert.background_url = (
            _validated_certificate_image_url(bg_url, "پس‌زمینه") if bg_url else None
        )
    if "certificate_logo_url" in data:
        logo_url = _clean_template_str(data.get("certificate_logo_url"))
        cert.logo_url = (
            _validated_certificate_image_url(logo_url, "لوگو") if logo_url else None
        )

    if not CERTIFICATE_SIGNER_KEYS & data.keys():
        return

    db.query(models.CertificateSigners).filter(
        models.CertificateSigners.certificate_id == cert.id
    ).delete(synchronize_session=False)
    db.expire(cert, ["certificate_signers"])

    for name_key, title_key, url_key in CERTIFICATE_SIGNER_SLOTS:
        name = _clean_template_str(data.get(name_key))
        if not name:
            continue
        title = _clean_template_str(data.get(title_key))
        raw_sign = _clean_template_str(data.get(url_key))
        sign_url = _validated_certificate_image_url(raw_sign, "امضا") if raw_sign else None
        # Signer rows are shared across certificates, so a changed signature gets a new row instead of an update.
        signer = (
            db.query(models.Signer)
            .filter(
                models.Signer.name == name,
                models.Signer.title == title,
                models.Signer.sign_url == sign_url,
                models.Signer.deleted_at.is_(None),
            )
            .order_by(models.Signer.id)
            .first()
        )
        if not signer:
            signer = models.Signer(name=name, title=title, sign_url=sign_url)
            db.add(signer)
            db.flush()
        db.add(models.CertificateSigners(certificate_id=cert.id, signer_id=signer.id))
    db.flush()

STATIC_ROOT = Path("static").resolve()
CERTIFICATE_FONTS_DIR = Path(__file__).resolve().parent.parent / "fonts"

if not pil_features.check("raqm"):
    logger.warning("Pillow raqm is unavailable: certificate Persian text will render unshaped")


def _local_static_path(url_str: str) -> Optional[Path]:
    """Map a URL to a file under our own static dir (e.g. {BACKEND_URL}/static/uploads/x.png), or None.

    Absolute http(s) URLs are only mapped when their host matches BACKEND_URL — never for
    arbitrary hosts (prevents foreign /static/... paths from reading local disk).
    """
    parsed = urlparse(url_str)
    if parsed.scheme in ("http", "https"):
        host = (parsed.hostname or "").lower()
        backend_host = (urlparse(BACKEND_URL).hostname or "").lower()
        if not host or host != backend_host:
            return None
    elif parsed.scheme and parsed.scheme not in ("", "file"):
        return None
    path = parsed.path or url_str
    marker = "/static/"
    idx = path.find(marker)
    if idx == -1:
        return None
    candidate = (STATIC_ROOT / unquote(path[idx + len(marker) :])).resolve()
    if not candidate.is_relative_to(STATIC_ROOT) or not candidate.is_file():
        return None
    return candidate


def safe_load_image(url_str):
    """Load a certificate image from local static disk or an SSRF-safe allowlisted HTTP(S) URL."""
    if not url_str:
        return None
    try:
        local_path = _local_static_path(url_str)
        if local_path:
            with Image.open(local_path) as local_img:
                return local_img.convert("RGBA")

        # Relative /static paths that are missing on disk: do not fall through to HTTP SSRF.
        raw = url_str.strip()
        if raw.startswith("/") and not raw.startswith("//") and (
            "/static/" in raw or raw.startswith("/static")
        ):
            logger.warning(f"Certificate static image missing on disk: {url_str}")
            return None

        safe_url = assert_safe_certificate_image_url(url_str)
        # After validation, absolute http(s) only — relative /static already handled above.
        if safe_url.startswith("/") and not safe_url.startswith("//"):
            logger.warning(f"Certificate image URL resolved to local path without file: {safe_url}")
            return None

        response = requests.get(
            safe_url,
            timeout=CERTIFICATE_IMAGE_TIMEOUT,
            allow_redirects=False,
            stream=True,
        )
        if 300 <= response.status_code < 400:
            logger.warning(f"Certificate image redirect blocked ({safe_url}): {response.status_code}")
            response.close()
            return None
        response.raise_for_status()

        chunks = []
        total = 0
        for chunk in response.iter_content(64 * 1024):
            if not chunk:
                continue
            total += len(chunk)
            if total > CERTIFICATE_IMAGE_MAX_BYTES:
                response.close()
                logger.warning(f"Certificate image exceeds size limit ({safe_url})")
                return None
            chunks.append(chunk)
        response.close()
        return Image.open(io.BytesIO(b"".join(chunks))).convert("RGBA")
    except UnsafeCertificateImageURL as e:
        logger.warning(f"Certificate image URL rejected ({url_str}): {e}")
        return None
    except Exception as e:
        logger.warning(f"Certificate image load failed ({url_str}): {e}")
        return None


# Face key → filename under backend/fonts/. "Nastaliq" must resolve to IranNastaliq.ttf
# (NOT Vazirmatn-Nastaliq.ttf — that path caused tofu boxes / ▯ glyphs).
CERTIFICATE_FONT_FILES = {
    "Nastaliq": "IranNastaliq.ttf",
    "Bold": "Vazirmatn-Bold.ttf",
    "Medium": "Vazirmatn-Medium.ttf",
    "Regular": "Vazirmatn-Medium.ttf",
}


@lru_cache(maxsize=None)
def _certificate_font_bytes(face: str) -> Optional[bytes]:
    filename = CERTIFICATE_FONT_FILES.get(face)
    if not filename:
        logger.error(f"Unknown certificate font face: {face}")
        return None
    path = CERTIFICATE_FONTS_DIR / filename
    try:
        return path.read_bytes()
    except OSError as e:
        logger.error(f"Certificate font missing ({path}): {e}")
        return None


def _certificate_font(face: str, size: int):
    # A fresh FreeTypeFont per render: font objects are not safe to share across threadpool workers.
    font_bytes = _certificate_font_bytes(face)
    if font_bytes is None:
        logger.error(f"Falling back to default font for face={face} — Persian glyphs will be missing")
        return ImageFont.load_default()
    return ImageFont.truetype(io.BytesIO(font_bytes), size)

def fa_to_en_digits(text: str) -> str:
    """تبدیل تمام اعداد فارسی و عربی یک متن به اعداد انگلیسی استاندارد"""
    if not text:
        return text
    fa_digits = "۰۱۲۳۴۵۶۷۸۹"
    ar_digits = "٠١٢٣٤٥٦٧٨٩"
    en_digits = "0123456789"
    translation_table = str.maketrans(fa_digits + ar_digits, en_digits + en_digits)
    return text.translate(translation_table)

def to_persian_digits(number_str):
    persian_labels = {
        '0': '۰', '1': '۱', '2': '۲', '3': '۳', '4': '۴',
        '5': '۵', '6': '۶', '7': '۷', '8': '۸', '9': '۹'
    }
    return "".join(persian_labels.get(char, char) for char in str(number_str))

def _rtl_bbox(draw, text: str, font, xy=(0, 0)):
    """Pixel bbox of shaped RTL Persian text (requires Pillow raqm).

    Uses anchor=lt so xy is the top-left of the ink box (no phantom top gap).
    """
    try:
        return draw.textbbox(
            xy, text, font=font, direction="rtl", language="fa", anchor="lt"
        )
    except Exception:
        try:
            return draw.textbbox(xy, text, font=font, anchor="lt")
        except Exception:
            return draw.textbbox(xy, text, font=font)


def _text_advance(draw, text: str, font) -> int:
    """Horizontal advance of RTL Persian text, in pixels."""
    if not text:
        return 0
    try:
        return int(draw.textlength(text, font=font, direction="rtl", language="fa"))
    except Exception:
        bbox = _rtl_bbox(draw, text, font)
        return int(bbox[2] - bbox[0])


def _line_height(draw, font, padding: int = 10) -> int:
    """Line box for Nastaliq calligraphy (ink height + padding), anchor=lt aware."""
    bbox = _rtl_bbox(draw, "آیگلپ قیص", font)
    return max(int(getattr(font, "size", 24) + padding), (bbox[3] - bbox[1]) + padding)


def _wrap_line_to_width(draw, line: str, font, max_width: int):
    """Word-wrap ONE logical line so each rendered line fits within max_width px.

    Callers must split on newlines FIRST; this only wraps a single logical line.
    Empty input yields a single empty string so paragraph gaps stay intact.
    """
    words = line.split()
    if not words:
        return [""]
    lines = []
    current = words[0]
    for word in words[1:]:
        candidate = f"{current} {word}"
        if _text_advance(draw, candidate, font) <= max_width:
            current = candidate
        else:
            lines.append(current)
            current = word
    lines.append(current)
    return lines


def draw_centered_rtl_text(draw, center_x, y, text, font, fill):
    """Draw RTL text centered on center_x; y is the top of the ink box (anchor=lt)."""
    if not text:
        return 0
    try:
        bbox = draw.textbbox(
            (0, 0), text, font=font, direction="rtl", language="fa", anchor="lt"
        )
        text_width = bbox[2] - bbox[0]
        actual_x = center_x - (text_width // 2)
        draw.text(
            (actual_x, y),
            text,
            font=font,
            fill=fill,
            direction="rtl",
            language="fa",
            anchor="lt",
        )
        return text_width
    except Exception as e:
        logger.warning(f"RTL draw failed, fallback without direction: {e}")
        bbox = draw.textbbox((0, 0), text, font=font, anchor="lt")
        text_width = bbox[2] - bbox[0]
        actual_x = center_x - (text_width // 2)
        draw.text((actual_x, y), text, font=font, fill=fill, anchor="lt")
        return text_width


def safe_draw_text(draw, position, text, font, fill, direction="rtl"):
    try:
        draw.text(position, text, font=font, fill=fill, direction=direction, language="fa")
    except Exception:
        try:
            draw.text(position, text, font=font, fill=fill)
        except Exception as e2:
            logger.error(f"Silent failure intercepted: {e2}")

# 🌟 بازنویسی کامل موتور گرافیکی گواهی‌نامه‌ها منطبق بر معماری ۱ به N جداول جدید StarUML
@dataclass(frozen=True)
class CertificateSignerData:
    name: str
    title: str
    sign_url: Optional[str]

CERTIFICATE_VERIFY_BASE_URL = (
    os.getenv("CERTIFICATE_VERIFY_BASE_URL") or ALLOWED_ORIGINS[0]
).rstrip("/")


def _certificate_verify_code(user_id, serial_number: int) -> str:
    """کد ۱۲ کاراکتری یکتا و غیرقابل حدس برگرفته از UUID کاربر و شماره سریال گواهی"""
    raw = f"{str(user_id).lower()}:{int(serial_number)}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:12]


def _certificate_verify_url(user_id, serial_number: int) -> str:
    code = _certificate_verify_code(user_id, serial_number)
    return f"{CERTIFICATE_VERIFY_BASE_URL}/verify/{serial_number}?k={code}"

@dataclass(frozen=True)
class CertificateRenderData:
    """Everything the renderer needs, copied out of the DB so the session can close before PIL work."""
    full_text: str
    serial_number: int
    issued_on: jdatetime.date
    background_url: Optional[str]
    logo_url: Optional[str]
    signers: tuple
    verify_url: Optional[str] = None


IRAN_TZ = timezone(timedelta(hours=3, minutes=30))  # Iran has had no DST since 2022
DEFAULT_CERTIFICATE_TEMPLATE = "بدین‌وسیله گواهی می‌شود {{name}} در مسابقه شرکت نموده است."


def _jalali_date_from_utc(value: datetime) -> jdatetime.date:
    return jdatetime.date.fromgregorian(date=value.replace(tzinfo=timezone.utc).astimezone(IRAN_TZ).date())

def determine_rank(score: int) -> str:
    """محاسبه رتبه بر اساس نمره"""
    if score is None:
        return "خوب"
    if score >= 85:
        return "عالی"
    elif score >= 70:
        return "خیلی خوب"
    else:
        return "خوب"

def _build_certificate_render_data(
    user: models.User, cert: models.Certificate, issuance: models.CertificateUser, score: int = 0
) -> CertificateRenderData:
    user_full_name = f"{user.first_name or ''} {user.last_name or ''}".strip() or "شرکت‌کننده امتداد"

    if user.birth_date:
        try:
            raw_date = jdatetime.date.fromgregorian(date=user.birth_date).strftime("%Y/%m/%d")
        except Exception:
            raw_date = str(user.birth_date)
        birth_date_str = f"\u200e{to_persian_digits(raw_date)}\u200e"
    else:
        birth_date_str = "---"

    national_id_str = to_persian_digits(user.national_id or "---")
    user_rank = determine_rank(score)

    full_text = (cert.content or DEFAULT_CERTIFICATE_TEMPLATE)\
        .replace("{{name}}", user_full_name)\
        .replace("{{national_id}}", national_id_str)\
        .replace("{{birth_date}}", birth_date_str)\
        .replace("{{rank}}", user_rank)
    full_text = re.sub(r"[ \t]{2,}", " ", full_text).strip()

    return CertificateRenderData(
        full_text=full_text,
        serial_number=issuance.serial_number,
        issued_on=_jalali_date_from_utc(issuance.created_at),
        background_url=cert.background_url,
        logo_url=cert.logo_url,
        signers=tuple(
            CertificateSignerData(name=s.name or "", title=s.title or "", sign_url=s.sign_url)
            for s in _certificate_signers(cert)
        ),
        verify_url=_certificate_verify_url(user.id, issuance.serial_number),
    )

def _prepare_signature_for_light_bg(sig_img: Image.Image) -> Image.Image:
    """Trim transparent padding and darken light strokes (e.g. light-gold sign.png) for white paper."""
    rgba = sig_img.convert("RGBA")
    bbox = rgba.getbbox()
    if bbox:
        rgba = rgba.crop(bbox)

    pixels = list(rgba.getdata())
    visible = [p for p in pixels if p[3] > 35]
    if not visible:
        return rgba

    avg_luma = sum(0.299 * r + 0.587 * g + 0.114 * b for r, g, b, _ in visible) / len(visible)
    if avg_luma <= 125:
        return rgba

    # Re-ink faint/light signatures to deep navy while preserving smooth alpha edges.
    darkened = [
        (26, 46, 68, min(255, int(a * 1.25))) if a > 12 else (0, 0, 0, 0)
        for _, _, _, a in pixels
    ]
    out = Image.new("RGBA", rgba.size)
    out.putdata(darkened)
    return out


def _draw_iran_emblem(size: int, color) -> Image.Image:
    """Crisp supersampled vector emblem of Iran for the center of the flag's white band."""
    hi = max(128, size * 4)
    im = Image.new("RGBA", (hi, hi), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    cx = hi / 2.0
    cy = hi * 0.54
    r = hi * 0.36
    sw = max(2, int(round(hi * 0.055)))

    def crescent(rx_off, ry_off, rx, ry, start_deg, end_deg, width_px):
        box = [cx + rx_off - rx, cy + ry_off - ry, cx + rx_off + rx, cy + ry_off + ry]
        d.arc(box, start=start_deg, end=end_deg, fill=color, width=width_px)

    # هلال‌های بیرونی و درونی چپ و راست
    crescent(-r * 0.12, -r * 0.02, r * 0.96, r * 0.92, 118, 252, sw)
    crescent(r * 0.12, -r * 0.02, r * 0.96, r * 0.92, 288, 62, sw)
    crescent(-r * 0.02, -r * 0.04, r * 0.62, r * 0.78, 112, 250, sw)
    crescent(r * 0.02, -r * 0.04, r * 0.62, r * 0.78, 290, 68, sw)

    # تیغه میانی
    stem_top = cy - r * 0.92
    stem_bot = cy + r * 0.94
    half_w = max(1.5, sw * 0.48)
    d.polygon(
        [
            (cx, stem_top),
            (cx + half_w, stem_top + r * 0.22),
            (cx + half_w, stem_bot - r * 0.14),
            (cx, stem_bot),
            (cx - half_w, stem_bot - r * 0.14),
            (cx - half_w, stem_top + r * 0.22),
        ],
        fill=color,
    )

    # تشدید بالای تیغه میانی
    ty = stem_top - r * 0.16
    tw = r * 0.24
    th = r * 0.20
    t_sw = max(2, int(round(sw * 0.72)))
    d.arc([cx - tw * 1.45, ty - th, cx - tw * 0.05, ty + th], start=15, end=170, fill=color, width=t_sw)
    d.arc([cx + tw * 0.05, ty - th, cx + tw * 1.45, ty + th], start=10, end=165, fill=color, width=t_sw)

    return im.resize((size, size), Image.Resampling.LANCZOS)


def _draw_iran_corner_flag(img: Image.Image) -> Image.Image:
    """Place the high-res diagonal Iranian corner flag cleanly BEHIND the certificate frame."""
    width, height = img.size
    s = width / 1200.0
    def P(v: float) -> int:
        return int(round(v * s))

    flag_path = STATIC_ROOT / "uploads" / "iran_flag_corner.png"
    if not flag_path.is_file():
        return img

    with Image.open(flag_path) as raw_flag:
        flag_img = raw_flag.convert("RGBA")

    # اندازه کوچکتر و متناسب گوشه بالا-چپ (با تغییر 235 می‌توانید ریزتر یا درشت‌ترش کنید)
    target_w = P(235)
    target_h = max(1, int(round(flag_img.height * (target_w / max(1, flag_img.width)))))
    flag_img = flag_img.resize((target_w, target_h), Image.Resampling.LANCZOS)

    overlay = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    overlay.paste(flag_img, (P(34), P(34)), flag_img)

    # برش به محدوده داخل قاب تا هیچ بخشی بیرون کادر نزند
    clip_in = P(44)
    clipped = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    inner_box = (clip_in, clip_in, width - clip_in, height - clip_in)
    clipped.paste(overlay.crop(inner_box), (clip_in, clip_in))
    return Image.alpha_composite(img, clipped)


@lru_cache(maxsize=2)
def _cached_certificate_plate(width: int = 1200, height: int = 800) -> Image.Image:
    """Prestigious Iranian turquoise-gold-ivory certificate plate with top-left Iran flag behind frame."""
    import math

    s = width / 1200.0
    def P(v: float) -> int:
        return int(round(v * s))

    TEAL_DEEP = (13, 68, 84, 255)        # #0D4454
    TEAL_MID = (20, 92, 110, 255)        # #145C6E
    NAVY_ACCENT = (17, 45, 72, 255)      # #112D48
    GOLD_RICH = (192, 147, 48, 255)      # #C09330
    GOLD_BRIGHT = (224, 186, 98, 255)    # #E0BA62
    GOLD_DEEP = (146, 106, 26, 255)      # #926A1A
    IVORY_CENTER = (255, 253, 246, 255)  # #FFFDF6
    CREAM_EDGE = (238, 225, 198, 255)    # #EEE1C6

    # ۱) پس‌زمینه کرم-عاجی با هاله گرم
    grad = Image.radial_gradient("L").resize((width, height), Image.Resampling.BILINEAR)
    grad = grad.point(lambda v: int(255 * ((v / 255.0) ** 1.35)))
    img = Image.composite(
        Image.new("RGBA", (width, height), CREAM_EDGE),
        Image.new("RGBA", (width, height), IVORY_CENTER),
        grad,
    )

    # ۲) نقش‌مایه هندسی ظریف + شمسه مرکزی محو
    pattern = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    pdraw = ImageDraw.Draw(pattern)

    step = P(46)
    inner_x0, inner_y0 = P(60), P(60)
    inner_x1, inner_y1 = width - P(60), height - P(60)
    lattice_gold = (184, 142, 56, 20)
    lattice_dot = (13, 68, 84, 16)

    for gx in range(inner_x0 - step, inner_x1 + step, step):
        for gy in range(inner_y0 - step, inner_y1 + step, step):
            half = step // 2
            pts = [(gx, gy - half), (gx + half, gy), (gx, gy + half), (gx - half, gy)]
            pdraw.polygon(pts, outline=lattice_gold)
            r_dot = max(1, P(1.6))
            pdraw.ellipse([(gx - r_dot, gy - r_dot), (gx + r_dot, gy + r_dot)], fill=lattice_dot)

    cx, cy = width // 2, int(height * 0.52)
    shamseh_gold_fill = (196, 152, 54, 14)
    shamseh_gold_line = (182, 138, 44, 34)
    shamseh_teal_line = (13, 68, 84, 24)

    for r_ring, col, w_ring in (
        (P(255), shamseh_gold_line, max(1, P(1.2))),
        (P(244), shamseh_teal_line, max(1, P(1.0))),
        (P(198), shamseh_gold_line, max(1, P(1.0))),
        (P(132), shamseh_teal_line, max(1, P(1.0))),
    ):
        pdraw.ellipse([(cx - r_ring, cy - r_ring), (cx + r_ring, cy + r_ring)], outline=col, width=w_ring)

    def _star_polygon(n_points: int, r_outer: float, r_inner: float, phase: float = 0.0):
        pts = []
        for i in range(n_points * 2):
            ang = phase + (math.pi * i / n_points)
            rad = r_outer if i % 2 == 0 else r_inner
            pts.append((cx + rad * math.cos(ang), cy + rad * math.sin(ang)))
        return pts

    pdraw.polygon(_star_polygon(16, P(242), P(182), 0.0), fill=shamseh_gold_fill, outline=shamseh_gold_line)
    pdraw.polygon(_star_polygon(16, P(212), P(150), math.pi / 16), outline=shamseh_teal_line)
    pdraw.polygon(_star_polygon(8, P(162), P(96), 0.0), outline=shamseh_gold_line)
    pdraw.polygon(_star_polygon(8, P(162), P(96), math.pi / 8), outline=shamseh_teal_line)

    for i in range(32):
        ang = 2 * math.pi * i / 32
        px = cx + P(250) * math.cos(ang)
        py = cy + P(250) * math.sin(ang)
        pr = max(1, P(2.5))
        pdraw.ellipse([(px - pr, py - pr), (px + pr, py + pr)], fill=shamseh_gold_line)

    img = Image.alpha_composite(img, pattern)

    # ۳) پرچم ایران BEFORE کشیدن کادر رندر می‌شود تا کاملاً پشت کادر بنشیند
    img = _draw_iran_corner_flag(img)
    draw = ImageDraw.Draw(img)

    # ۴) قاب رنگی فیروزه‌ای و طلایی دور گواهی (روی لبه‌های پرچم می‌نشیند)
    band_out = P(18)
    band_in = P(44)
    band_mid = (band_out + band_in) // 2

    draw.rectangle([(P(12), P(12)), (width - P(12), height - P(12))], outline=GOLD_RICH, width=max(2, P(2)))
    draw.rectangle([(band_out, band_out), (width - band_out, band_in)], fill=TEAL_DEEP)
    draw.rectangle([(band_out, height - band_in), (width - band_out, height - band_out)], fill=TEAL_DEEP)
    draw.rectangle([(band_out, band_out), (band_in, height - band_out)], fill=TEAL_DEEP)
    draw.rectangle([(width - band_in, band_out), (width - band_out, height - band_out)], fill=TEAL_DEEP)

    draw.rectangle([(band_out, band_out), (width - band_out, height - band_out)], outline=GOLD_BRIGHT, width=max(2, P(2.5)))
    draw.rectangle([(band_in, band_in), (width - band_in, height - band_in)], outline=GOLD_BRIGHT, width=max(2, P(2.5)))

    tile_step = P(26)
    d_r = P(5.5)

    def _draw_band_diamond(dx: int, dy: int):
        draw.polygon(
            [(dx, dy - d_r), (dx + d_r, dy), (dx, dy + d_r), (dx - d_r, dy)],
            fill=NAVY_ACCENT,
            outline=GOLD_BRIGHT,
        )
        r_c = max(1, P(1.8))
        draw.ellipse([(dx - r_c, dy - r_c), (dx + r_c, dy + r_c)], fill=GOLD_BRIGHT)

    for tx in range(band_in + tile_step // 2, width - band_in, tile_step):
        _draw_band_diamond(tx, band_mid)
        _draw_band_diamond(tx, height - band_mid)
    for ty in range(band_in + tile_step // 2, height - band_in, tile_step):
        _draw_band_diamond(band_mid, ty)
        _draw_band_diamond(width - band_mid, ty)

    draw.rectangle([(P(50), P(50)), (width - P(50), height - P(50))], outline=GOLD_RICH, width=max(2, P(2)))
    draw.rectangle([(P(56), P(56)), (width - P(56), height - P(56))], outline=TEAL_MID, width=max(1, P(1.2)))

    # ۵) لچک‌های تزئینی سه‌گوشه (گوشه بالا-چپ مخصوص پرچم است)
    def _draw_lachaak(cx0: int, cy0: int, sx: int, sy: int):
        outer_poly = [
            (cx0, cy0),
            (cx0 + sx * P(58), cy0),
            (cx0 + sx * P(46), cy0 + sy * P(12)),
            (cx0 + sx * P(26), cy0 + sy * P(26)),
            (cx0 + sx * P(12), cy0 + sy * P(46)),
            (cx0, cy0 + sy * P(58)),
        ]
        draw.polygon(outer_poly, fill=TEAL_DEEP, outline=GOLD_RICH)

        inner_poly = [
            (cx0 + sx * P(5), cy0 + sy * P(5)),
            (cx0 + sx * P(44), cy0 + sy * P(5)),
            (cx0 + sx * P(22), cy0 + sy * P(22)),
            (cx0 + sx * P(5), cy0 + sy * P(44)),
        ]
        draw.polygon(inner_poly, fill=NAVY_ACCENT, outline=GOLD_BRIGHT)

        gx, gy = cx0 + sx * P(15), cy0 + sy * P(15)
        sr = P(5.5)
        draw.polygon(
            [(gx, gy - sr), (gx + sr, gy), (gx, gy + sr), (gx - sr, gy)],
            fill=GOLD_BRIGHT,
            outline=GOLD_DEEP,
        )
        draw.line([(cx0 + sx * P(58), cy0 + sy * P(6)), (cx0 + sx * P(78), cy0 + sy * P(6))], fill=GOLD_RICH, width=max(1, P(1.5)))
        draw.line([(cx0 + sx * P(6), cy0 + sy * P(58)), (cx0 + sx * P(6), cy0 + sy * P(78))], fill=GOLD_RICH, width=max(1, P(1.5)))

    inset = P(56)
    _draw_lachaak(width - inset, inset, -1, 1)
    _draw_lachaak(inset, height - inset, 1, -1)
    _draw_lachaak(width - inset, height - inset, -1, -1)

    return img

_RICH_SPAN_RE = re.compile(r"(\*\*.*?\*\*|\^\^.*?\^\^)")


def _wrap_rich_line_to_width(draw, line: str, normal_font, bold_font, small_font, max_width: int):
    """Word-wrap one logical line supporting inline **big-bold** and ^^small^^ spans."""
    style_fonts = {
        "normal": normal_font,
        "bold": bold_font,
        "small": small_font,
    }
    words = []
    for part in _RICH_SPAN_RE.split(line):
        if not part:
            continue
        if part.startswith("**") and part.endswith("**") and len(part) > 4:
            style, inner = "bold", part[2:-2]
        elif part.startswith("^^") and part.endswith("^^") and len(part) > 4:
            style, inner = "small", part[2:-2]
        else:
            style, inner = "normal", part
        for w in inner.split():
            words.append((w, style))

    if not words:
        return [[("", "normal")]]

    def _merge_runs(word_list):
        runs = []
        for w, st in word_list:
            if runs and runs[-1][1] == st:
                runs[-1] = (runs[-1][0] + " " + w, st)
            else:
                runs.append((w, st))
        return runs

    space_w = _text_advance(draw, " ", normal_font)

    def _runs_width(runs):
        total = 0
        for i, (txt, st) in enumerate(runs):
            total += _text_advance(draw, txt, style_fonts[st])
            if i < len(runs) - 1:
                total += space_w
        return total

    wrapped_lines = []
    current_words = [words[0]]
    for tok in words[1:]:
        cand = current_words + [tok]
        if _runs_width(_merge_runs(cand)) <= max_width:
            current_words = cand
        else:
            wrapped_lines.append(_merge_runs(current_words))
            current_words = [tok]
    wrapped_lines.append(_merge_runs(current_words))
    return wrapped_lines


def draw_centered_rtl_rich_text(
    draw,
    center_x: int,
    y: int,
    runs,
    normal_font,
    bold_font,
    small_font,
    fill,
    bold_fill=None,
):
    """Draw a centered RTL line with baseline-aligned normal, big-bold, and small runs."""
    if not runs or (len(runs) == 1 and not runs[0][0]):
        return 0

    style_fonts = {
        "normal": normal_font,
        "bold": bold_font,
        "small": small_font,
    }
    style_fills = {
        "normal": fill,
        "bold": bold_fill or fill,
        "small": fill,
    }

    space_w = _text_advance(draw, " ", normal_font)
    measured = []
    total_w = 0
    for i, (txt, st) in enumerate(runs):
        f = style_fonts[st]
        w = _text_advance(draw, txt, f)
        measured.append((txt, st, f, style_fills[st], w))
        total_w += w
        if i < len(runs) - 1:
            total_w += space_w

    normal_ascent, _ = normal_font.getmetrics()
    small_ascent, _ = small_font.getmetrics()
    baseline_y = y + normal_ascent

    cursor_x = center_x + (total_w // 2)
    for i, (txt, st, f, col, w) in enumerate(measured):
        cursor_x -= w
        # متن خیلی کوچک کمی بالاتر از خط کرسی می‌نشیند تا از نظر بصری وسط سطر تراز باشد
        run_y = baseline_y - int((normal_ascent - small_ascent) * 0.22) if st == "small" else baseline_y
        try:
            draw.text((cursor_x, run_y), txt, font=f, fill=col, direction="rtl", language="fa", anchor="ls")
        except Exception:
            draw.text((cursor_x, y), txt, font=f, fill=col, anchor="lt")
        if i < len(measured) - 1:
            cursor_x -= space_w
    return total_w

def _make_certificate_qr(url: str, size: int) -> Image.Image:
    """ساخت QR Code شارپ و هماهنگ با پالت فیروزه‌ای-طلایی گواهی"""
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=10,
        border=2,
    )
    qr.add_data(url)
    qr.make(fit=True)
    qr_img = qr.make_image(fill_color="#0D4454", back_color="#FFFDF6").convert("RGBA")
    # استفاده از NEAREST برای جلوگیری از تار شدن لبه‌های مربعی QR
    qr_img = qr_img.resize((size, size), Image.Resampling.NEAREST)

    frame_pad = max(3, int(round(size * 0.04)))
    framed = Image.new("RGBA", (size + frame_pad * 2, size + frame_pad * 2), (255, 253, 246, 255))
    framed.paste(qr_img, (frame_pad, frame_pad), qr_img)
    fdraw = ImageDraw.Draw(framed)
    fdraw.rectangle(
        [(0, 0), (framed.width - 1, framed.height - 1)],
        outline=(192, 147, 48, 220),
        width=max(2, frame_pad // 2),
    )
    return framed

def draw_certificate_canvas(data: CertificateRenderData):
    """Render an Iranian certificate PNG with Vazirmatn typography on the turquoise-gold parchment plate."""
    SCALE = 2
    OUT_W, OUT_H = 1200, 800
    CANVAS_W, CANVAS_H = OUT_W * SCALE, OUT_H * SCALE

    def S(v: float) -> int:
        return int(round(v * SCALE))

    INK_DARK = "#111827"
    INK_TEAL = "#0D4454"
    INK_BODY = "#1E293B"
    INK_MUTED = "#334E5C"
    GOLD_ACCENT = "#8A6214"
    GOLD_LINE = (192, 147, 48, 220)
    TEAL_DOT = (13, 68, 84, 210)

    BODY_LEFT, BODY_RIGHT = S(115), S(1085)
    BODY_MAX_WIDTH = BODY_RIGHT - BODY_LEFT
    SIGNER_ZONE_TOP = S(564)
    SIGNER_ZONE_BOTTOM = S(738)
    BODY_BOTTOM_LIMIT = SIGNER_ZONE_TOP - S(10)
    META_RIGHT_INSET = S(138)

    custom = safe_load_image(data.background_url) if data.background_url else None
    is_custom_bg = custom is not None
    if is_custom_bg:
        img = custom.resize((CANVAS_W, CANVAS_H), Image.Resampling.LANCZOS).convert("RGBA")
    else:
        img = _create_certificate_plate(CANVAS_W, CANVAS_H)

    draw = ImageDraw.Draw(img)

    font_meta = _certificate_font("Medium", S(14))
    font_bismillah = _certificate_font("Bold", S(17))  # کوچک‌تر و ظریف‌تر
    font_sign_name = _certificate_font("Bold", S(18))
    font_sign_title = _certificate_font("Medium", S(13))

    # 1) تاریخ و شماره سریال در بالا-راست
    meta_right_x = CANVAS_W - META_RIGHT_INSET
    if data.logo_url:
        logo_img = safe_load_image(data.logo_url)
        if logo_img:
            logo_size = S(68)
            logo_img = logo_img.resize((logo_size, logo_size), Image.Resampling.LANCZOS)
            img.paste(logo_img, (meta_right_x - logo_size, S(68)), logo_img)
            meta_right_x -= logo_size + S(14)

    persian_serial = to_persian_digits(str(data.serial_number))
    persian_date = to_persian_digits(data.issued_on.strftime("%Y/%m/%d"))
    txt_date = f"تاریخ: {persian_date}"
    txt_serial = f"شماره ثبت گواهی: {persian_serial}"
    _draw_right_rtl_text(draw, meta_right_x, S(76), txt_date, font_meta, INK_MUTED)
    _draw_right_rtl_text(draw, meta_right_x, S(100), txt_serial, font_meta, INK_MUTED)

    # 2) استخراج بسمه تعالی — پایین‌تر از خط شماره سریال (y = 128)
    raw_lines = data.full_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    bismillah_text = None
    first_idx = next((i for i, ln in enumerate(raw_lines) if ln.strip()), None)
    if first_idx is not None and raw_lines[first_idx].replace(" ", "").replace("\u200c", "") == "بسمهتعالی":
        bismillah_text = raw_lines[first_idx].strip()
        raw_lines = raw_lines[first_idx + 1 :]
    while raw_lines and not raw_lines[0].strip():
        raw_lines.pop(0)

    if bismillah_text:
        bismillah_y = S(128)
        draw_centered_rtl_text(draw, CANVAS_W // 2, bismillah_y, bismillah_text, font_bismillah, INK_TEAL)
        bb = _rtl_bbox(draw, bismillah_text, font_bismillah, xy=(0, bismillah_y))
        divider_y = bb[3] + S(8)
        cx_mid = CANVAS_W // 2
        draw.line([(cx_mid - S(64), divider_y), (cx_mid - S(8), divider_y)], fill=GOLD_LINE, width=max(1, S(1.4)))
        draw.line([(cx_mid + S(8), divider_y), (cx_mid + S(64), divider_y)], fill=GOLD_LINE, width=max(1, S(1.4)))
        d = S(3.8)
        draw.polygon(
            [(cx_mid, divider_y - d), (cx_mid + d, divider_y), (cx_mid, divider_y + d), (cx_mid - d, divider_y)],
            fill=GOLD_LINE,
            outline=TEAL_DOT,
        )
        for ox in (-S(70), S(70)):
            r_pt = S(2.0)
            draw.ellipse([(cx_mid + ox - r_pt, divider_y - r_pt), (cx_mid + ox + r_pt, divider_y + r_pt)], fill=TEAL_DOT)
        body_top = divider_y + S(20)
    else:
        body_top = S(162)

    def _classify(line: str):
        stripped = line.strip()
        if not stripped:
            return "space"
        if stripped.startswith("گواهی ") and len(stripped) < 80:
            return "title"
        if "جناب آقای" in stripped or "سرکار خانم" in stripped:
            return "name"
        if "سید مجتبی" in stripped:
            return "attribution"
        if stripped.startswith("بدین") or stripped.startswith("بدين"):
            return "closing"
        if stripped.startswith("امید است"):
            return "wish"
        return "quote"

    def _layout_body(body_size: int):
        bs = S(body_size)
        quote_sz = max(S(11), bs - S(2))         # جمله اول و دوم کمی کوچک‌تر برای جا شدن جمله جدید
        name_sz = max(S(11), bs - S(3))          # سطر جناب آقای / سرکار خانم کوچک‌تر
        wish_sz = max(S(11), bs - S(2))          # جمله پایانی «امید است...»
        small_wish_sz = max(S(8), int(wish_sz * 0.56))  # (عجل الله تعالی فرجه) خیلی کوچک‌تر

        fonts = {
            "quote": _certificate_font("Regular", quote_sz),
            "attribution": _certificate_font("Bold", max(S(10), bs - S(5))),
            "title": _certificate_font("Bold", bs + S(8)),
            "name": _certificate_font("Bold", name_sz),
            "closing": _certificate_font("Medium", bs),
            "wish": _certificate_font("Medium", wish_sz),
        }
        bold_fonts = {
            "quote": _certificate_font("Bold", quote_sz),
            "attribution": _certificate_font("Bold", max(S(10), bs - S(5))),
            "title": _certificate_font("Bold", bs + S(8)),
            "name": _certificate_font("Bold", name_sz),
            "closing": _certificate_font("Bold", bs + S(7)),  # حدود ۷ واحد بزرگ‌تر از متن (برای درشت‌تر شدن می‌توانید S(8) یا S(9) بگذارید)
            "wish": _certificate_font("Bold", wish_sz),
        }
        small_fonts = {
            "quote": _certificate_font("Regular", max(S(8), int(quote_sz * 0.62))),
            "attribution": _certificate_font("Regular", max(S(8), int(bs * 0.58))),
            "title": _certificate_font("Regular", max(S(10), int(bs * 0.72))),
            "name": _certificate_font("Medium", max(S(9), int(name_sz * 0.78))),
            "closing": _certificate_font("Regular", max(S(8), int(bs * 0.62))),
            "wish": _certificate_font("Regular", small_wish_sz),
        }
        fills = {
            "quote": INK_BODY,
            "attribution": GOLD_ACCENT,
            "title": INK_TEAL,
            "name": INK_DARK,
            "closing": INK_DARK,
            "wish": INK_TEAL,
        }
        paddings = {
            "quote": S(8),
            "attribution": S(7),
            "title": S(13),
            "name": S(10),
            "closing": S(12),
            "wish": S(9),
        }
        heights = {
            k: _line_height(draw, bold_fonts[k] if k == "closing" else f, padding=paddings[k])
            for k, f in fonts.items()
        }
        space_h = max(S(5), int(heights["quote"] * 0.32))

        layout, total_h = [], 0
        for ln in raw_lines:
            kind = _classify(ln)
            if kind == "space":
                total_h += space_h
                layout.append(("space", None, None, None, None, None, space_h))
                continue
            font, bfont, sfont = fonts[kind], bold_fonts[kind], small_fonts[kind]
            fill, line_h = fills[kind], heights[kind]
            width = BODY_MAX_WIDTH - (S(16) if kind == "quote" else S(4))
            for runs in _wrap_rich_line_to_width(draw, ln.strip(), font, bfont, sfont, width):
                total_h += line_h
                layout.append((kind, runs, font, bfont, sfont, fill, line_h))
        return layout, total_h

    available_h = BODY_BOTTOM_LIMIT - body_top
    size = 19
    layout, total_h = [], 10**9
    while size >= 13:
        layout, total_h = _layout_body(size)
        if total_h <= available_h:
            break
        size -= 1

    while layout and layout[-1][0] == "space":
        total_h -= layout[-1][6]
        layout.pop()

    y = body_top + int(max(0, available_h - total_h) * 0.65)
    for kind, runs, font, bfont, sfont, fill, step in layout:
        if kind == "space":
            y += step
            continue
        if y + step > BODY_BOTTOM_LIMIT + S(6):
            break
        if kind == "attribution":
            plain = " ".join(txt for txt, _ in runs)
            _draw_left_rtl_text(draw, BODY_LEFT + S(16), y, plain, font, fill)
        else:
            # اگر بخواهید رتبه «عالی» هم به رنگ فیروزه‌ای عنوان درآید، bold_fill=INK_TEAL بگذارید
            draw_centered_rtl_rich_text(
                draw, CANVAS_W // 2, y, runs, font, bfont, sfont, fill, bold_fill=INK_DARK
            )
        y += step

    # 3) بخش امضاها
    active_signers = list(data.signers)[:3]
    if len(active_signers) == 1:
        anchors = [CANVAS_W // 2]
    elif len(active_signers) == 2:
        anchors = [S(325), S(875)]
    elif len(active_signers) == 3:
        anchors = [S(260), S(600), S(940)]
    else:
        anchors = []

    sig_box_max_w = S(320) if len(active_signers) <= 2 else S(240)
    sig_slot_h = S(102)
    text_start_y = SIGNER_ZONE_TOP + sig_slot_h + S(6)

    for idx, signer in enumerate(active_signers):
        if idx >= len(anchors):
            break
        anchor = anchors[idx]
        title_lines = [t.strip() for t in (signer.title or "").split("\n") if t.strip()]
        name = (signer.name or "").strip()
        name_h = _line_height(draw, font_sign_name, padding=S(5)) if name else 0
        title_line_h = _line_height(draw, font_sign_title, padding=S(4))

        if signer.sign_url:
            sig_img = safe_load_image(signer.sign_url)
            if sig_img:
                if not is_custom_bg:
                    sig_img = _prepare_signature_for_light_bg(sig_img)
                aspect = (sig_img.width / sig_img.height) if sig_img.height else 1.0
                new_h = sig_slot_h
                new_w = int(round(new_h * aspect))
                if new_w > sig_box_max_w:
                    new_w = sig_box_max_w
                    new_h = max(S(28), int(round(new_w / aspect))) if aspect else sig_slot_h
                sig_img = sig_img.resize((new_w, new_h), Image.Resampling.LANCZOS)
                sig_y = SIGNER_ZONE_TOP + (sig_slot_h - new_h)
                img.paste(sig_img, (anchor - new_w // 2, sig_y), sig_img if sig_img.mode == "RGBA" else None)

        y_cursor = text_start_y
        remaining = SIGNER_ZONE_BOTTOM - y_cursor
        while title_lines and (name_h + len(title_lines) * title_line_h) > remaining:
            title_lines.pop()

        if name:
            draw_centered_rtl_text(draw, anchor, y_cursor, name, font_sign_name, INK_TEAL)
            y_cursor += name_h
        for title_line in title_lines:
            draw_centered_rtl_text(draw, anchor, y_cursor, title_line, font_sign_title, INK_MUTED)
            y_cursor += title_line_h
    # 4) QR Code استعلام اصالت گواهی
    if data.verify_url:
        qr_size = S(88)
        qr_img = _make_certificate_qr(data.verify_url, qr_size)
        font_qr_label = _certificate_font("Medium", S(10))

        if len(active_signers) == 2:
            # دقیقاً وسطِ بین دو امضاکننده
            qr_cx = CANVAS_W // 2
            qr_y = SIGNER_ZONE_TOP + S(28)
        elif len(active_signers) == 1:
            # پایین-چپ در تعادل با امضای مرکزی
            qr_cx = S(215)
            qr_y = SIGNER_ZONE_TOP + S(28)
        else:
            # برای حالت بدون امضا یا ۳ امضا: زیر تاریخ و شماره سریال در بالا-راست
            qr_cx = CANVAS_W - META_RIGHT_INSET - (qr_img.width // 2)
            qr_y = S(132)

        img.paste(qr_img, (qr_cx - qr_img.width // 2, qr_y), qr_img)
        draw_centered_rtl_text(
            draw,
            qr_cx,
            qr_y + qr_img.height + S(6),
            "استعلام اصالت گواهی",
            font_qr_label,
            INK_MUTED,
        )
    img = img.convert("RGB").resize((OUT_W, OUT_H), Image.Resampling.LANCZOS)
    img_byte_arr = io.BytesIO()
    img.save(img_byte_arr, format="PNG", optimize=True)
    img_byte_arr.seek(0)
    return img_byte_arr

def _create_certificate_plate(width: int = 1200, height: int = 800) -> Image.Image:
    return _cached_certificate_plate(width, height).copy()


def _draw_left_rtl_text(draw, left_x: int, y: int, text: str, font, fill):
    if not text:
        return
    try:
        draw.text((left_x, y), text, font=font, fill=fill, direction="rtl", language="fa", anchor="lt")
    except Exception:
        draw.text((left_x, y), text, font=font, fill=fill, anchor="lt")


def _draw_right_rtl_text(draw, right_x: int, y: int, text: str, font, fill):
    if not text:
        return
    bb = _rtl_bbox(draw, text, font)
    text_w = bb[2] - bb[0]
    _draw_left_rtl_text(draw, right_x - text_w, y, text, font, fill)


# =====================================================================
# سیستم پیشرفته Rate Limiting و بلاک موقت IP بر پایه ردیس پروژه
# =====================================================================

# Pure ASGI rate limiter — avoids BaseHTTPMiddleware / call_next stream bugs
# (StaticFiles streaming + client disconnects no longer raise "No response returned")
class RateLimiterASGIMiddleware:
    def __init__(self, app):
        self.app = app

    @staticmethod
    def _client_ip(scope) -> str:
        header_map = {
            k.decode("latin-1").lower(): v.decode("latin-1")
            for k, v in scope.get("headers", [])
        }
        xff = header_map.get("x-forwarded-for")
        if xff:
            client_ip = xff.split(",")[0].strip()
        else:
            client = scope.get("client")
            client_ip = client[0] if client else "unknown_ip"

        if "127.0.0.1" in client_ip or client_ip in ["::1", "localhost", "::ffff:127.0.0.1"]:
            return "127.0.0.1"
        return client_ip

    @staticmethod
    def _is_sensitive_auth_path(path: str) -> bool:
        return path in {
            "/login",
            "/register",
            "/send-otp",
            "/verify-otp",
            "/reset-password",
            "/admin/login",
            "/auth/refresh",
            "/swagger-login",
            "/users/change-password",
        }

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        method = scope.get("method", "GET")
        path = scope.get("path", "") or "/"

        # Pass OPTIONS + static through natively (no response buffering).
        # /metrics is already gated to direct internal peers; do not 429 scrapes.
        # Bale delivers every update from a few server IPs; the webhook is guarded by its secret instead.
        if (
            method == "OPTIONS"
            or path.startswith("/static")
            or path.startswith("/webhook/bale")
            or path.rstrip("/") == "/metrics"
        ):
            await self.app(scope, receive, send)
            return

        client_ip = self._client_ip(scope)
        sensitive = self._is_sensitive_auth_path(path)

        origin = None
        for header_name, header_value in scope.get("headers") or []:
            if header_name == b"origin":
                try:
                    origin = header_value.decode("latin-1")
                except Exception:
                    origin = None
                break
        cors_headers = {
            "Access-Control-Allow-Credentials": "true",
            "Access-Control-Allow-Methods": "*",
            "Access-Control-Allow-Headers": "*",
        }
        if origin and origin in ALLOWED_ORIGINS:
            cors_headers["Access-Control-Allow-Origin"] = origin
            cors_headers["Vary"] = "Origin"
        else:
            cors_headers["Access-Control-Allow-Origin"] = ALLOWED_ORIGINS[0]

        try:
            if r_async is None:
                raise redis.RedisError("async redis client not initialized")

            block_key = f"blocked_ip:{client_ip}"
            is_blocked = await r_async.get(block_key)
            if is_blocked:
                ttl = await r_async.ttl(block_key)
                minutes_left = max(1, (ttl if ttl and ttl > 0 else BLOCK_DURATION) // 60)
                response = JSONResponse(
                    status_code=403,
                    content={"detail": f"دسترسی شما موقتاً مسدود شده است. لطفا {minutes_left} دقیقه دیگر تلاش کنید."},
                    headers=cors_headers,
                )
                await response(scope, receive, send)
                return

            path_suffix = path.strip("/").replace("/", "_") or "root"
            rate_key = f"rate_limit:{client_ip}:{path_suffix}"
            current_requests = await r_async.get(rate_key)

            route_max_limit = MAX_REQUESTS
            if path in [
                "/login",
                "/register",
                "/users/change-password",
                "/send-otp",
                "/verify-otp",
                "/reset-password",
                "/auth/refresh",
            ]:
                route_max_limit = 10
            elif path.endswith("/submissions") or path == "/submissions":
                route_max_limit = 10
            elif path in ["/admin/login", "/admin/stats"]:
                route_max_limit = 20

            request_count = 0
            if current_requests is not None:
                try:
                    request_count = int(current_requests)
                except (TypeError, ValueError):
                    await r_async.delete(rate_key)
                    request_count = 0

            if request_count >= route_max_limit:
                await r_async.setex(block_key, BLOCK_DURATION, "true")
                await r_async.delete(rate_key)
                response = JSONResponse(
                    status_code=429,
                    content={"detail": "تعداد درخواست‌های شما بیش از حد مجاز است! دسترسی شما به مدت ۱۵ دقیقه مسدود شد."},
                    headers=cors_headers,
                )
                await response(scope, receive, send)
                return

            if request_count == 0:
                await r_async.setex(rate_key, LIMIT_WINDOW, 1)
            else:
                await r_async.incr(rate_key)

        except redis.RedisError as e:
            logger.warning(f"Redis rate-limit error: {e}")
            if sensitive:
                response = JSONResponse(
                    status_code=503,
                    content={"detail": "سرویس موقتاً در دسترس نیست. لطفاً کمی بعد دوباره تلاش کنید."},
                    headers=cors_headers,
                )
                await response(scope, receive, send)
                return
        except Exception as e:
            logger.warning(f"Rate limiter unexpected error: {e}")
            if sensitive:
                response = JSONResponse(
                    status_code=503,
                    content={"detail": "سرویس موقتاً در دسترس نیست. لطفاً کمی بعد دوباره تلاش کنید."},
                    headers=cors_headers,
                )
                await response(scope, receive, send)
                return

        await self.app(scope, receive, send)


app.add_middleware(DownloadHeadersASGIMiddleware)
app.add_middleware(RateLimiterASGIMiddleware)

# Pure ASGI gauge — avoids BaseHTTPMiddleware / call_next stream bugs
# (StaticFiles streaming + client disconnects no longer raise "No response returned")
class InProgressRequestsASGIMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "") or "/"
        # Do not count Prometheus scrapes against worker load
        if path == "/metrics":
            await self.app(scope, receive, send)
            return

        HTTP_REQUESTS_IN_PROGRESS.inc()
        try:
            await self.app(scope, receive, send)
        finally:
            HTTP_REQUESTS_IN_PROGRESS.dec()


app.add_middleware(InProgressRequestsASGIMiddleware)
app.add_middleware(RequestTracingASGIMiddleware)


def _le_hex_ipv4(value: str) -> ipaddress.IPv4Address:
    return ipaddress.IPv4Address(int.from_bytes(bytes.fromhex(value), "little"))


def _docker_metrics_allowlist():
    """On-link private networks and default gateways from the container routing table.

    Docker published-port traffic is NATed to the bridge gateway, so the gateway
    is not a scrape peer. Prometheus on emtedad_network connects as its own address.
    """
    networks = []
    gateways = set()
    try:
        with open("/proc/net/route", encoding="ascii") as route_file:
            next(route_file, None)
            for line in route_file:
                fields = line.split()
                if len(fields) < 8:
                    continue
                dest_hex, gateway_hex, mask_hex = fields[1], fields[2], fields[7]
                if dest_hex == "00000000" and gateway_hex not in ("", "00000000"):
                    gateways.add(str(_le_hex_ipv4(gateway_hex)))
                    continue
                if gateway_hex != "00000000" or mask_hex in ("", "00000000"):
                    continue
                dest_ip = _le_hex_ipv4(dest_hex)
                mask_ip = _le_hex_ipv4(mask_hex)
                network = ipaddress.IPv4Network(f"{dest_ip}/{mask_ip}", strict=False)
                if network.is_private and not network.is_loopback and network.prefixlen >= 8:
                    networks.append(network)
    except OSError as exc:
        logger.warning(f"Could not read container routes for /metrics allowlist: {exc}")
    return networks, gateways


_METRICS_PROXY_HEADERS = (
    "x-forwarded-for",
    "x-forwarded-host",
    "forwarded",
    "origin",
)


class MetricsAccessASGIMiddleware:
    """Serve /metrics only to a direct peer on the Docker network.

    The TCP client address is used. X-Forwarded-For is ignored because it can be
    spoofed. Requests that carry proxy or browser Origin headers are rejected so
    the public Next.js /api rewrite cannot reach this route.
    """

    def __init__(self, app):
        self.app = app
        self._networks, self._gateways = _docker_metrics_allowlist()

    @staticmethod
    def _peer_ip(scope):
        client = scope.get("client")
        if not client or not client[0]:
            return None
        raw = str(client[0]).split("%", 1)[0]
        try:
            ip = ipaddress.ip_address(raw)
        except ValueError:
            return None
        mapped = getattr(ip, "ipv4_mapped", None)
        return mapped or ip

    def _is_direct_internal_peer(self, scope) -> bool:
        header_map = {
            key.decode("latin-1").lower(): value.decode("latin-1")
            for key, value in scope.get("headers", [])
        }
        if any(header_map.get(name) for name in _METRICS_PROXY_HEADERS):
            return False

        ip = self._peer_ip(scope)
        if ip is None:
            return False
        if ip.is_loopback:
            return True
        if not isinstance(ip, ipaddress.IPv4Address):
            return False
        if str(ip) in self._gateways:
            return False
        return any(ip in network for network in self._networks)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = (scope.get("path") or "/").rstrip("/") or "/"
        if path != "/metrics":
            await self.app(scope, receive, send)
            return

        if self._is_direct_internal_peer(scope):
            await self.app(scope, receive, send)
            return

        ip = self._peer_ip(scope)
        if ip is not None and (ip.is_loopback or ip.is_private):
            logger.info(f"Rejected /metrics scrape from {ip}")
        response = Response(status_code=403, content=b"Forbidden", media_type="text/plain")
        await response(scope, receive, send)


app.add_middleware(MetricsAccessASGIMiddleware)

# =====================================================================
# بخش دوم فایل main.py: روت‌های احراز هویت، مسابقات، سوالات و کارنامه
# =====================================================================
# 🌟 اندپوینت مفقود شده برای لود داینامیک استان‌ها و شهرها از دیتابیس جدید
@app.get("/cities", response_model=List[schemas.City])
def get_cities(
    parents_only: Optional[bool] = False, 
    parent_id: Optional[int] = None, 
    db: Session = Depends(database.get_db)
):
    query = db.query(models.City)
    
    # اگر فرانت‌ند فقط استان‌ها را بخواهد
    if parents_only:
        query = query.filter(models.City.parent_id == None)
    # اگر فرانت‌ند شهرهای یک استان خاص را بخواهد
    elif parent_id:
        query = query.filter(models.City.parent_id == parent_id)
        
    return query.all()

# =====================================================================
# کدهای مدیریت پیامک و OTP (ذخیره در کانکشن Redis اصلی پروژه)
# =====================================================================
class OTPRequest(BaseModel):
    phone_number: str = Field(..., strip_whitespace=True)

    @field_validator("phone_number", mode="before")
    @classmethod
    def convert_otp_request_digits(cls, value):
        if not value:
            return value
        trans_table = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
        return str(value).translate(trans_table).strip()

    @field_validator("phone_number")
    @classmethod
    def validate_otp_request_phone(cls, value: str):
        if not re.match(r"^09\d{9}$", value):
            raise ValueError("شماره موبایل باید با ۰۹ شروع شود و ۱۱ رقم باشد.")
        return value

class OTPVerify(BaseModel):
    phone_number: str = Field(..., pattern=r"^09\d{9}$")
    code: str = Field(..., min_length=5, max_length=5, pattern=r"^\d{5}$")

    @field_validator("phone_number", "code", mode="before")
    @classmethod
    def convert_otp_digits(cls, value):
        if not value:
            return value
        trans_table = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
        return str(value).translate(trans_table)

@app.post("/send-otp", tags=["Auth"])
def send_otp(payload: OTPRequest, background_tasks: BackgroundTasks):
    mobile = fa_to_en_digits(payload.phone_number)
    
    # ۱. تولید کد ۵ رقمی کاملاً تصادفی
    otp_code = str(random.randint(10000, 99999))
    
    try:
        # ۲. ذخیره در ردیس با استفاده از کانکشن r موجود در خود main.py (انقضا: ۱۲۰ ثانیه)
        r.setex(f"otp:{mobile}", 120, otp_code)
    except Exception as e:
        logger.error(f"Redis OTP Error: {e}")
        raise HTTPException(status_code=500, detail="خطا در ارتباط با حافظه موقت (ردیس).")
        
    # ۳. ساخت متن و ارسال پیامک از طریق سرویس TSMS
    text = f"سامانه مسابقات امتداد امام\nکد تایید شما: {otp_code}\nاز در اختیار گذاشتن این کد به دیگران خودداری کنید."
    # Offload sync TSMS HTTP call so the event loop / worker returns immediately
    background_tasks.add_task(
        sms_service.send_sms,
        receiver_mobile=mobile,
        message_text=text,
    )
    return {"message": "کد تایید با موفقیت پیامک شد."}

@app.post("/verify-otp", tags=["Auth"])
def verify_otp(payload: OTPVerify):
    mobile = fa_to_en_digits(payload.phone_number)
    
    # واکشی کد ذخیره شده در ردیس
    stored_code = r.get(f"otp:{mobile}")
    if not stored_code:
        raise HTTPException(status_code=400, detail="کد تایید منقضی شده یا وجود ندارد. لطفا مجددا درخواست دهید.")
        
    if stored_code != fa_to_en_digits(payload.code):
        raise HTTPException(status_code=400, detail="کد تایید وارد شده اشتباه است.")
        
    # 🌟 در صورت موفقیت، کد را می‌سوزانیم تا دوباره استفاده نشود
    r.delete(f"otp:{mobile}")
    return {"message": "شماره موبایل تایید شد."}

class PasswordReset(BaseModel):
    phone_number: str = Field(..., strip_whitespace=True)
    otp_code: str = Field(..., min_length=5, max_length=5, pattern=r"^\d{5}$")
    new_password: str = Field(..., min_length=8, max_length=128)

    @field_validator("phone_number", "otp_code", "new_password", mode="before")
    @classmethod
    def convert_reset_digits(cls, value):
        if not value:
            return value
        trans_table = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
        return str(value).translate(trans_table)

    @field_validator("phone_number")
    @classmethod
    def validate_reset_phone(cls, value: str):
        if not re.match(r"^09\d{9}$", value):
            raise ValueError("شماره موبایل باید با ۰۹ شروع شود و ۱۱ رقم باشد.")
        return value

    @field_validator("new_password")
    @classmethod
    def validate_reset_password(cls, value: str):
        if len(value) < 8:
            raise ValueError("رمز عبور باید حداقل ۸ کاراکتر باشد.")
        return value

@app.post("/reset-password", tags=["Auth"])
def reset_password_with_otp(payload: PasswordReset, db: Session = Depends(database.get_db)):
    mobile = fa_to_en_digits(payload.phone_number)
    
    # ۱. بررسی صحت کد تایید (OTP)
    stored_code = r.get(f"otp:{mobile}")
    if not stored_code or stored_code != fa_to_en_digits(payload.otp_code):
        raise HTTPException(status_code=400, detail="کد تایید اشتباه یا منقضی شده است.")
        
    # ۲. پیدا کردن کاربر در دیتابیس
    user = db.query(models.User).filter(models.User.phone_number == mobile).first()
    if not user:
        raise HTTPException(status_code=404, detail="کاربری با این شماره یافت نشد.")
        
    # ۳. تغییر رمز عبور (طول رمز در PasswordReset اعتبارسنجی شده است)
    user.password = auth.get_password_hash(fa_to_en_digits(payload.new_password))
    db.commit()
    
    # ۴. سوزاندن کد تایید تا دیگر قابل استفاده نباشد
    r.delete(f"otp:{mobile}")
    
    return {"message": "رمز عبور با موفقیت تغییر کرد. اکنون میتوانید وارد شوید."}

@app.post("/register", response_model=schemas.User)
def register(user: schemas.UserCreate, db: Session = Depends(database.get_db)):
    # یکدست‌سازی شماره تلفن و رمز عبور به اعداد انگلیسی
    user.phone_number = fa_to_en_digits(user.phone_number)
    user.password = fa_to_en_digits(user.password)

    if len(user.password) < 6:
        raise HTTPException(
            status_code=400, 
            detail="خطای امنیتی: رمز عبور انتخاب شده بسیار کوتاه است. حداقل طول مجاز ۶ کاراکتر می‌باشد."
        )
    
    db_user = db.query(models.User).filter(models.User.phone_number == user.phone_number).first()
    if db_user:
        raise HTTPException(status_code=400, detail="شماره قبلاً ثبت شده")
        
    db_user_national = db.query(models.User).filter(models.User.national_id == user.national_id).first()
    if db_user_national:
        raise HTTPException(status_code=400, detail="کد ملی قبلاً ثبت شده")

    db_city = db.query(models.City).filter(models.City.id == user.city_id).first()
    if not db_city:
        raise HTTPException(status_code=400, detail="شهر انتخاب شده معتبر نیست.")
        
    # هش کردن رمز عبور و ساخت کاربر بر اساس فیلدهای جدید (حذف جنسیت و استان متنی)
    hashed_pwd = auth.get_password_hash(user.password)
    max_wallet_attempts = 3
    for attempt in range(max_wallet_attempts):
        db_model_user = models.User(
            first_name=user.first_name,
            last_name=user.last_name,
            phone_number=user.phone_number,
            wallet_code=generate_unique_wallet_code(db),
            password=hashed_pwd,
            national_id=user.national_id,
            is_iranian=user.is_iranian,
            city_id=user.city_id,
            birth_date=user.birth_date,
            gender=user.gender
        )
        db.add(db_model_user)
        try:
            db.commit()
        except IntegrityError as e:
            db.rollback()
            # The unique index is the real guarantee when two registrations draw the same code.
            if "wallet_code" in str(e.orig) and attempt < max_wallet_attempts - 1:
                continue
            raise
        db.refresh(db_model_user)
        return db_model_user

@app.post("/login")
def login(login_data: schemas.UserLogin, db: Session = Depends(database.get_db)):
    login_data.phone_number = fa_to_en_digits(login_data.phone_number)
    login_data.password = fa_to_en_digits(login_data.password)
    
    # ۱. پیدا کردن کاربر از روی شماره تلفن
    user = db.query(models.User).filter(models.User.phone_number == login_data.phone_number).first()
    if not user or not auth.verify_password(login_data.password, user.password):
        raise HTTPException(status_code=401, detail="شماره یا رمز عبور اشتباه است")
        
    # 🔒 ۲. سنگر تفکیک نقش‌ها (برطرف کردن باگ):
    # اگر این کاربر در جدول مستقل admins رکوردی فعال دارد، اجازه ورود از درگاه عادی را به او نده
    if user.admin and user.admin.is_active == 1:
        raise HTTPException(
            status_code=403, 
            detail="خطای دسترسی: حساب شما سطح دسترسی مدیریت دارد. لطفا از درگاه اختصاصی ادمین وارد شوید!"
        )
        
    # ۳. صدور توکن استاندارد برای کاربر عادی (is_admin همیشه False پلمپ می‌شود)
    token = auth.create_access_token(data={
        "sub": user.phone_number,
        "is_admin": False
    })
    refresh = auth.create_refresh_token(data={"sub": user.phone_number})
    
    return {
        "access_token": token,
        "refresh_token": refresh,
        "token_type": "bearer",
        "is_admin": False,
    }

@app.post("/swagger-login", tags=["System"], include_in_schema=False)
def login_for_swagger(form_data: OAuth2PasswordRequestForm = Depends(), db: Session = Depends(database.get_db)):
    """این اندپوینت کاملاً مخفی است و فقط برای دکمه Authorize سواگر کار می‌کند"""
    # سواگر شماره تلفن را به صورت خودکار درون فیلد username قرار می‌دهد
    user = db.query(models.User).filter(models.User.phone_number == form_data.username).first()
    
    if not user or not auth.verify_password(form_data.password, user.password):
        raise HTTPException(status_code=400, detail="شماره موبایل یا رمز عبور اشتباه است")
        
    # صدور توکن با تشخیص اتوماتیک ادمین بودن
    token = auth.create_access_token(data={
        "sub": user.phone_number, 
        "is_admin": True if (user.admin and user.admin.is_active == 1) else False
    })
    
    return {"access_token": token, "token_type": "bearer"}

def _sync_contest_statuses(db: Session) -> List[int]:
    """انتقال خودکار وضعیت مسابقات بر اساس زمان؛ فقط در صورت تغییر واقعی commit می‌شود."""
    now = utc_now()

    # ۱. فعال‌سازی خودکار مسابقاتی که زمان شروع آن‌ها رسیده
    activated = db.execute(
        update(models.Contest)
        .where(
            models.Contest.status == "upcoming",
            models.Contest.start_time.isnot(None),
            models.Contest.start_time <= now,
        )
        .values(status="active")
        .returning(models.Contest.id)
    ).scalars().all()

    # ۲. پایان خودکار مسابقاتی که زمان اتمام آن‌ها فرا رسیده است
    finished = db.execute(
        update(models.Contest)
        .where(
            models.Contest.status == "active",
            models.Contest.end_time.isnot(None),
            models.Contest.end_time <= now,
        )
        .values(status="finished")
        .returning(models.Contest.id)
    ).scalars().all()

    changed_ids = sorted(set(activated) | set(finished))
    if not changed_ids:
        db.rollback()
        return []

    db.commit()
    for contest_id in changed_ids:
        _invalidate_contest_caches(contest_id)
    return changed_ids


@app.get("/contests", response_model=List[schemas.ContestListItem])
def get_all_contests(status: Optional[str] = None, db: Session = Depends(database.get_db), current_user: models.User = Depends(auth.get_current_user)):
    """دریافت لیست مسابقات - فیلتر کامل و قطعی مسابقات حذف شده (Soft Deleted)"""
    # فیکس: واکشی امن و برگرداندن دیتای نهایی فیلتر شده (با سیستم کش ردیس)
    cache_key = f"cache:contests:all:{status or 'all'}"
    cached_data = r.get(cache_key)
    if cached_data:
        try:
            return json.loads(cached_data)
        except Exception as e:
            logger.error(f"Silent failure intercepted: {e}")

    # Cache miss only (TTL 30s): status transitions are at most one cache lifetime late.
    _sync_contest_statuses(db)

    query = db.query(models.Contest).filter(models.Contest.deleted_at == None)
    if status:
        query = query.filter(models.Contest.status == status)
        
    results = query.all()
    
    # ذخیره در کش ردیس (مدت زمان ۳۰ ثانیه) — بدون sms_message
    try:
        payload = [
            schemas.ContestListItem.model_validate(c).model_dump(mode="json")
            for c in results
        ]
        r.setex(cache_key, 30, json.dumps(payload, default=str))
        return payload
    except Exception as e:
        print(f"Cache save error: {e}")
        return results

@app.get("/contests/{contest_id}")
def get_contest_detail(
    contest_id: int, 
    request: Request,
    db: Session = Depends(database.get_db), 
    current_user: Optional[models.User] = Depends(get_current_user_optional)
):
    cors_headers = _cors_headers_for_request(request)
    
    cache_key = f"cache:contest:{contest_id}:detail:v2"
    cached_payload = _cache_get_json(cache_key)

    if cached_payload is not None:
        content = dict(cached_payload)
        # Never serve a stale clock from Redis
        content["server_now"] = iso_utc(utc_now())
        # certificate_details is admin-only — never stored in the shared cache
        content["certificate_details"] = None
        content.pop("sms_message", None)
        if current_user and current_user.admin and current_user.admin.is_active == 1:
            contest = db.query(models.Contest).filter(models.Contest.id == contest_id).first()
            cert = _contest_certificate(contest) if contest else None
            if cert:
                content["certificate_details"] = _certificate_admin_payload(cert)
            if contest:
                content["sms_message"] = contest.sms_message
        return JSONResponse(status_code=200, headers=cors_headers, content=content)

    contest = db.query(models.Contest).filter(models.Contest.id == contest_id).first()
    if not contest:
        return JSONResponse(status_code=404, content={"detail": "مسابقه یافت نشد"}, headers=cors_headers)
    
    time_limit_minutes = 10
    if contest.max_time:
        time_limit_minutes = contest.max_time.hour * 60 + contest.max_time.minute
        
    attachments = db.query(models.Attachment).filter(models.Attachment.contest_id == contest_id).all()
    file_url = ""
    for attach in attachments:
        if attach.file_type == "pdf":
            file_url = attach.file_url
            break
            
    db_awards = db.query(models.AwardContest).filter(models.AwardContest.contest_id == contest_id).all()
    awards_data = []
    for ac in db_awards:
        if ac.award:
            awards_data.append({"rank": ac.number, "title": ac.award.title})
        
    certificate_type = "none"
    cert_payload = None
    
    cert = _contest_certificate(contest)
    if cert:
        if _certificate_enabled(cert):
            certificate_type = "general"
            if "عالی" in cert.title: certificate_type = "excellent"
            elif "خیلی خوب" in cert.title: certificate_type = "very_good"
            elif "خوب" in cert.title: certificate_type = "good"
        
        # 🔒 لایه امنیت: جزئیات امضاها و تصاویر گواهی فقط برای ادمین معتبر لود می‌شود
        # A disabled certificate keeps its template so re-enabling restores it.
        if current_user and current_user.admin and current_user.admin.is_active == 1:
            cert_payload = _certificate_admin_payload(cert)
        
    public_payload = {
        "id": contest.id,
        "title": contest.title,
        "description": contest.description,
        "image_url": contest.image_url,
        "poster_url": contest.poster_url,
        "video_url": contest.video_url,
        "audio_url": contest.audio_url,
        "status": contest.status,
        "start_time": iso_utc(contest.start_time),
        "end_time": iso_utc(contest.end_time),
        "question_limit": contest.question_limit,
        "time_limit": time_limit_minutes,
        "file_url": file_url,
        "awards": awards_data,
        "certificate_type": certificate_type,
        "certificate_details": None,  # never put admin-only data in shared Redis
        "success_message": contest.success_message,
        "failure_message": contest.failure_message,
        # sms_message is admin-only — never put in shared Redis
    }
    _cache_set_json(cache_key, public_payload, CACHE_TTL_CONTEST_DETAIL)

    response_content = dict(public_payload)
    response_content["server_now"] = iso_utc(utc_now())
    response_content["certificate_details"] = cert_payload
    if current_user and current_user.admin and current_user.admin.is_active == 1:
        response_content["sms_message"] = contest.sms_message
    return JSONResponse(status_code=200, headers=cors_headers, content=response_content)

_PIN_LAST_OPTION_RE = re.compile(
    r"(همه[\u200c\s]*ی?[\s]+موارد|تمامی?[\s]+موارد|هیچ[\u200c\s]*(کدام|یک))"
)
_POSITIONAL_OPTION_RE = re.compile(
    r"(گزینه[\u200c\s]*های?[\s]*(الف|ب|ج|د|[1-4]|[۱-۴])|(الف|ب|ج|د)[\s]+و[\s]+(الف|ب|ج|د)|هر[\s]+دو[\s]*(گزینه|مورد))"
)


def _shuffle_question_options(options: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    ordered = sorted(options, key=lambda option: option["id"])
    if any(_POSITIONAL_OPTION_RE.search(opt["title"] or "") for opt in ordered):
        return ordered

    pinned_last = []
    normal = []
    for opt in ordered:
        if _PIN_LAST_OPTION_RE.search(opt["title"] or ""):
            pinned_last.append(opt)
        else:
            normal.append(opt)

    random.shuffle(normal)
    return normal + pinned_last

@app.get("/contests/{contest_id}/questions", response_model=List[schemas.RandomizedQuestion])
def get_questions_list(
    contest_id: int, 
    db: Session = Depends(database.get_db),
    current_user: models.User = Depends(auth.get_current_user)
):
    contest = db.query(models.Contest).filter(models.Contest.id == contest_id).first()
    if not contest:
        raise HTTPException(status_code=404, detail="مسابقه یافت نشد")
        
    # ۱. گارد امنیتی: بررسی شرکت قبلی کاربر (استثنا برای ادمین‌ها جهت تست مکرر)
    existing_subscription = db.query(models.Subscription).filter(
        models.Subscription.user_id == current_user.id,
        models.Subscription.contest_id == contest_id
    ).first()

    # User model has no is_admin/role attrs — use admins relation
    is_admin_user = bool(current_user.admin and current_user.admin.is_active == 1)

    if existing_subscription and not is_admin_user:
        raise HTTPException(
            status_code=403, 
            detail="شما قبلاً در این آزمون شرکت کرده‌اید و مجاز به ورود مجدد نیستید!"
        )

    # 🌟 قفل امنیتی آنی: ثبت رکورد شروع اولیه در دیتابیس تا در صورت بسته شدن مینی‌اپ (کلیک روی ضربدر) یا خروج، امکان شرکت مجدد وجود نداشته باشد
    active_sub = existing_subscription
    if not existing_subscription and not is_admin_user:
        initial_sub = models.Subscription(
            user_id=current_user.id,
            contest_id=contest_id,
            score=0,
            is_left=1
        )
        db.add(initial_sub)
        db.commit()
        db.refresh(initial_sub)
        active_sub = initial_sub
    elif is_admin_user and existing_subscription:
        active_sub = existing_subscription
        
    # ۲. واکشی سوالات حذف‌نشده و فعال
    all_questions = db.query(models.Question).filter(
        models.Question.contest_id == contest_id, 
        models.Question.is_active == 1,
        models.Question.deleted_at == None
    ).all()
    
    # انتخاب تصادفی سوالات بر اساس حد مجاز مسابقه
    limit = contest.question_limit or 15
    selected_questions = random.sample(all_questions, min(len(all_questions), limit))

    # Lock assigned set in DB so submit + recalculate share the same denominator.
    if active_sub:
        if is_admin_user:
            # Admins may retake: replace prior assignment with this draw.
            old_sq = db.query(models.SubscriptionQuestions).filter(
                models.SubscriptionQuestions.subscription_id == active_sub.id
            ).all()
            for eq in old_sq:
                db.query(models.SubscriptionAnswer).filter(
                    models.SubscriptionAnswer.subscription_question_id == eq.id
                ).delete()
            db.query(models.SubscriptionQuestions).filter(
                models.SubscriptionQuestions.subscription_id == active_sub.id
            ).delete()
            db.flush()

        already = db.query(models.SubscriptionQuestions).filter(
            models.SubscriptionQuestions.subscription_id == active_sub.id,
            models.SubscriptionQuestions.deleted_at == None,
        ).count()
        if already == 0:
            db.execute(
                insert(models.SubscriptionQuestions),
                [
                    {
                        "subscription_id": active_sub.id,
                        "question_id": q.id,
                        "number": idx + 1,
                    }
                    for idx, q in enumerate(selected_questions)
                ],
            )
            db.commit()

    processed_questions = []
    
    for q in selected_questions:
        # 🌟 شاه‌کلید امنیت: پاکسازی و خالص‌سازی گزینه‌ها
        # فقط ID و Title استخراج می‌شوند و فیلد is_correct به هیچ‌عنوان پاس داده نمی‌شود.
        options = [
            {"id": ans.id, "title": ans.title} 
            for ans in q.answers 
            if ans.deleted_at is None
        ]
        # Temporary: keep insertion order. "Options A and B are correct" assumes this order.
        # random.shuffle(options)
        options = _shuffle_question_options(options)
        
        processed_questions.append({
            "id": q.id,
            "title": q.title,
            "description": q.description,
            "shuffled_options": options
        })
        
    return processed_questions

@app.post("/contests", response_model=schemas.Contest)
def create_new_contest(contest: schemas.ContestCreate, db: Session = Depends(database.get_db), current_admin: models.User = Depends(require_admin)):
    minutes = contest.time_limit or 10
    max_time_obj = time(hour=minutes // 60, minute=minutes % 60)

    db_contest = models.Contest(
        title=contest.title,
        description=contest.description,
        image_url=contest.image_url,
        poster_url=contest.poster_url,
        video_url=contest.video_url,
        audio_url=contest.audio_url,
        max_time=max_time_obj,
        start_time=to_utc_naive(contest.start_time),
        end_time=to_utc_naive(contest.end_time),
        status=contest.status,
        question_limit=contest.question_limit,
        success_message=contest.success_message,
        failure_message=contest.failure_message,
        sms_message=contest.sms_message,
    )
    db.add(db_contest)
    db.commit()
    db.refresh(db_contest)

    # 🌟 مدیریت رابطه‌ای جوایز بر اساس جدول مستقل Awards و ستون number
    if contest.award:
        try:
            awards_list = json.loads(contest.award)
            for aw in awards_list:
                rank_num = int(aw.get('rank', 1))
                award_title = aw.get('title', '').strip()
                if not award_title: continue
                
                # الف) چک کردن یا ساختن عنوان جایزه در جدول اصلی awards
                db_award = db.query(models.Award).filter(models.Award.title == award_title).first()
                if not db_award:
                    db_award = models.Award(title=award_title)
                    db.add(db_award)
                    db.commit()
                    db.refresh(db_award)
                
                # ب) چفت کردن جایزه به مسابقه در جدول واسط با ستون اختصاصی number
                db_award_contest = models.AwardContest(
                    contest_id=db_contest.id,
                    award_id=db_award.id,
                    number=rank_num
                )
                db.add(db_award_contest)
        except Exception as e:
            print(f"⚠️ خطا در ساخت اولیه جوایز: {e}")

    if contest.file_url:
        db_attachment = models.Attachment(contest_id=db_contest.id, file_name="جزوه راهنمای دوره", file_url=contest.file_url, file_type="pdf", file_size=0)
        db.add(db_attachment)

    if contest.certificate_type and contest.certificate_type != 'none':
        type_labels = {"excellent": "عالی", "very_good": "خیلی خوب", "good": "خوب"}
        label = type_labels.get(contest.certificate_type, "عمومی")
        db_certificate = models.Certificate(contest_id=db_contest.id, title=f"گواهی {label} - دوره {contest.title}", content="بدین‌وسیله گواهی می‌شود...", is_active=1)
        db.add(db_certificate)

    db.commit()
    db.refresh(db_contest)
    invalidate_contest_list_cache()
    return db_contest


QUESTION_EDITABLE_STATUSES = {"upcoming", "draft"}


def _assert_contest_questions_editable(contest: models.Contest) -> None:
    """Questions may be mutated only while the contest is still draft or upcoming."""
    if getattr(contest, "status", None) not in QUESTION_EDITABLE_STATUSES:
        raise HTTPException(
            status_code=400,
            detail="این مسابقه شروع شده یا پایان یافته است؛ تنها سوالات مسابقاتی که در حالت «پیش‌نویس» یا «به زودی» هستند قابل ویرایش می‌باشند.",
        )


@app.post("/contests/{contest_id}/questions", response_model=schemas.Question)
def add_question_to_contest(
    contest_id: int, 
    payload: dict, # 🌟 ورودی منعطف برای هضم فرمت فرانت‌ند و شکستن قفل ۴۲۲
    db: Session = Depends(database.get_db),
    current_admin: models.User = Depends(require_admin)
):
    contest = db.query(models.Contest).filter(models.Contest.id == contest_id).first()
    if not contest:
        raise HTTPException(status_code=404, detail="مسابقه یافت نشد")
    _assert_contest_questions_editable(contest)

    # ۱. استخراج عنوان و توضیحات سوال از دکشنری
    question_title = payload.get("title", payload.get("text", "")).strip()
    if not question_title:
        raise HTTPException(status_code=400, detail="متن صورت سوال نمی‌تواند خالی باشد")
        
    question_desc = payload.get("description", "")
    
    # ۲. ایجاد و ثبت صورت سوال
    db_question = models.Question(
        title=question_title,
        description=question_desc,
        contest_id=contest_id
    )
    db.add(db_question)
    db.commit()
    db.refresh(db_question)
    
    # ۳. پردازش و چسباندن گزینه‌ها بر اساس دیتای دریافتی
    if "answers" in payload and isinstance(payload["answers"], list):
        for ans in payload["answers"]:
            db_answer = models.Answer(
                question_id=db_question.id,
                title=ans.get("title", ""),
                is_correct=int(ans.get("is_correct", 0))
            )
            db.add(db_answer)
    else:
        # هندل کردن فرمت گزینه‌های تخت فرانت‌ند (۱ تا ۴)
        correct_opt = int(payload.get("correct_option", 1))
        options_list = [
            payload.get("option_1"),
            payload.get("option_2"),
            payload.get("option_3"),
            payload.get("option_4")
        ]
        for idx, opt_text in enumerate(options_list):
            if opt_text is not None:
                db_ans = models.Answer(
                    question_id=db_question.id,
                    title=str(opt_text).strip(),
                    is_correct=1 if (idx + 1) == correct_opt else 0
                )
                db.add(db_ans)
    
    db.commit()
    db.refresh(db_question) # 🌟 لود شدن خودکار تمام گزینه‌های جدید در شیء اصلی
    
    # ۴. 🌟 بازگرداندن مدل استاندارد دیتابیس که کاملاً توسط response_model معتبرسازی می‌شود
    return db_question

@app.post("/upload")
async def upload_file(
    file: UploadFile = File(...),
    current_admin: models.User = Depends(require_admin)
):
    import uuid # 🌟 ایمپورت محلی برای رفع تداخل با کلاس UUID دیتابیس
    import shutil, os, re
    
    try:
        # ۱. بررسی نوع فایل (پسوند سخت‌گیرانه؛ MIME فقط کمکی است)
        allowed_mimes = {
            "image/jpeg", "image/png", "image/webp", "application/pdf",
            "audio/mpeg", "audio/wav", "audio/ogg", "audio/mp4",
            "audio/x-wav", "audio/wave", "audio/x-m4a", "audio/aac",
        }
        allowed_extensions = {
            ".jpg", ".jpeg", ".png", ".webp", ".pdf",
            ".mp3", ".wav", ".ogg", ".m4a", ".aac",
        }
        blocked_extensions = {
            ".svg", ".html", ".htm", ".js", ".mjs", ".exe", ".sh", ".bat",
            ".cmd", ".php", ".asp", ".aspx", ".jsp", ".cgi",
        }
        mime_to_ext = {
            "image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp",
            "application/pdf": ".pdf",
            "audio/mpeg": ".mp3", "audio/wav": ".wav", "audio/x-wav": ".wav",
            "audio/wave": ".wav", "audio/ogg": ".ogg", "audio/mp4": ".m4a",
            "audio/x-m4a": ".m4a", "audio/aac": ".aac",
        }

        # ۲. بررسی حجم فایل (فیکس شده برای نسخه‌های جدید FastAPI)
        file_size = getattr(file, "size", 0)
        if file_size == 0:
            file.file.seek(0, 2)
            file_size = file.file.tell()
            file.file.seek(0)
        
        if file_size > 30 * 1024 * 1024:
            raise HTTPException(status_code=400, detail="حجم فایل نباید بیشتر از 30 مگابایت باشد.")

        # ۳. ایمن‌سازی نام فایل و استخراج فرمت
        original_filename = file.filename or "unknown.jpg"
        safe_filename = re.sub(r'[^a-zA-Z0-9.\-]', '', os.path.basename(original_filename))
        file_ext = os.path.splitext(safe_filename)[1].lower()
        content_type = (file.content_type or "").lower()

        if file_ext in blocked_extensions:
            raise HTTPException(status_code=400, detail="فرمت فایل غیرمجاز است.")

        # Missing/odd filenames: map ONLY from an allowlisted MIME — never invent from "image/*"
        if not file_ext:
            file_ext = mime_to_ext.get(content_type, "")

        if file_ext not in allowed_extensions:
            raise HTTPException(status_code=400, detail="فرمت فایل غیرمجاز است.")

        # If client sent a MIME, it must match the allowlist (do not trust alone)
        if content_type and content_type not in allowed_mimes:
            raise HTTPException(status_code=400, detail="فرمت فایل غیرمجاز است.")

        # ۴. ساخت نام یکتا و مسیر فایل
        unique_filename = f"{uuid.uuid4().hex}{file_ext}"
        UPLOAD_DIR = "static/uploads"
        if not os.path.exists(UPLOAD_DIR):
            os.makedirs(UPLOAD_DIR)
        file_path = os.path.join(UPLOAD_DIR, unique_filename)

        # ۵. ذخیره روی هارد سرور
        with open(file_path, "wb") as buffer:
            shutil.copyfileobj(file.file, buffer)
            
        BACKEND_URL = os.getenv("BACKEND_URL", "http://127.0.0.1:8000")
        return {"url": f"{BACKEND_URL}/static/uploads/{unique_filename}"}
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Upload Error: {e}\n{traceback.format_exc()}")
        raise HTTPException(status_code=500, detail="خطا در پردازش فایل. لطفاً دوباره تلاش کنید.")

CACHE_TTL_CONTEST_DETAIL = 3600  # safety net; primary freshness via invalidation
CACHE_TTL_ANALYTICS = 600
CACHE_TTL_LEADERBOARD = 60


def _cache_get_json(key: str) -> Optional[Any]:
    try:
        raw = r.get(key)
        if not raw:
            return None
        return json.loads(raw)
    except (redis.RedisError, TypeError, ValueError) as e:
        logger.warning(f"Redis cache get failed for {key}: {e}")
        return None


def _cache_set_json(key: str, value: Any, ttl: int) -> None:
    try:
        r.setex(key, ttl, json.dumps(jsonable_encoder(value)))
    except (redis.RedisError, TypeError, ValueError) as e:
        logger.warning(f"Redis cache set failed for {key}: {e}")


def _invalidate_contest_caches(contest_id: int) -> None:
    """Drop contest-scoped landing caches after writes."""
    keys = [
        f"cache:contest:{contest_id}:detail",
        f"cache:contest:{contest_id}:detail:v2",
        f"cache:contest:{contest_id}:analytics",
        f"cache:contest:{contest_id}:analytics:v2",
        f"cache:leaderboard:{contest_id}",
        "cache:contests:all:all",
        "cache:contests:all:active",
        "cache:contests:all:upcoming",
        "cache:contests:all:finished",
        "cache:contests:all:draft",
    ]
    try:
        r.delete(*keys)
    except redis.RedisError as e:
        logger.warning(f"Redis contest cache invalidation failed for {contest_id}: {e}")


def _subscription_time_taken_seconds(time_left) -> int:
    if not time_left:
        return 0
    try:
        if hasattr(time_left, "hour"):
            return (time_left.hour * 3600) + (time_left.minute * 60) + time_left.second
        if hasattr(time_left, "total_seconds"):
            return int(time_left.total_seconds())
        return int(time_left)
    except Exception:
        return 0


def _build_contest_leaderboard(db: Session, contest_id: int) -> List[Dict[str, Any]]:
    subscriptions = (
        db.query(models.Subscription)
        .filter(
            models.Subscription.contest_id == contest_id,
            models.Subscription.deleted_at == None,
        )
        .options(joinedload(models.Subscription.user))
        .all()
    )

    results: List[Dict[str, Any]] = []
    for sub in subscriptions:
        if not sub.user or sub.user.deleted_at is not None:
            continue

        time_taken_seconds = _subscription_time_taken_seconds(sub.time_left)
        national_id = sub.user.national_id or "****"
        last_four_digits = national_id[-4:] if len(national_id) >= 4 else national_id
        score_val = sub.score if sub.score is not None else 0

        results.append({
            "id": sub.id,
            "user_id": str(sub.user_id),
            "name": f"{sub.user.first_name} {sub.user.last_name or ''}".strip(),
            "score": score_val,
            "time": time_taken_seconds,
            "time_taken": time_taken_seconds,
            "last_four_id": last_four_digits,
            "updated_at": sub.updated_at.isoformat() if sub.updated_at else None,
            "_updated_at_sort": sub.updated_at or sub.created_at or datetime.min,
        })

    # TODO: Temporary bypass for time_taken — FCFS by submit completion (updated_at)
    # results.sort(key=lambda x: (-x["score"], x["time_taken"]))
    # Ordering must stay identical to _get_user_contest_ranks so profile ranks match this list.
    results.sort(key=lambda x: (-x["score"], x["_updated_at_sort"], x["id"]))
    for idx, item in enumerate(results):
        item["rank"] = idx + 1
        item.pop("_updated_at_sort", None)
    return results


def _get_user_contest_ranks(db: Session, user_id, contest_ids: List[int]) -> Dict[int, int]:
    """رتبه کاربر در چند مسابقه با یک کوئری Window Function (بدون ساخت لیدربورد در پایتون)"""
    if not contest_ids:
        return {}

    sub = models.Subscription
    ranked = (
        db.query(
            sub.contest_id.label("contest_id"),
            sub.user_id.label("user_id"),
            func.row_number().over(
                partition_by=sub.contest_id,
                order_by=(
                    func.coalesce(sub.score, 0).desc(),
                    func.coalesce(sub.updated_at, sub.created_at).asc().nullsfirst(),
                    sub.id.asc(),
                ),
            ).label("rank"),
        )
        .join(models.User, models.User.id == sub.user_id)
        .filter(
            sub.contest_id.in_(contest_ids),
            sub.deleted_at.is_(None),
            models.User.deleted_at.is_(None),
        )
        .subquery()
    )

    rows = (
        db.query(ranked.c.contest_id, ranked.c.rank)
        .filter(ranked.c.user_id == user_id)
        .all()
    )
    return {row.contest_id: row.rank for row in rows}


@app.get("/contests/{contest_id}/leaderboard")
def get_leaderboard(
    contest_id: int,
    request: Request,
    db: Session = Depends(database.get_db),
    current_user: models.User = Depends(auth.get_current_user),
):
    cors_headers = _cors_headers_for_request(request)
    
    # 🌟 سیستم کش پرسرعت ردیس برای لیدربورد (۶۰ ثانیه)
    cache_key = f"cache:leaderboard:{contest_id}"
    cached_data = _cache_get_json(cache_key)
    if cached_data is not None:
        return JSONResponse(status_code=200, content=cached_data, headers=cors_headers)
            
    try:
        results = _build_contest_leaderboard(db, contest_id)
        _cache_set_json(cache_key, results, CACHE_TTL_LEADERBOARD)
        return JSONResponse(status_code=200, content=jsonable_encoder(results), headers=cors_headers)

    except Exception as global_err:
        print("\n❌❌❌ [خطای بحرانی اندپوینت لیدربرد] ❌❌❌")
        traceback.print_exc()
        print("--------------------------------------------------\n")
        
        return JSONResponse(
            status_code=500, 
            content={"detail": f"Internal Server Error: {str(global_err)}"}, 
            headers=cors_headers
        )

@app.put("/users/me")
def update_my_profile(
    payload: schemas.UserProfileUpdate,
    db: Session = Depends(database.get_db),
    current_user: models.User = Depends(auth.get_current_user)
):
    user = db.query(models.User).filter(models.User.id == current_user.id).first()
    if not user:
        raise HTTPException(status_code=404, detail="کاربر یافت نشد")

    user.first_name = payload.first_name
    user.last_name = payload.last_name

    normalized_date = fa_to_en_digits(payload.birth_date).replace("-", "/")
    user.birth_date = jdatetime.datetime.strptime(normalized_date, '%Y/%m/%d').togregorian().date()

    # Resolve by city_id only, and require a real city (must have a province parent)
    db_city = db.query(models.City).filter(
        models.City.id == payload.city_id,
        models.City.parent_id.isnot(None),
    ).first()
    if not db_city:
        raise HTTPException(status_code=400, detail="شهر انتخاب شده معتبر نیست.")
    user.city_id = db_city.id

    db.commit()
    return {"message": "اطلاعات پروفایل با موفقیت به‌روزرسانی شد"}

# Defined early so profile / wallet responses can expose the same price as purchase.
CERTIFICATE_PRICE_IRT = 40000


@app.get("/users/me/profile")
def get_my_complete_profile(
    db: Session = Depends(database.get_db), 
    current_user: models.User = Depends(auth.get_current_user)
):
    # ۱. بارگذاری کاربر به همراه اطلاعات کامل شهر و استان والد
    user_data = db.query(models.User)\
                  .filter(models.User.id == current_user.id)\
                  .options(joinedload(models.User.city).joinedload(models.City.parent))\
                  .first()

    if user_data.wallet_code is None:
        user_data.wallet_code = generate_unique_wallet_code(db)
        try:
            db.commit()
        except IntegrityError:
            # Lost a race for this code; the next profile load assigns another one.
            db.rollback()
                  
    # ۲. استخراج هوشمند نام شهر و استان از جدول رابطه‌ای
    # اگر city_id اشتباهاً به یک استان (parent_id=NULL) اشاره کند، عنوان آن را به‌عنوان استان نشان بده
    city_id_value = user_data.city.id if user_data.city else None
    if user_data.city and user_data.city.parent:
        city_title = user_data.city.title
        province_title = user_data.city.parent.title
    elif user_data.city and user_data.city.parent_id is None:
        province_title = user_data.city.title
        city_title = "---"
    else:
        city_title = "---"
        province_title = "---"
    
    # ۳. واکشی تاریخچه مسابقات کاربر از جدول subscriptions (مسابقه با همان JOIN بارگذاری می‌شود)
    history_records = []

    subs = db.query(models.Subscription)\
             .join(models.Contest, models.Subscription.contest_id == models.Contest.id)\
             .options(contains_eager(models.Subscription.contest))\
             .filter(
                 models.Subscription.user_id == current_user.id,
                 models.Contest.deleted_at == None
             ).all()

    # رتبه همه مسابقات کاربر در یک کوئری
    ranks = _get_user_contest_ranks(db, current_user.id, list({s.contest_id for s in subs}))

    purchased_contest_ids = {
        row.contest_id
        for row in db.query(models.CertificatePurchase.contest_id)
        .filter(models.CertificatePurchase.user_id == current_user.id)
        .all()
    }

    # --- استخراج مسابقاتی که واقعاً گواهی فعال دارند ---
    contest_ids = [s.contest_id for s in subs]
    certified_contest_ids = set()
    
    if contest_ids:
        active_certs = db.query(models.Certificate.contest_id).filter(
            models.Certificate.contest_id.in_(contest_ids),
            models.Certificate.is_active == 1,
            models.Certificate.deleted_at.is_(None)
        ).all()
        certified_contest_ids = {row[0] for row in active_certs}

    for s in subs:
        history_records.append({
            "contest_id": s.contest.id,
            "contest_title": s.contest.title,
            "score": f"{s.score}%",
            "time_taken": _subscription_time_taken_seconds(s.time_left),
            "status": s.contest.status,
            "rank": ranks.get(s.contest_id),
            "is_purchased": s.contest.id in purchased_contest_ids,
            "has_certificate": s.contest.id in certified_contest_ids,
        })

    return {
        "id": user_data.id,
        "first_name": user_data.first_name,
        "last_name": user_data.last_name,
        "phone_number": user_data.phone_number,
        "wallet_code": user_data.wallet_code,
        "wallet_balance": user_data.wallet_balance or 0,
        "certificate_price_irt": CERTIFICATE_PRICE_IRT,
        "national_id": user_data.national_id,
        "is_iranian": getattr(user_data, 'is_iranian', True),
        "birth_date": jdatetime.date.fromgregorian(date=user_data.birth_date).strftime('%Y/%m/%d') if user_data.birth_date else "---",
        "city_id": city_id_value,
        "city_title": city_title,
        "province_title": province_title,
        "history": history_records
    }

TRANSACTION_STATUSES = ("pending", "success", "rejected")

@app.get("/users/me/transactions", response_model=schemas.MyTransactionsResponse)
def get_my_transactions(
    status_filter: Optional[str] = Query(None, alias="status"),
    skip: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=50),
    db: Session = Depends(database.get_db),
    current_user: models.User = Depends(auth.get_current_user),
):
    """تاریخچه شارژ کیف پول کاربر با سیستم جدید فاکتور بله"""
    valid_statuses = ["pending", "paid", "failed", "expired", "mismatched"]
    if status_filter and status_filter not in valid_statuses:
        raise HTTPException(status_code=400, detail="وضعیت تراکنش نامعتبر است")

    base = db.query(models.BaleDirectPayment).filter(
        models.BaleDirectPayment.user_id == current_user.id
    )
    
    if status_filter:
        base = base.filter(models.BaleDirectPayment.status == status_filter)

    total_count = base.count()
    rows = base.order_by(models.BaleDirectPayment.created_at.desc()).offset(skip).limit(limit).all()

    return {
        "wallet_balance": current_user.wallet_balance or 0,
        "wallet_code": current_user.wallet_code,
        "total_count": total_count,
        "items": [
            {
                "id": str(r.id),
                "payload_id": r.payload_id,
                "amount_irt": r.amount_irt,
                "status": r.status,
                "created_at": r.created_at.isoformat() if r.created_at else None,
                "deep_link": (
                    bale_direct.generate_deep_link(r.payload_id)
                    if r.status == models.BaleDirectPaymentStatus.pending.value
                    else None
                ),
            }
            for r in rows
        ],
    }

def _my_notification_state(db: Session, user_id):
    """وضعیت اعلان‌های کاربر به ازای هر اعلان (جدول notification_users یکتا نیست، پس تجمیع می‌شود)"""
    link = models.NotificationUsers
    return (
        db.query(
            link.notification_id.label("notification_id"),
            func.max(func.coalesce(link.is_viewed, 0)).label("is_viewed"),
            func.bool_or(link.deleted_at.isnot(None)).label("is_deleted"),
        )
        .filter(link.user_id == user_id)
        .group_by(link.notification_id)
        .subquery()
    )

@app.get("/users/me/notifications", response_model=List[schemas.NotificationOut])
def get_my_notifications(
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100),
    db: Session = Depends(database.get_db),
    current_user: models.User = Depends(auth.get_current_user),
):
    """اعلان‌های عمومی (حذف‌نشده توسط کاربر) + اعلان‌های اختصاصی کاربر، جدیدترین اول"""
    state = _my_notification_state(db, current_user.id)
    rows = (
        db.query(
            models.Notification.id,
            models.Notification.title,
            models.Notification.content,
            models.Notification.created_at,
            func.coalesce(state.c.is_viewed, 0).label("is_viewed"),
        )
        .outerjoin(state, state.c.notification_id == models.Notification.id)
        .filter(
            models.Notification.deleted_at.is_(None),
            or_(models.Notification.is_global == 1, state.c.notification_id.isnot(None)),
            func.coalesce(state.c.is_deleted, False).is_(False),
        )
        .order_by(models.Notification.created_at.desc().nullslast(), models.Notification.id.desc())
        .offset(skip)
        .limit(limit)
        .all()
    )
    return [
        {
            "id": r.id,
            "title": r.title,
            "content": r.content,
            "is_viewed": bool(r.is_viewed),
            "created_at": r.created_at,
        }
        for r in rows
    ]

@app.patch("/users/me/notifications/{notification_id}/read", response_model=schemas.NotificationOut)
def mark_my_notification_read(
    notification_id: int,
    db: Session = Depends(database.get_db),
    current_user: models.User = Depends(auth.get_current_user),
):
    notification = (
        db.query(models.Notification)
        .filter(models.Notification.id == notification_id, models.Notification.deleted_at.is_(None))
        .first()
    )
    if not notification:
        raise HTTPException(status_code=404, detail="اعلان یافت نشد")

    # notification_users has no unique (notification_id, user_id) constraint; serialize concurrent marks.
    db.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
        {"key": f"notification_read:{current_user.id}:{notification_id}"},
    )
    links = (
        db.query(models.NotificationUsers)
        .filter(
            models.NotificationUsers.notification_id == notification_id,
            models.NotificationUsers.user_id == current_user.id,
        )
        .all()
    )
    if any(link.deleted_at is not None for link in links):
        raise HTTPException(status_code=404, detail="اعلان یافت نشد")

    if links:
        for link in links:
            if link.is_viewed != 1:
                link.is_viewed = 1
    elif notification.is_global == 1:
        db.add(models.NotificationUsers(notification_id=notification_id, user_id=current_user.id, is_viewed=1))
    else:
        raise HTTPException(status_code=404, detail="اعلان یافت نشد")

    db.commit()
    return {
        "id": notification.id,
        "title": notification.title,
        "content": notification.content,
        "is_viewed": True,
        "created_at": notification.created_at,
    }

@app.get("/users/me/contests/{contest_id}/answers")
def get_my_own_contest_answers(contest_id: int, db: Session = Depends(database.get_db), current_user: models.User = Depends(auth.get_current_user)):
    try:
        contest = db.query(models.Contest).filter(models.Contest.id == contest_id).first()
        if not contest:
            raise HTTPException(status_code=404, detail="مسابقه یافت نشد")
            
        sub = db.query(models.Subscription).filter(
            models.Subscription.user_id == current_user.id,
            models.Subscription.contest_id == contest_id
        ).first()
        if not sub:
            raise HTTPException(status_code=404, detail="پاسخنامه‌ای برای شما یافت نشد")
        
        questions = db.query(models.Question).filter(models.Question.contest_id == contest_id).all()
        
        user_answers = db.query(models.SubscriptionAnswer)\
                             .join(models.SubscriptionQuestions, models.SubscriptionAnswer.subscription_question_id == models.SubscriptionQuestions.id)\
                             .filter(models.SubscriptionQuestions.subscription_id == sub.id)\
                             .all()
        
        chosen_answer_ids = {ans.answer_id for ans in user_answers if ans.is_chosen == 1}
        if not chosen_answer_ids:
            chosen_answer_ids = {ans.answer_id for ans in user_answers}

        results = []
        for idx, q in enumerate(questions):
            q_answers = sorted(q.answers, key=lambda x: x.id)
            opts = [ans.title for ans in q_answers]
            
            # پیدا کردن موقعیت عددی گزینه انتخابی کاربر (۱ تا ۴)
            selected_option_index = None
            for i, ans in enumerate(q_answers):
                if ans.id in chosen_answer_ids:
                    selected_option_index = i + 1
                    break
            
            # 🌟 فیکس هوشمند لایه امنیت: اگر مسابقه تمام شده بود کلید را بفرست، در غیر این صورت کلید مکتوم و None می‌ماند
            correct_answer_index = None
            if contest.status == "finished":
                for i, ans in enumerate(q_answers):
                    if ans.is_correct == 1:
                        correct_answer_index = i + 1
                        break
            
            results.append({
                "question_index": idx + 1,
                "title": q.title,
                "options": opts,
                "selected_option": selected_option_index, # گزینه خود کاربر با موفقیت ارسال می‌شود
                "correct_answer": correct_answer_index    # برای مسابقات در حال برگزاری کاملا مخفی (None) است
            })
            
        return results

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"خطا در پردازش پاسخنامه: {str(e)}")

@app.options("/users/me/contests/{contest_id}/certificate/download")
def options_download_certificate(request: Request):
    from fastapi.responses import Response
    return Response(headers=_cors_headers_for_request(request))

CERTIFICATE_DOWNLOAD_TOKEN_TYPE = "certificate_download"
CERTIFICATE_LINK_TTL_MINUTES = 15


def _certificate_eligibility(db: Session, user: models.User, contest_id: int):
    """Returns (subscription, contest, None) when the user may download, else (None, None, (status_code, detail))."""
    subscription = db.query(models.Subscription).filter(
        models.Subscription.user_id == user.id,
        models.Subscription.contest_id == contest_id
    ).first()
    if not subscription:
        return None, None, (403, "شما هنوز در این مسابقه شرکت نکرده‌اید.")

    contest = db.query(models.Contest).filter(models.Contest.id == contest_id).first()
    if not contest:
        return None, None, (404, "مسابقه مورد نظر یافت نشد.")

    if contest.deleted_at is not None:
        return None, None, (404, "مسابقه مورد نظر یافت نشد.")

    if contest.status not in ("finished", "ended"):
        return None, None, (400, "صدور گواهی فقط پس از پایان مسابقه امکان‌پذیر است.")

    if not _certificate_enabled(_contest_certificate(contest)):
        return None, None, (400, "این مسابقه فاقد امتیاز صدور گواهی نامه است.")

    if (subscription.score or 0) < 70:
        return None, None, (400, "امتیاز شما برای دریافت گواهی کافی نیست.")

    return subscription, contest, None


def _get_certificate_purchase(db: Session, user_id, contest_id: int) -> Optional[models.CertificatePurchase]:
    return db.query(models.CertificatePurchase).filter(
        models.CertificatePurchase.user_id == user_id,
        models.CertificatePurchase.contest_id == contest_id,
    ).first()


def _certificate_download_payload(user: models.User, contest_id: int) -> Dict[str, Any]:
    token = _create_certificate_download_token(user, contest_id)
    return {
        "path": f"/users/me/contests/{contest_id}/certificate/download?dl={token}",
        "expires_in": CERTIFICATE_LINK_TTL_MINUTES * 60,
    }


def _require_certificate_purchase(db: Session, user: models.User, contest_id: int) -> None:
    """Block download/link until the certificate has been paid for from the wallet."""
    if _get_certificate_purchase(db, user.id, contest_id) is None:
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail="برای دانلود گواهی ابتدا باید هزینه آن را از کیف پول پرداخت کنید.",
        )


CERTIFICATE_SERIAL_SUFFIX_MIN = 100000
CERTIFICATE_SERIAL_SUFFIX_SPAN = 900000  # 100000..999999
CERTIFICATE_SERIAL_MULT = 274517         # coprime with 900000 → full bijection
CERTIFICATE_SERIAL_OFFSET = 373823
CERTIFICATE_SERIAL_CONTEST_SALT = 19489


def _certificate_serial(issued_at_utc: datetime, contest_id: int, seq: int) -> int:
    year = _jalali_date_from_utc(issued_at_utc).year
    scrambled = CERTIFICATE_SERIAL_SUFFIX_MIN + (
        (seq * CERTIFICATE_SERIAL_MULT + CERTIFICATE_SERIAL_OFFSET + contest_id * CERTIFICATE_SERIAL_CONTEST_SALT)
        % CERTIFICATE_SERIAL_SUFFIX_SPAN
    )
    return int(f"{year}{contest_id}{scrambled:06d}")


def _issue_certificate(db: Session, user_id, cert: models.Certificate, contest_id: int) -> models.CertificateUser:
    """Return the user's issuance for this certificate, creating it with a collision-free non-round serial."""
    def existing():
        return db.query(models.CertificateUser).filter(
            models.CertificateUser.user_id == user_id,
            models.CertificateUser.certificate_id == cert.id,
        ).first()

    issuance = existing()
    if issuance:
        return issuance

    # Serializes both the (user, certificate) check and serial allocation for this contest.
    db.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
        {"key": f"certificate:issue:{contest_id}"},
    )
    issuance = existing()
    if issuance:
        db.commit()
        return issuance

    issued_count = (
        db.query(func.count(models.CertificateUser.id))
        .join(models.Certificate, models.Certificate.id == models.CertificateUser.certificate_id)
        .filter(models.Certificate.contest_id == contest_id)
        .scalar()
    ) or 0
    seq = int(issued_count) + 1

    issued_at = utc_now()
    serial_number = None
    for _ in range(CERTIFICATE_SERIAL_SUFFIX_SPAN):
        candidate = _certificate_serial(issued_at, contest_id, seq)
        taken = (
            db.query(models.CertificateUser.id)
            .filter(models.CertificateUser.serial_number == candidate)
            .first()
        )
        if taken is None:
            serial_number = candidate
            break
        seq += 1
    if serial_number is None:
        raise RuntimeError(f"Certificate serial space exhausted for contest {contest_id}")

    issuance = models.CertificateUser(
        serial_number=serial_number,
        certificate_id=cert.id,
        user_id=user_id,
        created_at=issued_at,
        is_active=1,
        is_viewed=0,
    )
    db.add(issuance)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        issuance = existing()
        if issuance is None:
            raise
    return issuance


def _get_active_issuance_for_contest(
    db: Session, user_id, contest_id: int
) -> Optional[models.CertificateUser]:
    return (
        db.query(models.CertificateUser)
        .join(models.Certificate, models.Certificate.id == models.CertificateUser.certificate_id)
        .filter(
            models.CertificateUser.user_id == user_id,
            models.Certificate.contest_id == contest_id,
            models.CertificateUser.deleted_at.is_(None),
            models.CertificateUser.is_active == 1,
        )
        .order_by(models.CertificateUser.id)
        .first()
    )


def _issue_user_certificate(db: Session, user: models.User, contest_id: int):
    """Returns (certificate, issuance, None) for an eligible user, else (None, None, (status_code, detail))."""
    _, contest, error = _certificate_eligibility(db, user, contest_id)
    if error:
        return None, None, error
    cert = _contest_certificate(contest)
    issuance = _issue_certificate(db, user.id, cert, contest_id)
    if issuance.deleted_at is not None or issuance.is_active == 0:
        return None, None, (403, "این گواهی باطل شده است.")
    return cert, issuance, None


def _resolve_purchased_certificate(
    db: Session, user: models.User, contest_id: int
):
    """For paid users with an existing active issuance, allow re-download even if
    score later drops or the contest certificate is soft-disabled.

    Returns (cert, issuance, None) or (None, None, (status, detail)).
    """
    purchase = _get_certificate_purchase(db, user.id, contest_id)
    if purchase is None:
        return None, None, (status.HTTP_402_PAYMENT_REQUIRED, "برای دانلود گواهی ابتدا باید هزینه آن را از کیف پول پرداخت کنید.")

    issuance = _get_active_issuance_for_contest(db, user.id, contest_id)
    if issuance is not None:
        cert = db.query(models.Certificate).filter(models.Certificate.id == issuance.certificate_id).first()
        if cert is None:
            return None, None, (404, "قالب گواهی یافت نشد.")
        return cert, issuance, None

    # No issuance yet — require full eligibility, then allocate.
    return _issue_user_certificate(db, user, contest_id)


def _create_certificate_download_token(user: models.User, contest_id: int) -> str:
    # The link is shared outside the app, so the token carries no phone number and grants nothing else.
    expire = datetime.now(timezone.utc) + timedelta(minutes=CERTIFICATE_LINK_TTL_MINUTES)
    return jwt.encode(
        {"sub": str(user.id), "contest_id": contest_id, "type": CERTIFICATE_DOWNLOAD_TOKEN_TYPE, "exp": expire},
        SECRET_KEY,
        algorithm=ALGORITHM,
    )


def _user_from_certificate_download_token(db: Session, token: str, contest_id: int) -> Optional[models.User]:
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        if payload.get("type") != CERTIFICATE_DOWNLOAD_TOKEN_TYPE or payload.get("contest_id") != contest_id:
            return None
        user_id = UUID(str(payload.get("sub")))
    except (JWTError, ValueError):
        return None
    user = db.query(models.User).filter(models.User.id == user_id).first()
    return user if auth.is_account_usable(user) else None


@app.post(
    "/certificates/{contest_id}/purchase",
    response_model=schemas.CertificatePurchaseResponse,
)
def purchase_certificate(
    contest_id: int,
    db: Session = Depends(database.get_db),
    current_user: models.User = Depends(auth.get_current_user),
):
    """Pay CERTIFICATE_PRICE_IRT from the wallet to unlock certificate download (idempotent)."""
    _, _, error = _certificate_eligibility(db, current_user, contest_id)
    if error:
        code, detail = error
        # Missing contest stays 404; all other eligibility failures are forbidden.
        raise HTTPException(status_code=404 if code == 404 else 403, detail=detail)

    existing = _get_certificate_purchase(db, current_user.id, contest_id)
    if existing:
        link = _certificate_download_payload(current_user, contest_id)
        return {
            "message": "گواهی قبلاً خریداری شده است.",
            "already_purchased": True,
            "contest_id": contest_id,
            "amount_paid_irt": existing.amount_paid_irt,
            "wallet_balance": current_user.wallet_balance or 0,
            **link,
        }

    try:
        # Serialize wallet mutations for this user to prevent double-spend races.
        locked_user = (
            db.query(models.User)
            .filter(models.User.id == current_user.id)
            .with_for_update()
            .first()
        )
        if locked_user is None:
            raise HTTPException(status_code=401, detail="کاربر یافت نشد.")

        # Re-check under the lock in case a concurrent request already purchased.
        existing = _get_certificate_purchase(db, locked_user.id, contest_id)
        if existing:
            db.rollback()
            link = _certificate_download_payload(locked_user, contest_id)
            return {
                "message": "گواهی قبلاً خریداری شده است.",
                "already_purchased": True,
                "contest_id": contest_id,
                "amount_paid_irt": existing.amount_paid_irt,
                "wallet_balance": locked_user.wallet_balance or 0,
                **link,
            }

        balance = locked_user.wallet_balance or 0
        if balance < CERTIFICATE_PRICE_IRT:
            db.rollback()
            raise HTTPException(
                status_code=status.HTTP_402_PAYMENT_REQUIRED,
                detail="موجودی کیف پول کافی نیست. لطفاً کیف پول خود را شارژ کنید.",
            )

        locked_user.wallet_balance = balance - CERTIFICATE_PRICE_IRT
        purchase = models.CertificatePurchase(
            user_id=locked_user.id,
            contest_id=contest_id,
            amount_paid_irt=CERTIFICATE_PRICE_IRT,
        )
        db.add(purchase)
        db.commit()
        db.refresh(locked_user)
    except HTTPException:
        db.rollback()
        raise
    except IntegrityError:
        # Unique (user_id, contest_id) lost the race — treat as idempotent success.
        db.rollback()
        existing = _get_certificate_purchase(db, current_user.id, contest_id)
        if existing is None:
            raise HTTPException(status_code=500, detail="خطا در ثبت خرید گواهی.")
        refreshed = db.query(models.User).filter(models.User.id == current_user.id).first()
        link = _certificate_download_payload(refreshed or current_user, contest_id)
        return {
            "message": "گواهی قبلاً خریداری شده است.",
            "already_purchased": True,
            "contest_id": contest_id,
            "amount_paid_irt": existing.amount_paid_irt,
            "wallet_balance": (refreshed.wallet_balance if refreshed else current_user.wallet_balance) or 0,
            **link,
        }
    except Exception:
        db.rollback()
        logger.exception(f"Certificate purchase failed for contest {contest_id}, user {current_user.id}")
        raise HTTPException(status_code=500, detail="خطا در پرداخت گواهی. لطفاً دوباره تلاش کنید.")

    link = _certificate_download_payload(locked_user, contest_id)
    return {
        "message": "پرداخت با موفقیت انجام شد. گواهی شما آماده دانلود است.",
        "already_purchased": False,
        "contest_id": contest_id,
        "amount_paid_irt": CERTIFICATE_PRICE_IRT,
        "wallet_balance": locked_user.wallet_balance or 0,
        **link,
    }


@app.post("/users/me/contests/{contest_id}/certificate/link")
def create_my_certificate_link(
    contest_id: int,
    db: Session = Depends(database.get_db),
    current_user: models.User = Depends(auth.get_current_user),
):
    # Paid + existing active issuance can re-link even if score/toggle later fail eligibility.
    # Otherwise: eligibility → payment → issuance. Never allocate a serial before purchase.
    _, _, error = _resolve_purchased_certificate(db, current_user, contest_id)
    if error:
        raise HTTPException(status_code=error[0], detail=error[1])
    return _certificate_download_payload(current_user, contest_id)


@app.get("/users/me/contests/{contest_id}/certificate/download")
def download_my_certificate(
    contest_id: int, 
    request: Request,
    db: Session = Depends(database.get_db)
):
    cors_headers = _cors_headers_for_request(request)

    # Browsers opening a shared link authenticate with the scoped `dl` token; access tokens are only accepted in the header.
    download_token = request.query_params.get("dl")
    auth_header = request.headers.get("Authorization") or ""
    if download_token:
        current_user = _user_from_certificate_download_token(db, download_token, contest_id)
    elif auth_header.startswith("Bearer "):
        current_user = auth.user_from_access_token(db, auth_header.split(" ")[1])
    else:
        return JSONResponse(status_code=401, content={"detail": "شما وارد نشده‌اید (توکن یافت نشد)"}, headers=cors_headers)

    if current_user is None:
        return JSONResponse(
            status_code=401,
            content={"detail": "لینک دانلود منقضی یا نامعتبر است. لطفاً از داخل برنامه لینک جدید بگیرید."},
            headers=cors_headers,
        )

    user_id = current_user.id
    render_error = JSONResponse(status_code=500, content={"detail": "خطا در ساخت تصویر گواهی. لطفاً بعداً دوباره تلاش کنید."}, headers=cors_headers)
    try:
        cert, issuance, error = _resolve_purchased_certificate(db, current_user, contest_id)
        if error:
            return JSONResponse(status_code=error[0], content={"detail": error[1]}, headers=cors_headers)
        
        # --- بخش اصلاح شده برای واکشی نمره و ارسال به تابع رندر ---
        user_sub = db.query(models.Subscription).filter(
            models.Subscription.user_id == current_user.id, 
            models.Subscription.contest_id == contest_id
        ).first()
        user_score = user_sub.score if (user_sub and user_sub.score is not None) else 0
        
        render_data = _build_certificate_render_data(current_user, cert, issuance, score=user_score)
        # -----------------------------------------------------------
        
    except Exception:
        logger.exception(f"Certificate issuance failed for contest {contest_id}, user {user_id}")
        return render_error

    # Return the pooled connection before the slow image work.
    db.close()
    
    # ... ادامه کد تابع بدون تغییر ...

    try:
        canvas = draw_certificate_canvas(render_data)
    except Exception:
        logger.exception(f"Certificate render failed for contest {contest_id}, user {user_id}")
        return render_error

    response_headers = {
        **cors_headers, 
        "Content-Disposition": f"attachment; filename=certificate_{contest_id}.png"
    }
    return StreamingResponse(canvas, media_type="image/png", headers=response_headers)
           
@app.get("/users/me/submissions/{contest_id}")
def get_user_submission_review(
    contest_id: int,
    db: Session = Depends(database.get_db),
    current_user: models.User = Depends(auth.get_current_user)
):
    sub = db.query(models.Subscription).filter(
        models.Subscription.user_id == current_user.id,
        models.Subscription.contest_id == contest_id,
        models.Subscription.deleted_at == None
    ).first()
    
    if not sub:
        raise HTTPException(status_code=404, detail="پاسخنامه‌ای برای این مسابقه یافت نشد")
        
    contest = db.query(models.Contest).filter(models.Contest.id == contest_id).first()
    
    # واکشی فقط سوالاتی که واقعاً به این کاربر تخصیص داده شده‌اند
    assigned_rows = db.query(models.SubscriptionQuestions).filter(
        models.SubscriptionQuestions.subscription_id == sub.id,
        models.SubscriptionQuestions.deleted_at == None
    ).order_by(models.SubscriptionQuestions.id.asc()).all()

    assigned_question_ids = [row.question_id for row in assigned_rows]

    dynamic_answers_map = {}
    for sq in assigned_rows:
        chosen_ans = db.query(models.SubscriptionAnswer).filter(
            models.SubscriptionAnswer.subscription_question_id == sq.id
        ).filter(
            (models.SubscriptionAnswer.is_chosen == 1) | (models.SubscriptionAnswer.is_chosen == None)
        ).first()
        if chosen_ans:
            dynamic_answers_map[str(sq.question_id)] = chosen_ans.answer_id
    
    questions_data = []
    if assigned_question_ids:
        questions = db.query(models.Question).filter(
            models.Question.id.in_(assigned_question_ids),
            models.Question.contest_id == contest_id,
            models.Question.is_active == 1,
            models.Question.deleted_at == None
        ).all()
        questions_by_id = {q.id: q for q in questions}

        for assigned_row in assigned_rows:
            q = questions_by_id.get(assigned_row.question_id)
            if not q:
                continue

            options_list = []
            correct_option_id = None

            for ans in q.answers:
                if ans.deleted_at == None:
                    options_list.append({
                        "id": ans.id,
                        "title": ans.title
                    })
                    if ans.is_correct == 1:
                        correct_option_id = ans.id

            # سنگر امنیت: اگر مسابقه تمام نشده بود، پاسخ صحیح لو نمی‌رود
            if contest and contest.status != "finished":
                correct_option_id = None

            user_selected_ans_id = dynamic_answers_map.get(str(q.id)) or dynamic_answers_map.get(q.id)

            questions_data.append({
                "id": q.id,
                "title": q.title,
                "description": q.description,
                "shuffled_options": options_list,
                "correct_option": correct_option_id,
                "user_option": user_selected_ans_id,
                "selected_option": user_selected_ans_id
            })
        
    total_seconds = 0
    if sub.time_left:
        total_seconds = (sub.time_left.hour * 3600) + (sub.time_left.minute * 60) + sub.time_left.second

    return {
        "contest_id": contest_id,
        "contest_status": contest.status if contest else "active",
        "score": sub.score,
        "time_taken": total_seconds,
        "questions": questions_data,
        "answers_map": dynamic_answers_map 
    }

@app.post("/users/change-password")
def change_my_password(
    payload: dict,
    db: Session = Depends(database.get_db),
    current_user: models.User = Depends(auth.get_current_user)
):
    old_password = payload.get("old_password")
    new_password = payload.get("new_password")
    
    if not old_password or not new_password:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, 
            detail="وارد کردن رمز عبور فعلی و رمز عبور جدید الزامی است"
        )
    
    if len(str(new_password)) < 6:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, 
            detail="رمز عبور جدید باید حداقل ۶ کاراکتر باشد."
        )
        
    # 🌟 اصلاح شد: استفاده از current_user.password به جای hashed_password قدیمی
    if not auth.verify_password(old_password, current_user.password):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, 
            detail="رمز عبور فعلی وارد شده اشتباه است"
        )
        
    # 🌟 اصلاح شد: سِت کردن و هش کردن پسورد جدید روی ستون password
    current_user.password = auth.get_password_hash(new_password)
    
    db.commit()
    return {"message": "رمز عبور شما با موفقیت تغییر یافت 🎉"}

# =====================================================================
# بخش سوم فایل main.py: مدیریت ثبت آزمون، لیدربرد سراسری و ابزارهای ادمین
# =====================================================================

@app.post("/subscriptions")
def submit_exam(subscription: schemas.SubscriptionCreate, db: Session = Depends(database.get_db), current_user: models.User = Depends(auth.get_current_user)):
    try:
        # ۱. محاسبه نمره سرور-ساید (جلوگیری از Spoofing)
        questions = db.query(models.Question).filter(
            models.Question.contest_id == subscription.contest_id,
            models.Question.deleted_at == None
        ).all()
        
        correct_answers = {}
        for q in questions:
            for a in q.answers:
                if a.is_correct == 1 and a.deleted_at is None:
                    correct_answers[str(q.id)] = str(a.id)
                    break
                    
        total_questions = len(questions)
        correct_count = 0
        answers_map = getattr(subscription, "answers_map", None)
        
        if answers_map and isinstance(answers_map, dict):
            for q_id, a_id in answers_map.items():
                if str(q_id) in correct_answers and str(a_id) == correct_answers[str(q_id)]:
                    correct_count += 1
                    
        calculated_score = int((correct_count / total_questions) * 100) if total_questions > 0 else 0

        # ۲. ایجاد رکورد اصلی شرکت در مسابقه
        db_subscription = models.Subscription(
            user_id=current_user.id,
            contest_id=subscription.contest_id,
            score=calculated_score,
            started_at=datetime.utcnow()
        )
        db.add(db_subscription)
        db.flush() # تولید ID بدون کامیت برای استفاده در رکورد فرزند
        
        # ۳. ذخیره جواب‌ها به صورت اتمیک
        if answers_map and isinstance(answers_map, dict):
            for q_id, a_id in answers_map.items():
                db_sub_q = models.SubscriptionQuestions(
                    subscription_id=db_subscription.id,
                    question_id=int(q_id)
                )
                db.add(db_sub_q)
                db.flush()

                db_sub_a = models.SubscriptionAnswer(
                    subscription_question_id=db_sub_q.id,
                    answer_id=int(a_id),
                    is_chosen=1
                )
                db.add(db_sub_a)
                
        # یک کامیت نهایی و اتمیک (جلوگیری از تراکنش‌های تکه‌تکه)
        db.commit()
        db.refresh(db_subscription)

        return {"status": "success", "id": db_subscription.id}
        
    except IntegrityError:
        # ۴. جلوگیری از Race Condition با کچ ارور UniqueConstraint
        db.rollback()
        raise HTTPException(status_code=400, detail="شما قبلاً در این آزمون شرکت کرده‌اید و نمره شما ثبت شده است!")
    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        db.rollback()
        print(f"Error saving subscription: {e}")
        raise HTTPException(status_code=500, detail="خطا در ذخیره نمره در دیتابیس")
 

@app.patch("/contests/{contest_id}/status")
def update_contest_status(contest_id: str, status_update: StatusUpdate, db: Session = Depends(database.get_db), current_admin: models.User = Depends(require_admin)):
    contest = db.query(models.Contest).filter(models.Contest.id == contest_id).first()
    if not contest:
        raise HTTPException(status_code=404, detail="مسابقه یافت نشد")
    
    contest.status = status_update.status
    db.commit()
    db.refresh(contest)
    _invalidate_contest_caches(int(contest_id))
    return {"message": "وضعیت با موفقیت تغییر کرد", "new_status": contest.status}

@app.post("/admin/login")
def admin_login(login_data: schemas.UserLogin, db: Session = Depends(database.get_db)):
    login_data.phone_number = fa_to_en_digits(login_data.phone_number)
    login_data.password = fa_to_en_digits(login_data.password)
    
    # ۱. پیدا کردن کاربر از روی شماره موبایل در جدول اصلی کاربران
    user = db.query(models.User).filter(models.User.phone_number == login_data.phone_number).first()
    if not user or not auth.verify_password(login_data.password, user.password):
        raise HTTPException(status_code=401, detail="شماره یا رمز عبور اشتباه است")
        
    # 🌟 ۲. سنگر اصلی بررسی هویت ادمین: چک کردن وجود رکورد متصل در جدول مستقل admins
    if not user.admin or user.admin.is_active == 0:
        raise HTTPException(
            status_code=403, 
            detail="خطای امنیتی: شما اجازه ورود از درگاه مدیریت را ندارید!"
        )
        
    # ۳. صدور توکن مدیریت
    token = auth.create_access_token(data={"sub": user.phone_number, "is_admin": True})
    refresh = auth.create_refresh_token(data={"sub": user.phone_number})
    return {
        "access_token": token,
        "refresh_token": refresh,
        "token_type": "bearer",
        "is_admin": True,
    }

@app.delete("/admin/contests/{contest_id}")
@app.delete("/admin/contest/{contest_id}")
def delete_contest(
    contest_id: int, 
    db: Session = Depends(database.get_db), 
    current_admin: models.User = Depends(require_admin)
):
    """نسخه اصلاح شده حذف مسابقه بدون باگ کرش تایم"""
    db_contest = db.query(models.Contest).filter(models.Contest.id == contest_id).first()
    
    if not db_contest:
        raise HTTPException(status_code=404, detail="مسابقه یافت نشد")
        
    if db_contest.deleted_at is not None:
        return {"message": "این مسابقه قبلاً حذف شده است", "status": "already_deleted"}
    
    now = datetime.now() # 🌟 فیکس اصلی: اصلاح از datetime.datetime.now به datetime.now
    
    db_contest.deleted_at = now
    db_contest.is_active = 0
    
    db.query(models.Question).filter(models.Question.contest_id == contest_id).update({"deleted_at": now, "is_active": 0}, synchronize_session=False)
    db.query(models.Attachment).filter(models.Attachment.contest_id == contest_id).update({"deleted_at": now, "is_active": 0}, synchronize_session=False)
    
    db.commit()
    _invalidate_contest_caches(contest_id)
    return {"message": "مسابقه با موفقیت حذف شد"}

@app.delete("/admin/questions/{question_id}")
def delete_question(
    question_id: int, 
    db: Session = Depends(database.get_db), 
    current_admin: models.User = Depends(require_admin)
):
    # فقط سوالاتی رو پیدا کن که قبلاً حذف نرم نشدن (deleted_at اونها None هست)
    db_question = db.query(models.Question).filter(
        models.Question.id == question_id, 
        models.Question.deleted_at == None
    ).first()
    
    if not db_question:
        raise HTTPException(status_code=404, detail="سوال یافت نشد")

    contest = db.query(models.Contest).filter(models.Contest.id == db_question.contest_id).first()
    if not contest:
        raise HTTPException(status_code=404, detail="مسابقه متصل به این سوال یافت نشد")
    _assert_contest_questions_editable(contest)

    # 🌟 شاه‌کلید: پر کردن فیلد زمان حذف به جای پاک کردن رکورد
    current_time = func.now()
    db_question.deleted_at = current_time
    
    # حذف نرم خودکارِ تمام گزینه‌های متصل به این سوال
    for ans in db_question.answers:
        ans.deleted_at = current_time
        
    db.commit()
    return {"message": "سوال با موفقیت (به صورت نرم) حذف شد"}

@app.get("/admin/contests", response_model=List[schemas.ContestListItem])
def get_admin_contests_list(
    db: Session = Depends(database.get_db), 
    current_admin: models.User = Depends(require_admin)
):
    """روت اختصاصی پنل ادمین برای لود لیست مسابقات بدون نمایش موارد حذف شده"""
    contests = db.query(models.Contest).filter(
        models.Contest.deleted_at == None
    ).order_by(models.Contest.id.desc()).all()
    return contests

@app.get("/admin/stats")
def get_admin_stats(db: Session = Depends(database.get_db), current_admin: models.User = Depends(require_admin)):
    total_users = db.query(models.User).count()
    total_contests = db.query(models.Contest).filter(models.Contest.deleted_at == None).count()
    active_contests = db.query(models.Contest).filter(
        models.Contest.status == "active", 
        models.Contest.deleted_at == None
    ).count()

    # 🌟 واکشی هوشمند نام استان پیشتاز با جوین و سلف‌جوین در ساختار جدید درختی Cities
    from sqlalchemy.orm import aliased
    CityParent = aliased(models.City)
    
    top_province_query = db.query(
        CityParent.title, 
        func.count(models.User.id).label('user_count')
    ).join(models.City, models.User.city_id == models.City.id)\
     .join(CityParent, models.City.parent_id == CityParent.id)\
     .group_by(CityParent.title)\
     .order_by(func.count(models.User.id).desc())\
     .first()
     
    top_province = top_province_query[0] if top_province_query else "بدون داده"

    now_time = datetime.now()
    seven_days_ago = now_time - timedelta(days=7)
    fourteen_days_ago = now_time - timedelta(days=14)

    this_week_users = db.query(models.User).filter(models.User.created_at >= seven_days_ago).count()
    last_week_users = db.query(models.User).filter(models.User.created_at >= fourteen_days_ago, models.User.created_at < seven_days_ago).count()

    if last_week_users == 0:
        growth_percentage = 100 if this_week_users > 0 else 0
    else:
        growth_percentage = round(((this_week_users - last_week_users) / last_week_users) * 100, 1)

    seven_days_ago_chart = datetime.now() - timedelta(days=7)
    try:
        chart_query = db.query(
            func.date(models.User.created_at).label('date'),
            func.count(models.User.id).label('count')
        ).filter(models.User.created_at >= seven_days_ago_chart)\
         .group_by(func.date(models.User.created_at))\
         .order_by(func.date(models.User.created_at)).all()
         
        chart_data = [{"name": str(row.date), "users": row.count} for row in chart_query]
    except Exception as e:
        logger.warning(f"Error generating chart data: {e}")
        chart_data = []
    
    return {
        "total_users": total_users,
        "total_contests": total_contests,
        "active_contests": active_contests,
        "top_province": top_province,
        "growth_percentage": growth_percentage,
        "chart_data": chart_data
    }

# =====================================================================
# بخش چهارم فایل main.py: ابزارهای پیشرفته مدیریت، خروجی اکسل و مپینگ گواهی‌ها
# =====================================================================

@app.post("/proxy-upload")
def proxy_get_profile_photo(
    request_data: dict, 
    db: Session = Depends(database.get_db), 
    current_user: models.User = Depends(auth.get_current_user)
):
    # Temporary isolation from Eitaa bridge (10.10.x.x:3000 /send)
    if EITAA_DISABLED:
        logger.info("Eitaa disabled — returning mock /proxy-upload response")
        method = (request_data or {}).get("method")
        if method == "upload.getFile":
            return {"status": "mocked", "bytes": {}, "message": "Eitaa temporarily disabled"}
        return {"status": "mocked", "users": [], "message": "Eitaa temporarily disabled"}

    # Prefer env; keep legacy host as fallback for existing deploys
    eitaa_target_url = os.getenv("EITAA_API_URL", "http://10.10.20.51:3000/send")

    # Soft-fail payload: frontend already treats missing users as "no avatar"
    unavailable = {
        "status": "unavailable",
        "users": [],
        "message": "سرویس ایتا موقتاً در دسترس نیست",
    }

    try:
        session_json_str = r_eitaa.get(ACCOUNT_KEY)
        if not session_json_str:
            logger.warning(f"Eitaa session key missing: {ACCOUNT_KEY}")
            return unavailable
        
        session_data = json.loads(session_json_str)
        token = session_data.get("token")
        imei = session_data.get("imei")

        if not token or not imei:
            logger.warning("Eitaa session missing token/imei")
            return unavailable
        
        request_data["token"] = token
        request_data["imei"] = imei

        # Keep upstream waits short so workers are not starved when Eitaa is down
        dynamic_timeout = (2.0, 4.0) if request_data.get("method") == "upload.getFile" else (2.0, 3.0)
        
        # اضافه کردن هدر Connection: close برای جلوگیری از پر شدن استخر کانکشن‌های وب‌سرور
        headers = {"Connection": "close"}
        response = requests.post(eitaa_target_url, json=request_data, timeout=dynamic_timeout, headers=headers)
        
        # اگر ایتا ارور ۵۰۲ یا ۵۰۴ داد، آن را به درستی به فرانت بفرست
        if response.status_code >= 500:
            logger.error(f"Eitaa API returned status {response.status_code}: {response.text}")
            return unavailable
            
        response_data = response.json()

        # کش کردن دیتای هویت‌سنجی ایتا در دیتابیس پروژه
        if request_data.get("method") == "contacts.importContacts" and response.status_code == 200:
            eitaa_users = response_data.get("users", [])
            
            if eitaa_users and len(eitaa_users) > 0:
                eitaa_user = eitaa_users[0]
                
                fetched_eitaa_id = int(eitaa_user.get("id"))
                fetched_access_hash = int(eitaa_user.get("access_hash"))
                
                is_unique = db.query(models.User).filter(
                    models.User.eitaa_user_id == fetched_eitaa_id,
                    models.User.id != current_user.id 
                ).first()
                
                if not is_unique:
                    if current_user.eitaa_user_id != fetched_eitaa_id:
                        current_user.eitaa_user_id = fetched_eitaa_id
                        current_user.eitaa_access_hash = fetched_access_hash
                        db.commit()
                        print(f"✅ اطلاعات ایتا برای کاربر {current_user.id} کش شد.")
                else:
                    print(f"⚠️ خطای یکتایی: آیدی ایتای {fetched_eitaa_id} تصاحب شده است.")

        return response_data
            
    except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
        logger.warning(f"Eitaa Upstream Failed (soft): {str(e)}")
        return unavailable
    except json.JSONDecodeError as e:
        logger.warning(f"Eitaa Upstream Failed: JSONDecodeError - {str(e)}")
        return unavailable
    except redis.RedisError as e:
        logger.warning(f"Eitaa Redis session read failed (soft): {e}")
        return unavailable
    except Exception as e:
        logger.warning(f"Eitaa Proxy General Error (soft): {str(e)}")
        return unavailable

@app.get("/admin/users", response_model=schemas.PaginatedUsersResponse)
@app.get("/admin/users-list", response_model=schemas.PaginatedUsersResponse)
def get_admin_users_list(
    search: Optional[str] = None,
    contest_id: Optional[int] = None,
    participation_status: Optional[str] = None,
    sort_by: Optional[str] = None,
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=1000),
    db: Session = Depends(database.get_db),
    current_admin: models.User = Depends(require_admin),
):
    """لیست صفحه‌بندی‌شده کاربران پنل ادمین؛ جستجو، مرتب‌سازی و آمار همگی در سطح دیتابیس"""

    active_sub = models.Subscription.deleted_at.is_(None)

    query = db.query(models.User).filter(models.User.deleted_at.is_(None))

    if search and search.strip():
        term = f"%{fa_to_en_digits(search.strip())}%"
        full_name = func.concat(
            func.coalesce(models.User.first_name, ""),
            " ",
            func.coalesce(models.User.last_name, ""),
        )
        query = query.filter(
            (models.User.first_name.ilike(term))
            | (models.User.last_name.ilike(term))
            | (full_name.ilike(term))
            | (models.User.phone_number.ilike(term))
            | (models.User.national_id.ilike(term))
        )

    if participation_status == "not_participated":
        participated_user_ids = (
            db.query(models.Subscription.user_id)
            .filter(active_sub)
            .distinct()
        )
        query = query.filter(~models.User.id.in_(participated_user_ids))

    if contest_id is not None:
        contest_user_ids = (
            db.query(models.Subscription.user_id)
            .filter(active_sub, models.Subscription.contest_id == contest_id)
            .distinct()
        )
        query = query.filter(models.User.id.in_(contest_user_ids))

    total_count = query.count()

    if sort_by == "recent_registration":
        query = query.order_by(models.User.created_at.desc())
    elif sort_by == "recent_participation":
        participation_sq = (
            db.query(
                models.Subscription.user_id.label("user_id"),
                func.max(models.Subscription.created_at).label("last_participation"),
            )
            .filter(active_sub)
        )
        if contest_id is not None:
            participation_sq = participation_sq.filter(
                models.Subscription.contest_id == contest_id
            )
        participation_sq = participation_sq.group_by(models.Subscription.user_id).subquery()
        query = query.outerjoin(
            participation_sq, models.User.id == participation_sq.c.user_id
        ).order_by(
            desc(participation_sq.c.last_participation).nullslast(),
            models.User.created_at.desc(),
        )
    elif sort_by in ("highest_score", "lowest_score"):
        if contest_id is not None:
            query = query.join(
                models.Subscription,
                (models.User.id == models.Subscription.user_id)
                & (models.Subscription.contest_id == contest_id)
                & active_sub,
            )
            score_col = models.Subscription.score
        else:
            agg_fn = func.max if sort_by == "highest_score" else func.min
            score_sq = (
                db.query(
                    models.Subscription.user_id.label("user_id"),
                    agg_fn(models.Subscription.score).label("sort_score"),
                )
                .filter(active_sub)
                .group_by(models.Subscription.user_id)
                .subquery()
            )
            query = query.outerjoin(score_sq, models.User.id == score_sq.c.user_id)
            score_col = score_sq.c.sort_score

        if sort_by == "highest_score":
            if contest_id is not None:
                query = query.order_by(
                    desc(score_col).nullslast(),
                    # TODO: Temporary bypass for time_taken — FCFS by submit completion (updated_at)
                    # models.Subscription.time_left.asc().nullslast(),
                    models.Subscription.updated_at.asc().nullslast(),
                )
            else:
                query = query.order_by(desc(score_col).nullslast(), models.User.created_at.desc())
        else:
            query = query.order_by(asc(score_col).nullslast(), models.User.created_at.desc())
    elif sort_by == "youngest":
        query = query.order_by(
            models.User.birth_date.desc().nullslast(),
            models.User.created_at.desc(),
        )
    elif sort_by == "oldest":
        query = query.order_by(
            models.User.birth_date.asc().nullslast(),
            models.User.created_at.desc(),
        )
    else:
        query = query.order_by(models.User.created_at.desc())

    # Unique tie-breaker so OFFSET pages never overlap or skip rows.
    query = query.order_by(models.User.id)

    users = (
        query.options(
            joinedload(models.User.city).joinedload(models.City.parent),
            joinedload(models.User.admin),
        )
        .offset(skip)
        .limit(limit)
        .all()
    )
    if not users:
        return {"items": [], "total_count": total_count}

    page_user_ids = [u.id for u in users]

    avg_map = dict(
        db.query(
            models.Subscription.user_id,
            func.avg(models.Subscription.score),
        )
        .filter(models.Subscription.user_id.in_(page_user_ids), active_sub)
        .group_by(models.Subscription.user_id)
        .all()
    )

    last_contest_map = dict(
        db.query(models.Subscription.user_id, models.Contest.title)
        .join(models.Contest, models.Subscription.contest_id == models.Contest.id)
        .filter(
            models.Subscription.user_id.in_(page_user_ids),
            active_sub,
            models.Contest.deleted_at.is_(None),
        )
        .distinct(models.Subscription.user_id)
        .order_by(
            models.Subscription.user_id,
            models.Subscription.created_at.desc().nullslast(),
            models.Subscription.id.desc(),
        )
        .all()
    )

    items = []
    for u in users:
        if u.city:
            city_title = u.city.title
            province_title = u.city.parent.title if u.city.parent else u.city.title
        else:
            city_title = province_title = "---"

        avg_score = avg_map.get(u.id)
        items.append({
            "id": u.id,
            "name": f"{u.first_name or ''} {u.last_name or ''}".strip() or "بدون نام",
            "phone": u.phone_number,
            "national_id": u.national_id,
            "province": province_title,
            "city": city_title,
            "gender": u.gender,
            "is_admin": u.admin is not None,
            "last_contest": last_contest_map.get(u.id),
            "average_score": round(float(avg_score), 1) if avg_score is not None else None,
        })

    return {"items": items, "total_count": total_count}

@app.get("/admin/provinces-report")
def get_admin_provinces_report(db: Session = Depends(database.get_db), current_admin: models.User = Depends(require_admin)):
    total_users = db.query(models.User).count() or 1

    # واکشی آمار استان‌ها با جوین درختی جدول جدید مکانی Cities
    from sqlalchemy.orm import aliased
    CityParent = aliased(models.City)
    
    report_query = db.query(
        CityParent.title.label("province_title"),
        func.count(models.User.id).label('user_count')
    ).join(models.City, models.User.city_id == models.City.id)\
     .join(CityParent, models.City.parent_id == CityParent.id)\
     .group_by(CityParent.title)\
     .order_by(func.count(models.User.id).desc()).all()

    report_data = []
    for row in report_query:
        percentage = (row.user_count / total_users) * 100
        report_data.append({
            "province": row.province_title,
            "count": row.user_count,
            "percentage": round(percentage, 1)
        })

    return report_data

@app.put("/admin/questions/{question_id}")
def update_contest_question(
    question_id: int, 
    question_update: Dict[str, Any], # استفاده از دیکشنری برای مپ کردن فیلدهای قدیمی فرانت‌ند
    db: Session = Depends(database.get_db), 
    current_admin: models.User = Depends(require_admin)
):
    db_question = db.query(models.Question).filter(models.Question.id == question_id).first()
    if not db_question:
        raise HTTPException(status_code=404, detail="سوال یافت نشد")

    contest = db.query(models.Contest).filter(models.Contest.id == db_question.contest_id).first()
    if not contest:
        raise HTTPException(status_code=404, detail="مسابقه متصل به این سوال یافت نشد")

    _assert_contest_questions_editable(contest)

    # مپینگ فیلد متنی قدیمی به فیلد title جدید
    db_question.title = question_update.get("text", db_question.title)
    db_question.description = question_update.get("description", db_question.description)
    db.commit()

    # 🌟 مپینگ فوق‌العاده هوشمند: اگر فرانت‌ند سیستم گزینه‌های سنتی ۱ تا ۴ را فرستاد، آن‌ها را در جدول جدید ریلیشن‌ها سینک کن
    if "option_1" in question_update:
        # حذف گزینه‌های قدیمی سوال
        db.query(models.Answer).filter(models.Answer.question_id == question_id).delete()
        
        correct_opt = int(question_update.get("correct_option", 1))
        options_list = [
            question_update.get("option_1"),
            question_update.get("option_2"),
            question_update.get("option_3"),
            question_update.get("option_4")
        ]
        
        for idx, opt_text in enumerate(options_list):
            if opt_text:
                db_ans = models.Answer(
                    question_id=question_id,
                    title=opt_text,
                    is_correct=1 if (idx + 1) == correct_opt else 0
                )
                db.add(db_ans)
        db.commit()
    
    db.refresh(db_question)
    return {"status": "success", "message": "سوال با موفقیت ویرایش شد"}

@app.get("/admin/users/{user_id}/detail")
def get_user_detail(user_id: UUID, db: Session = Depends(database.get_db), current_admin: models.User = Depends(require_admin)):
    user = db.query(models.User).filter(models.User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="کاربر یافت نشد")
        
    history_records = []
    
    # فیلتر مسابقات حذف نشده از پرونده ادمین
    subs = db.query(models.Subscription)\
             .join(models.Contest, models.Subscription.contest_id == models.Contest.id)\
             .filter(
                 models.Subscription.user_id == user_id,
                 models.Contest.deleted_at == None
             ).all()
             
    for s in subs:
        if s.contest:
            # 🌟 فیکس نهایی: فیلد time_left شما زمان مصرف شده را مستقیم دارد؛ پس بدون تفریق آن را به ثانیه تبدیل می‌کنیم
            time_taken = 0
            if s.time_left:
                time_taken = (s.time_left.hour * 3600) + (s.time_left.minute * 60) + s.time_left.second

            history_records.append({
                "contest_id": s.contest.id,
                "contest_title": s.contest.title,
                "score": s.score or 0,
                "time_taken": time_taken # ارسال مستقیم زمان واقعی مصرف شده به فرانت‌ند
            })
            
    return {
        "id": user.id,
        "first_name": user.first_name,
        "last_name": user.last_name,
        "phone": user.phone_number,
        "national_id": user.national_id,
        "province": user.city.parent.title if (user.city and user.city.parent) else "---",
        "city": user.city.title if user.city else "---",
        "gender": user.gender,
        "is_admin": True if user.admin else False,
        "birth_date": jdatetime.date.fromgregorian(date=user.birth_date).strftime('%Y/%m/%d') if user.birth_date else "",
        "history": history_records
    }

@app.put("/admin/users/{user_id}/update")
def update_admin_user_profile(
    user_id: UUID, 
    payload: dict, 
    db: Session = Depends(database.get_db), 
    current_admin: models.User = Depends(require_admin)
):
    user = db.query(models.User).filter(models.User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="کاربر یافت نشد")
        
    user.first_name = payload.get("first_name", user.first_name)
    user.last_name = payload.get("last_name", user.last_name)
    user.phone_number = payload.get("phone", payload.get("phone_number", user.phone_number))
    user.national_id = payload.get("national_id", user.national_id)
    
    if "gender" in payload:
        user.gender = payload.get("gender")
    
    if "city_id" in payload:
        user.city_id = payload.get("city_id")
        
    if "birth_date" in payload and payload.get("birth_date"):
        try:
            normalized_date = fa_to_en_digits(payload.get("birth_date"))
            user.birth_date = jdatetime.datetime.strptime(normalized_date, '%Y/%m/%d').togregorian().date()
        except Exception as e:
            print(f"⚠️ خطای تبدیل تاریخ تولد در پنل ادمین: {e}")
            
    # 🌟 مدیریت هوشمند جدول admins بر اساس مقدار کلید is_admin ارسالی از فرانت‌ند
    if "is_admin" in payload:
        is_admin_requested = payload.get("is_admin")
        
        # چک کردن وضعیت فعلی کاربر در جدول ادمین‌ها
        existing_admin = db.query(models.Admin).filter(models.Admin.user_id == user_id).first()
        
        if is_admin_requested and not existing_admin:
            # اگر فرانت‌ند گفته ادمین شود ولی ردیف ندارد -> ردیف جدید بساز
            new_admin = models.Admin(user_id=user_id, is_active=1)
            db.add(new_admin)
        elif not is_admin_requested and existing_admin:
            # اگر فرانت‌ند گفته کاربر عادی شود ولی ردیف دارد -> ردیف را پاک کن
            db.delete(existing_admin)
    
    db.commit()
    return {"status": "success", "message": "اطلاعات کاربر با موفقیت ویرایش شد"}

@app.get("/admin/users/{user_id}/contests/{contest_id}/answers")
def get_admin_user_answers(
    user_id: UUID,
    contest_id: int,
    db: Session = Depends(database.get_db),
    current_admin: models.User = Depends(require_admin)
):
    """واکشی کارنامه تشریحی بر اساس ساختار ریلیشنال دیتابیس امتداد امام و فیلد is_chosen"""
    
    # ۱. پیدا کردن سابسکریپشن آزمون کاربر
    subscription = db.query(models.Subscription).filter(
        models.Subscription.user_id == user_id,
        models.Subscription.contest_id == contest_id
    ).first()
    
    if not subscription:
        raise HTTPException(status_code=404, detail="پاسخنامه‌ای برای این کاربر یافت نشد")
        
    # ۲. واکشی فقط سوالاتی که واقعاً به این کاربر تخصیص داده شده‌اند
    assigned_rows = db.query(models.SubscriptionQuestions).filter(
        models.SubscriptionQuestions.subscription_id == subscription.id,
        models.SubscriptionQuestions.deleted_at == None
    ).order_by(models.SubscriptionQuestions.id.asc()).all()

    assigned_question_ids = [row.question_id for row in assigned_rows]

    if not assigned_question_ids:
        return []

    questions = db.query(models.Question).filter(
        models.Question.id.in_(assigned_question_ids),
        models.Question.contest_id == contest_id,
        models.Question.is_active == 1,
        models.Question.deleted_at == None
    ).all()

    questions_by_id = {q.id: q for q in questions}
    
    results = []
    for idx, assigned_row in enumerate(assigned_rows):
        q = questions_by_id.get(assigned_row.question_id)
        if not q:
            continue

        # واکشی گزینه‌های سوال با چیدمان ثابت صعودی (گزینه ۱ تا ۴)
        options_data = db.query(models.Answer).filter(
            models.Answer.question_id == q.id,
            models.Answer.deleted_at == None
        ).order_by(models.Answer.id.asc()).all()
        
        options_text_list = [opt.title for opt in options_data]
        
        # ۳. پیدا کردن ردیف گزینه صحیح (عدد ۱ تا ۴) بر اساس فیلد is_correct
        correct_idx = 1
        for o_idx, opt in enumerate(options_data):
            if opt.is_correct == 1:
                correct_idx = o_idx + 1
                break
                
        # 🌟 ۴. شاه‌کلید فیکس: استخراج گزینه انتخابی کاربر از جداول رابطه‌ای دیتابیس شما
        selected_option_idx = None
        
        # سطر سوال از همان لیست تخصیص‌یافته
        sub_question = assigned_row
        
        if sub_question:
            # پیدا کردن پاسخی که کاربر علامت زده است (is_chosen == 1)
            chosen_answer_record = db.query(models.SubscriptionAnswer).filter(
                models.SubscriptionAnswer.subscription_question_id == sub_question.id,
                models.SubscriptionAnswer.is_chosen == 1
            ).first()
            
            if chosen_answer_record:
                # تبدیل آیدی دیتابیس به ردیف گزینه‌های ۱ تا ۴ جهت انطباق با فرانت‌ند
                for o_idx, opt in enumerate(options_data):
                    if opt.id == chosen_answer_record.answer_id:
                        selected_option_idx = o_idx + 1
                        break
                        
        results.append({
            "question_index": idx + 1,
            "title": q.title,
            "options": options_text_list,
            "selected_option": selected_option_idx,  # عدد ۱ تا ۴ انتخابی کاربر (یا None اگر جواب نداده)
            "correct_answer": correct_idx          # عدد ۱ تا ۴ کلید صحیح
        })
        
    return results

@app.put("/admin/contests/{contest_id}/certificate-template")
def update_certificate_template(contest_id: int, data: schemas.CertificateTemplateUpdate, db: Session = Depends(database.get_db), current_admin: models.User = Depends(require_admin)):
    contest = db.query(models.Contest).filter(
        models.Contest.id == contest_id,
        models.Contest.deleted_at.is_(None),
    ).first()
    if not contest:
        raise HTTPException(status_code=404, detail="مسابقه مورد نظر یافت نشد")

    _lock_contest_certificate(db, contest_id)
    cert = _contest_certificate(contest)
    if not _certificate_enabled(cert):
        raise HTTPException(
            status_code=400,
            detail="این مسابقه بدون گواهی است. ابتدا نوع گواهی را در صفحه ویرایش مسابقه تعیین کنید.",
        )

    _apply_certificate_template(db, cert, data.model_dump(exclude_unset=True))
    db.commit()

    _invalidate_contest_caches(contest_id)
    return {"status": "success", "message": "تنظیمات گواهی با موفقیت ذخیره شد"}

def _export_report_row(row, participated: bool) -> Dict[str, Any]:
    return {
        "نام": row.first_name or "---",
        "نام خانوادگی": row.last_name or "---",
        "شماره تماس": row.phone_number or "---",
        "شناسه کیف پول": row.wallet_code if row.wallet_code is not None else "---",
        "ملیت": "اتباع غیرایرانی" if row.is_iranian is False else "ایرانی",
        "کد ملی / شناسه اتباع": row.national_id or "---",
        "استان": row.province or "---",
        "شهرستان": row.city or "---",
        "نام مسابقه": row.contest_title if participated else "شرکت نکرده",
        "نمره": f"{row.score or 0}%" if participated else "---",
        "زمان (ثانیه)": _subscription_time_taken_seconds(row.time_left) if participated else "---",
        "تاریخ ثبت‌نام": row.created_at.strftime("%Y/%m/%d") if row.created_at else "---",
    }

@app.get("/admin/export-data")
def get_export_data(contest_id: Optional[int] = None, db: Session = Depends(database.get_db), current_admin: models.User = Depends(require_admin)):
    """خروجی اکسل؛ یک کوئری واحد (بدون N+1) با همان منطق استان/شهرستان لیست کاربران"""
    user_city = aliased(models.City)
    parent_city = aliased(models.City)
    user_columns = (
        models.User.first_name,
        models.User.last_name,
        models.User.phone_number,
        models.User.wallet_code,
        models.User.national_id,
        models.User.is_iranian,
        models.User.created_at,
        user_city.title.label("city"),
        case((parent_city.id.isnot(None), parent_city.title), else_=user_city.title).label("province"),
    )

    if contest_id is not None:
        rows = (
            db.query(
                *user_columns,
                models.Contest.title.label("contest_title"),
                models.Subscription.score.label("score"),
                models.Subscription.time_left.label("time_left"),
            )
            .select_from(models.Subscription)
            .join(models.User, models.User.id == models.Subscription.user_id)
            .join(models.Contest, models.Contest.id == models.Subscription.contest_id)
            .outerjoin(user_city, user_city.id == models.User.city_id)
            .outerjoin(parent_city, parent_city.id == user_city.parent_id)
            .filter(
                models.Subscription.contest_id == contest_id,
                models.Subscription.deleted_at.is_(None),
                models.User.deleted_at.is_(None),
            )
            .order_by(
                func.coalesce(models.Subscription.score, 0).desc(),
                func.coalesce(models.Subscription.updated_at, models.Subscription.created_at).asc().nullsfirst(),
                models.Subscription.id.asc(),
            )
            .all()
        )
        return [_export_report_row(r, participated=True) for r in rows]

    latest_subscription = (
        db.query(
            models.Subscription.user_id.label("user_id"),
            models.Subscription.score.label("score"),
            models.Subscription.time_left.label("time_left"),
            models.Contest.title.label("contest_title"),
        )
        .join(models.Contest, models.Contest.id == models.Subscription.contest_id)
        .filter(models.Subscription.deleted_at.is_(None), models.Contest.deleted_at.is_(None))
        .distinct(models.Subscription.user_id)
        .order_by(
            models.Subscription.user_id,
            models.Subscription.created_at.desc().nullslast(),
            models.Subscription.id.desc(),
        )
        .subquery()
    )
    rows = (
        db.query(
            *user_columns,
            latest_subscription.c.contest_title,
            latest_subscription.c.score,
            latest_subscription.c.time_left,
        )
        .select_from(models.User)
        .outerjoin(user_city, user_city.id == models.User.city_id)
        .outerjoin(parent_city, parent_city.id == user_city.parent_id)
        .outerjoin(latest_subscription, latest_subscription.c.user_id == models.User.id)
        .filter(models.User.deleted_at.is_(None))
        .order_by(models.User.created_at.desc().nullslast(), models.User.id)
        .all()
    )
    return [_export_report_row(r, participated=r.contest_title is not None) for r in rows]
    
# =====================================================================
# بخش پنجم و پایانی فایل main.py: صدور گواهی مدیریت، بنرها و آنالیز دیتابیس
# =====================================================================

@app.get("/admin/users/{user_id}/contests/{contest_id}/certificate/download")
def generate_user_certificate_image(
    user_id: UUID,
    contest_id: int,
    db: Session = Depends(database.get_db),
    current_admin: models.User = Depends(require_admin)
):
    user = db.query(models.User).filter(models.User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="کاربر یافت نشد")

    cert, issuance, error = _issue_user_certificate(db, user, contest_id)
    if error:
        raise HTTPException(status_code=error[0], detail=error[1])
        
    # --- بخش اصلاح شده برای واکشی نمره و ارسال به تابع رندر ---
    user_sub = db.query(models.Subscription).filter(
        models.Subscription.user_id == user.id, 
        models.Subscription.contest_id == contest_id
    ).first()
    user_score = user_sub.score if (user_sub and user_sub.score is not None) else 0

    render_data = _build_certificate_render_data(user, cert, issuance, score=user_score)
    # -----------------------------------------------------------

    # Return the pooled connection before the slow image work.
    db.close()

    try:
        canvas = draw_certificate_canvas(render_data)
    except Exception:
        logger.exception(f"Admin certificate render failed for contest {contest_id}, user {user_id}")
        raise HTTPException(status_code=500, detail="خطا در رندر تصویر گواهی‌نامه")

    response_headers = {
        "Content-Disposition": f"attachment; filename=admin_user_{user_id}_cert.png"
    }
    return StreamingResponse(canvas, media_type="image/png", headers=response_headers)

@app.post("/admin/banners")
def create_banner(banner_data: schemas.BannerCreate, db: Session = Depends(database.get_db), current_admin: models.User = Depends(require_admin)):
    db_banner = models.Banner(
        title=banner_data.title,
        link_url=banner_data.link_url,
        image_url=banner_data.image_url,
        status=banner_data.status or "active"
    )
    db.add(db_banner)
    db.commit()
    db.refresh(db_banner)
    return {"message": "بنر با موفقیت ذخیره شد", "banner_id": db_banner.id}

@app.get("/admin/banners")
def get_all_banners_admin(db: Session = Depends(database.get_db), current_admin: models.User = Depends(require_admin)):
    return db.query(models.Banner).order_by(models.Banner.id.desc()).all()

@app.delete("/admin/banners/{banner_id}")
def delete_banner_admin(banner_id: int, db: Session = Depends(database.get_db), current_admin: models.User = Depends(require_admin)):
    db_banner = db.query(models.Banner).filter(models.Banner.id == banner_id).first()
    if not db_banner:
        raise HTTPException(status_code=404, detail="بنر یافت نشد")
    db.delete(db_banner)
    db.commit()
    return {"message": "بنر با موفقیت حذف شد"}

@app.patch("/admin/banners/{banner_id}/toggle")
def toggle_banner_admin(banner_id: int, db: Session = Depends(database.get_db), current_admin: models.User = Depends(require_admin)):
    db_banner = db.query(models.Banner).filter(models.Banner.id == banner_id).first()
    if not db_banner:
        raise HTTPException(status_code=404, detail="بنر یافت نشد")
    db_banner.status = "inactive" if db_banner.status == "active" else "active"
    db.commit()
    db.refresh(db_banner)
    return {"message": "وضعیت بنر به روزرسانی شد", "status": db_banner.status}

@app.get("/banners")
def get_active_banners(db: Session = Depends(database.get_db), current_user: models.User = Depends(auth.get_current_user)):
    # دریافت بنرهای فعال برای صفحه اصلی فرانت‌ند
    return db.query(models.Banner).filter(models.Banner.status == "active").all()

@app.patch("/admin/contests/{contest_id}")
def update_contest(
    contest_id: int, 
    contest_data: dict, 
    db: Session = Depends(database.get_db), 
    current_admin: models.User = Depends(require_admin)
):
    """ویرایش فوق‌امن مسابقه و سینک خودکار قالب گواهی بدون ریسک خطای ۵۰۰ و CORS"""
    db_contest = db.query(models.Contest).filter(models.Contest.id == contest_id).first()
    if not db_contest:
        raise HTTPException(status_code=404, detail="مسابقه یافت نشد")
    
    now = utc_now()

    for key, value in contest_data.items():
        if value is None:
            continue
            
        if key == "time_limit":
            minutes = int(value or 10)
            db_contest.max_time = time(hour=minutes // 60, minute=minutes % 60)
            
        elif key == "start_time" and isinstance(value, str):
            try: db_contest.start_time = to_utc_naive(datetime.fromisoformat(value.replace('Z', '+00:00')))
            except ValueError: pass
                
        elif key == "end_time" and isinstance(value, str):
            try: db_contest.end_time = to_utc_naive(datetime.fromisoformat(value.replace('Z', '+00:00')))
            except ValueError: pass
            
        elif key == "status":
            # max_time is the per-user exam duration; the scheduled end_time stays as set.
            if value in ("active", "resume"):
                db_contest.status = "active"
                db_contest.start_time = now
            elif value == "ended":
                db_contest.status = "ended"
                db_contest.end_time = now
            else:
                db_contest.status = value
                
        # 🌟 تغییر کلیدی: بروزرسانی نوع گواهی مسابقه در صورت تغییر در فرم
        elif key == "certificate_type":
            if value != "none" and value not in CERTIFICATE_TYPE_LABELS:
                raise HTTPException(status_code=400, detail="نوع گواهی نامعتبر است")
            _lock_contest_certificate(db, contest_id)
            cert = _contest_certificate(db_contest)
            if value == "none":
                # Soft-disable: the template and signers stay for when the certificate is re-enabled.
                if cert: cert.is_active = 0
            else:
                title_str = f"گواهی {CERTIFICATE_TYPE_LABELS[value]} - دوره {contest_data.get('title') or db_contest.title}"
                if cert:
                    cert.title = title_str
                    cert.is_active = 1
                else:
                    db_contest.certificates.append(
                        models.Certificate(title=title_str, content="بدین‌وسیله گواهی می‌شود...", is_active=1)
                    )

        # 🌟 فیکس اصلی: فقط فیلدهای متنی و عددی مجاز را تغییر بده تا دیتابیس روی ریلیشن‌ها کرش نکند
        elif key in ["title", "description", "image_url", "poster_url", "video_url", "audio_url", "question_limit", "is_active", "success_message", "failure_message", "sms_message"]:
            setattr(db_contest, key, value)
    
    # 🌟 هوشمندسازی: اگر دیتای قالب گواهی همزمان با این فرم پست شده بود، همین‌جا ذخیره‌اش کن
    if CERTIFICATE_TEMPLATE_KEYS & contest_data.keys():
        _lock_contest_certificate(db, contest_id)
        cert = _contest_certificate(db_contest)
        if _certificate_enabled(cert):
            db.flush()
            _apply_certificate_template(db, cert, contest_data)

    # مدیریت تغییرات بخش جوایز
    if "award" in contest_data and contest_data["award"]:
        try:
            db.query(models.AwardContest).filter(models.AwardContest.contest_id == contest_id).delete()
            awards_list = contest_data["award"]
            if isinstance(awards_list, str): awards_list = json.loads(awards_list)
            if isinstance(awards_list, list):
                for aw in awards_list:
                    rank_num = int(aw.get('rank', 1))
                    award_title = aw.get('title', '').strip()
                    if not award_title: continue
                    db_award = db.query(models.Award).filter(models.Award.title == award_title).first()
                    if not db_award:
                        db_award = models.Award(title=award_title)
                        db.add(db_award)
                        db.commit()
                        db.refresh(db_award)
                    db.add(models.AwardContest(contest_id=contest_id, award_id=db_award.id, number=rank_num))
        except Exception as e:
            print(f"⚠️ خطا در به‌روزرسانی جوایز: {e}")

    # مدیریت پیوست جزوه
    if "file_url" in contest_data and contest_data["file_url"]:
        db.query(models.Attachment).filter(models.Attachment.contest_id == contest_id, models.Attachment.file_type == "pdf").delete()
        db.add(models.Attachment(contest_id=contest_id, file_name="جزوه راهنمای دوره", file_url=contest_data["file_url"], file_type="pdf", file_size=0))

    db.commit()
    db.refresh(db_contest)
    _invalidate_contest_caches(contest_id)

    return {
        "message": "مسابقه و گواهی متصل به آن با موفقیت ویرایش شدند",
        "status": db_contest.status,
        "start_time": iso_utc(db_contest.start_time),
        "end_time": iso_utc(db_contest.end_time)
    }

@app.get("/admin/contests/{contest_id}/questions", response_model=List[schemas.Question])
def get_admin_questions_list(
    contest_id: int, 
    db: Session = Depends(database.get_db),
    current_admin: models.User = Depends(require_admin) # امنیت روت برای ادمین
):
    contest = db.query(models.Contest).filter(models.Contest.id == contest_id).first()
    if not contest:
        raise HTTPException(status_code=404, detail="مسابقه یافت نشد")
        
    # واکشی ۱۰۰٪ تمام سوالات (بدون محدودیت ۱۵ تایی) همراه با لود تضمینی گزینه‌ها و وضعیت پاسخ صحیح
    questions = db.query(models.Question)\
                  .filter(models.Question.contest_id == contest_id, models.Question.deleted_at == None)\
                  .options(joinedload(models.Question.answers))\
                  .all()
                  
    return questions

_ANALYTICS_TIME_BUCKETS = (
    (300, "کمتر از ۵ دقیقه"),
    (600, "۵ تا ۱۰ دقیقه"),
    (900, "۱۰ تا ۱۵ دقیقه"),
    (1200, "۱۵ تا ۲۰ دقیقه"),
    (1500, "۲۰ تا ۲۵ دقیقه"),
)
_ANALYTICS_TIME_OVERFLOW_LABEL = "بیش از ۲۵ دقیقه"


def _analytics_time_distribution(db: Session, contest_id: int):
    """توزیع زمانی شرکت‌کنندگان با GROUP BY؛ خروجی: (payload نمودار، تعداد کل شرکت‌کنندگان)"""
    seconds = func.coalesce(extract("epoch", models.Subscription.time_left), 0)
    bucket = case(
        *[(seconds < limit, idx) for idx, (limit, _) in enumerate(_ANALYTICS_TIME_BUCKETS)],
        else_=len(_ANALYTICS_TIME_BUCKETS),
    ).label("bucket")

    bucketed = (
        db.query(bucket)
        .filter(
            models.Subscription.contest_id == contest_id,
            models.Subscription.deleted_at.is_(None),
        )
        .subquery()
    )
    counts = dict(
        db.query(bucketed.c.bucket, func.count())
        .group_by(bucketed.c.bucket)
        .all()
    )

    labels = [label for _, label in _ANALYTICS_TIME_BUCKETS] + [_ANALYTICS_TIME_OVERFLOW_LABEL]
    payload = [{"name": label, "users": counts.get(idx, 0)} for idx, label in enumerate(labels)]
    return payload, sum(counts.values())


def _analytics_location_and_gender(db: Session, contest_id: int):
    """پراکندگی استان/شهر و جنسیت با یک کوئری GROUP BY روی شرکت‌کنندگان مسابقه"""
    UserCity = aliased(models.City)
    ParentCity = aliased(models.City)

    province_col = case(
        (ParentCity.id.isnot(None), ParentCity.title),
        (UserCity.id.isnot(None), UserCity.title),
        else_="نامشخص",
    ).label("province")
    city_col = case(
        (ParentCity.id.isnot(None), UserCity.title),
        (UserCity.id.isnot(None), "مرکز استان"),
        else_="نامشخص",
    ).label("city")

    located = (
        db.query(province_col, city_col, models.User.gender.label("gender"))
        .select_from(models.Subscription)
        .join(models.User, models.User.id == models.Subscription.user_id)
        .outerjoin(UserCity, UserCity.id == models.User.city_id)
        .outerjoin(ParentCity, ParentCity.id == UserCity.parent_id)
        .filter(
            models.Subscription.contest_id == contest_id,
            models.Subscription.deleted_at.is_(None),
        )
        .subquery()
    )
    rows = (
        db.query(located.c.province, located.c.city, located.c.gender, func.count())
        .group_by(located.c.province, located.c.city, located.c.gender)
        .all()
    )

    province_map: Dict[str, Dict[str, Any]] = {}
    gender_map = {"مرد": 0, "زن": 0}
    for province, city, gender, count in rows:
        entry = province_map.setdefault(province, {"count": 0, "cities": {}})
        entry["count"] += count
        entry["cities"][city] = entry["cities"].get(city, 0) + count
        if gender == "male":
            gender_map["مرد"] += count
        elif gender == "female":
            gender_map["زن"] += count

    province_stats = []
    for province, data in province_map.items():
        cities_list = [{"city": c, "count": n} for c, n in data["cities"].items()]
        cities_list.sort(key=lambda x: x["count"], reverse=True)
        province_stats.append({"province": province, "count": data["count"], "cities": cities_list})
    province_stats.sort(key=lambda x: x["count"], reverse=True)

    gender_stats = [
        {"gender": "مرد", "count": gender_map["مرد"]},
        {"gender": "زن", "count": gender_map["زن"]},
    ]
    return province_stats, gender_stats


def _analytics_question_stats(db: Session, contest_id: int, total_participants: int) -> List[Dict[str, Any]]:
    """آمار درست/غلط هر سوال؛ گزینه‌ها در یک کوئری و پاسخ‌های صحیح با یک GROUP BY شمارش می‌شوند"""
    questions = (
        db.query(models.Question.id, models.Question.title)
        .filter(
            models.Question.contest_id == contest_id,
            models.Question.deleted_at.is_(None),
        )
        .order_by(models.Question.id.asc())
        .all()
    )
    if not questions:
        return []
    question_ids = [q.id for q in questions]

    answers = (
        db.query(models.Answer.question_id, models.Answer.id, models.Answer.title, models.Answer.is_correct)
        .filter(
            models.Answer.question_id.in_(question_ids),
            models.Answer.deleted_at.is_(None),
        )
        .order_by(models.Answer.question_id.asc(), models.Answer.id.asc())
        .all()
    )
    options_by_question: Dict[int, List[str]] = {}
    correct_by_question: Dict[int, Dict[str, int]] = {}
    for ans in answers:
        options = options_by_question.setdefault(ans.question_id, [])
        options.append(ans.title)
        if ans.is_correct == 1:
            correct_by_question[ans.question_id] = {"answer_id": ans.id, "index": len(options)}

    correct_counts: Dict[tuple, int] = {}
    correct_answer_ids = [c["answer_id"] for c in correct_by_question.values()]
    if correct_answer_ids:
        rows = (
            db.query(
                models.SubscriptionQuestions.question_id,
                models.SubscriptionAnswer.answer_id,
                func.count(models.SubscriptionAnswer.id),
            )
            .join(
                models.SubscriptionQuestions,
                models.SubscriptionAnswer.subscription_question_id == models.SubscriptionQuestions.id,
            )
            .join(
                models.Subscription,
                models.SubscriptionQuestions.subscription_id == models.Subscription.id,
            )
            .filter(
                models.Subscription.contest_id == contest_id,
                models.Subscription.deleted_at.is_(None),
                models.SubscriptionQuestions.question_id.in_(question_ids),
                models.SubscriptionQuestions.deleted_at.is_(None),
                models.SubscriptionAnswer.is_chosen == 1,
                models.SubscriptionAnswer.deleted_at.is_(None),
                models.SubscriptionAnswer.answer_id.in_(correct_answer_ids),
            )
            .group_by(models.SubscriptionQuestions.question_id, models.SubscriptionAnswer.answer_id)
            .all()
        )
        correct_counts = {(qid, aid): n for qid, aid, n in rows}

    questions_payload = []
    for idx, q in enumerate(questions):
        correct = correct_by_question.get(q.id)
        correct_count = correct_counts.get((q.id, correct["answer_id"]), 0) if correct else 0
        questions_payload.append({
            "question_index": idx + 1,
            "title": q.title,
            "correct": correct_count,
            "incorrect": max(0, total_participants - correct_count),
            "options": options_by_question.get(q.id, []),
            "correct_answer": correct["index"] if correct else 1,
        })
    return questions_payload


@app.get("/admin/contests/{contest_id}/analytics")
def get_contest_analytics(
    contest_id: int,
    request: Request,
    db: Session = Depends(database.get_db),
    current_admin: models.User = Depends(require_admin),
):
    cors_headers = _cors_headers_for_request(request)
    
    cache_key = f"cache:contest:{contest_id}:analytics:v2"
    cached = _cache_get_json(cache_key)
    if cached is not None:
        return JSONResponse(status_code=200, content=cached, headers=cors_headers)

    contest_exists = db.query(models.Contest.id).filter(models.Contest.id == contest_id).first()
    if not contest_exists:
        return JSONResponse(status_code=404, content={"detail": "مسابقه یافت نشد"}, headers=cors_headers)

    time_payload, total_participants = _analytics_time_distribution(db, contest_id)
    province_stats, gender_stats = _analytics_location_and_gender(db, contest_id)
    questions_payload = _analytics_question_stats(db, contest_id, total_participants)

    payload = {
        "time_distribution": time_payload,
        "questions_stats": questions_payload,
        "province_stats": province_stats,
        "gender_stats": gender_stats # 🌟 ارسال دیتای جنسیت به فرانت‌ند
    }
    _cache_set_json(cache_key, payload, CACHE_TTL_ANALYTICS)
    return JSONResponse(status_code=200, content=payload, headers=cors_headers)

PREVIEW_HANDOFF_TTL_SECONDS = 60


class PreviewHandoffExchange(BaseModel):
    code: str = Field(..., min_length=20, max_length=128)


@app.post("/admin/preview-handoff")
def create_preview_handoff(current_admin: models.User = Depends(require_admin)):
    """Single-use code that lets the user app open an admin session without tokens in the URL."""
    code = secrets.token_urlsafe(32)
    try:
        r.set(f"preview_handoff:{code}", str(current_admin.id), ex=PREVIEW_HANDOFF_TTL_SECONDS)
    except redis.RedisError as e:
        logger.error(f"Preview handoff store failed: {e}")
        raise HTTPException(status_code=503, detail="سرویس موقتاً در دسترس نیست. لطفاً دوباره تلاش کنید.")
    return {"code": code, "expires_in": PREVIEW_HANDOFF_TTL_SECONDS}


@app.post("/auth/handoff")
def exchange_preview_handoff(payload: PreviewHandoffExchange, db: Session = Depends(database.get_db)):
    try:
        admin_id = r.getdel(f"preview_handoff:{payload.code}")
    except redis.RedisError as e:
        logger.error(f"Preview handoff exchange failed: {e}")
        raise HTTPException(status_code=503, detail="سرویس موقتاً در دسترس نیست. لطفاً دوباره تلاش کنید.")
    if not admin_id:
        raise HTTPException(status_code=401, detail="لینک پیش‌نمایش منقضی شده است. دوباره از پنل مدیریت اقدام کنید.")

    user = db.query(models.User).filter(models.User.id == UUID(admin_id)).first()
    if not auth.is_account_usable(user) or not user.admin or user.admin.is_active == 0:
        raise HTTPException(status_code=401, detail="دسترسی مدیریت معتبر نیست.")

    return {
        "access_token": auth.create_access_token(data={"sub": user.phone_number, "is_admin": True}),
        "refresh_token": auth.create_refresh_token(data={"sub": user.phone_number}),
        "token_type": "bearer",
        "is_admin": True,
    }


@app.post("/auth/refresh")
def refresh_access_token(payload: dict, db: Session = Depends(database.get_db)):
    refresh_token = payload.get("refresh_token")
    if not refresh_token:
        raise HTTPException(status_code=400, detail="ریفرش توکن ارسال نشده است")
        
    try:
        decoded_data = jwt.decode(refresh_token, SECRET_KEY, algorithms=[ALGORITHM], options={"verify_signature": True, "verify_exp": True})
        if decoded_data.get("type") != "refresh":
            raise HTTPException(status_code=401, detail="توکن نامعتبر است")

        username: str = decoded_data.get("sub")
        
        if username is None:
            raise HTTPException(status_code=401, detail="توکن نامعتبر است")

        user = db.query(models.User).filter(models.User.phone_number == username).first()
        if not user or not getattr(user, "is_active", 1):
            raise HTTPException(status_code=401, detail="کاربر یافت نشد یا غیرفعال است")

        # Recompute privilege from admins table — never trust JWT claim after demotion
        is_admin = bool(user.admin and user.admin.is_active == 1)
            
        access_token_expires = timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
        new_access_token = create_jwt_token(
            data={"sub": username, "is_admin": is_admin, "type": "access"}, 
            expires_delta=access_token_expires
        )
        # Rotate refresh token so long sessions (exams) stay alive
        new_refresh_token = auth.create_refresh_token(data={"sub": username})
        
        return {
            "access_token": new_access_token,
            "refresh_token": new_refresh_token,
            "token_type": "bearer"
        }
        
    except JWTError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="ریفرش توکن منقضی یا نامعتبر شده است. لطفاً دوباره لاگین کنید"
        )
    
@app.post("/submissions")
def submit_exam_results(
    payload: dict,
    background_tasks: BackgroundTasks,
    db: Session = Depends(database.get_db),
    current_user: models.User = Depends(auth.get_current_user)
):
    contest_id = payload.get("contest_id")
    time_taken = payload.get("time_taken", 0)
    answers_map = payload.get("answers_map", {}) # دکشنری ارسالی فرانت‌ند به فرمت {question_id: option_id}
    
    # ۱. واکشی سوالات حذف نشده‌ی این مسابقه برای محاسبه امن نمره در سرور
    questions = db.query(models.Question).filter(
        models.Question.contest_id == contest_id,
        models.Question.deleted_at == None
    ).all()
    
    if not questions:
        raise HTTPException(status_code=400, detail="این مسابقه سوالی ندارد")

    if not answers_map:
        raise HTTPException(status_code=400, detail="پاسخی ارسال نشده است")

    contest = db.query(models.Contest).filter(models.Contest.id == contest_id).first()

    sub = db.query(models.Subscription).filter(
        models.Subscription.user_id == current_user.id,
        models.Subscription.contest_id == contest_id
    ).first()

    questions_by_id = {q.id: q for q in questions}

    # Denominator = exactly the questions assigned to this user (not the full contest bank).
    assigned_rows = []
    if sub:
        assigned_rows = db.query(models.SubscriptionQuestions).filter(
            models.SubscriptionQuestions.subscription_id == sub.id,
            models.SubscriptionQuestions.deleted_at == None
        ).all()

    if assigned_rows:
        assigned_question_ids = [row.question_id for row in assigned_rows]
    else:
        # Frontend must send every assigned question key, with null for unanswered ones.
        assigned_question_ids = [int(q_id) for q_id in answers_map.keys()]

    total_assigned = len(assigned_question_ids)
    if total_assigned == 0:
        raise HTTPException(status_code=400, detail="سوالی برای محاسبه نمره یافت نشد")

    # ۲. مقایسه انتخاب‌های کاربر با گزینه‌های صحیح — فقط روی سوالات تخصیص‌یافته
    correct_count = 0
    for q_id in assigned_question_ids:
        user_option_id = answers_map.get(str(q_id))
        if user_option_id is None:
            user_option_id = answers_map.get(q_id)

        if user_option_id is None:
            continue  # blank: counts against score, but NOT in correct_count

        q = questions_by_id.get(int(q_id))
        if not q:
            continue

        correct_option = next(
            (ans for ans in q.answers if ans.is_correct == 1 and ans.deleted_at is None),
            None,
        )
        if correct_option and int(user_option_id) == correct_option.id:
            correct_count += 1

    score_percentage = (correct_count / total_assigned) * 100
    
    # تبدیل ثانیه‌های فرانت‌ند به شیء استاندارد Time دیتابیس
    t_seconds = int(payload.get("time_taken", 0))
    time_obj = time(hour=(t_seconds // 3600) % 24, minute=(t_seconds % 3600) // 60, second=t_seconds % 60)
    
    if not sub:
        sub = models.Subscription(
            user_id=current_user.id,
            contest_id=contest_id,
            score=round(score_percentage),
            time_left=time_obj, 
            is_left=1
        )
        db.add(sub)
        db.commit()
        db.refresh(sub)
    else:
        sub.score = round(score_percentage)
        sub.time_left = time_obj 
        sub.is_left = 1
        db.commit()
        db.refresh(sub)
        
    # 🌟 شاه‌کلید فیکس: پاکسازی پاسخ‌های قدیمی همین کاربر (برای جلوگیری از رکوردهای تکراری در صورت ثبت مجدد)
    existing_qs = db.query(models.SubscriptionQuestions).filter(models.SubscriptionQuestions.subscription_id == sub.id).all()
    for eq in existing_qs:
        db.query(models.SubscriptionAnswer).filter(models.SubscriptionAnswer.subscription_question_id == eq.id).delete()
    db.query(models.SubscriptionQuestions).filter(models.SubscriptionQuestions.subscription_id == sub.id).delete()
    db.commit()

    # Persist the full assigned set (including unanswered). Recalculate depends on this denominator.
    sq_result = db.execute(
        insert(models.SubscriptionQuestions).returning(
            models.SubscriptionQuestions.id,
            models.SubscriptionQuestions.question_id,
        ),
        [
            {"subscription_id": sub.id, "question_id": int(q_id)}
            for q_id in assigned_question_ids
        ],
    )
    sq_id_by_question = {row.question_id: row.id for row in sq_result}

    answered_items = []
    for q_id in assigned_question_ids:
        a_id = answers_map.get(str(q_id))
        if a_id is None:
            a_id = answers_map.get(q_id)
        if a_id is not None:
            answered_items.append((int(q_id), int(a_id)))

    if answered_items:
        db.execute(
            insert(models.SubscriptionAnswer),
            [
                {
                    "subscription_question_id": sq_id_by_question[q_id],
                    "answer_id": a_id,
                    "is_chosen": 1,
                }
                for q_id, a_id in answered_items
            ],
        )

    db.commit()

    invalidate_leaderboard_cache(contest_id)

    sms_text = contest.sms_message.strip() if contest and contest.sms_message else ""
    user_phone = current_user.phone_number
    if sms_text and user_phone:
        background_tasks.add_task(sms_service.send_sms, user_phone, sms_text)
    
    return {
        "score": round(score_percentage),
        "correct_count": correct_count,
        "total_questions": total_assigned
    }


def _recalculate_subscription_score(
    db: Session,
    sub: models.Subscription,
    questions_by_id: Dict[int, models.Question],
) -> Optional[int]:
    """Recompute score from stored answers. Returns None if no assigned questions."""
    assigned_rows = (
        db.query(models.SubscriptionQuestions)
        .filter(
            models.SubscriptionQuestions.subscription_id == sub.id,
            models.SubscriptionQuestions.deleted_at == None,
        )
        .all()
    )

    total_assigned = len(assigned_rows)
    if total_assigned == 0:
        return None

    correct_count = 0
    for sq in assigned_rows:
        chosen = (
            db.query(models.SubscriptionAnswer)
            .filter(models.SubscriptionAnswer.subscription_question_id == sq.id)
            .filter(
                (models.SubscriptionAnswer.is_chosen == 1)
                | (models.SubscriptionAnswer.is_chosen == None)
            )
            .first()
        )
        if not chosen:
            continue

        q = questions_by_id.get(sq.question_id)
        if not q:
            continue

        correct_option = next(
            (ans for ans in q.answers if ans.is_correct == 1 and ans.deleted_at is None),
            None,
        )
        if correct_option and int(chosen.answer_id) == correct_option.id:
            correct_count += 1

    return round((correct_count / total_assigned) * 100)


@app.post("/admin/contests/{contest_id}/recalculate-scores")
def admin_recalculate_contest_scores(
    contest_id: int,
    target_user_id: Optional[str] = None,
    dry_run: bool = True,
    db: Session = Depends(database.get_db),
    current_admin: models.User = Depends(require_admin),
):
    """
    Temporary admin utility — recalculate subscription scores from stored answers.
    Swagger workflow:
      1) target_user_id + dry_run=true  → preview one user
      2) target_user_id + dry_run=false → apply one user
      3) omit target_user_id + dry_run=true → preview entire contest
      4) omit target_user_id + dry_run=false → apply entire contest
    """
    contest = (
        db.query(models.Contest)
        .filter(models.Contest.id == contest_id, models.Contest.deleted_at == None)
        .first()
    )
    if not contest:
        raise HTTPException(status_code=404, detail="مسابقه یافت نشد")

    parsed_user_id = None
    if target_user_id is not None and str(target_user_id).strip():
        try:
            parsed_user_id = UUID(str(target_user_id).strip())
        except ValueError:
            raise HTTPException(status_code=400, detail="target_user_id نامعتبر است")

    questions = (
        db.query(models.Question)
        .filter(
            models.Question.contest_id == contest_id,
            models.Question.deleted_at == None,
        )
        .options(joinedload(models.Question.answers))
        .all()
    )
    questions_by_id = {q.id: q for q in questions}

    query = db.query(models.Subscription).filter(
        models.Subscription.contest_id == contest_id,
        models.Subscription.deleted_at == None,
    )
    if parsed_user_id is not None:
        query = query.filter(models.Subscription.user_id == parsed_user_id)

    subscriptions = query.all()
    if parsed_user_id is not None and not subscriptions:
        raise HTTPException(
            status_code=404,
            detail="اشتراکی برای این کاربر در این مسابقه یافت نشد",
        )

    details: List[Dict[str, Any]] = []
    processed = 0

    for sub in subscriptions:
        new_score = _recalculate_subscription_score(db, sub, questions_by_id)
        if new_score is None:
            continue

        processed += 1
        old_score = sub.score if sub.score is not None else 0

        if new_score != old_score:
            details.append({
                "user_id": str(sub.user_id),
                "old_score": old_score,
                "new_score": new_score,
            })
            if not dry_run:
                sub.score = new_score

    if not dry_run and details:
        db.commit()
        _invalidate_contest_caches(contest_id)

    return {
        "dry_run": dry_run,
        "processed": processed,
        "changes_found": len(details),
        "details": details,
    }


@app.get("/admin/contests/{contest_id}/participants")
def get_admin_contest_participants(
    contest_id: int,
    search: Optional[str] = None,
    sort_by: Optional[str] = None,
    db: Session = Depends(database.get_db),
    current_admin: models.User = Depends(require_admin)
):
    """واکشی امن لیست شرکت‌کنندگان مسابقه مخصوص پنل مدیریت"""
    # استفاده از Left Outer Join (اختیاری) تا اگر کاربری دیتایش ناقص بود هم کل لیست کرش نکند
    query = db.query(models.Subscription).filter(
        models.Subscription.contest_id == contest_id,
        models.Subscription.deleted_at == None
    )
    
    if search and search.strip() and search != "undefined":
        search_filter = f"%{search.strip()}%"
        query = query.join(models.User).filter(
            (models.User.first_name.like(search_filter)) |
            (models.User.last_name.like(search_filter)) |
            (models.User.national_id.like(search_filter))
        )

    if sort_by == "lowest_score":
        query = query.order_by(models.Subscription.score.asc(), models.Subscription.created_at.desc())
    elif sort_by == "recent_participation":
        query = query.order_by(models.Subscription.created_at.desc())
    elif sort_by == "recent_registration":
        query = query.join(models.User).order_by(models.User.created_at.desc())
    elif sort_by == "youngest":
        query = query.join(models.User).order_by(
            models.User.birth_date.desc().nullslast(),
            models.Subscription.created_at.desc(),
        )
    elif sort_by == "oldest":
        query = query.join(models.User).order_by(
            models.User.birth_date.asc().nullslast(),
            models.Subscription.created_at.desc(),
        )
    elif sort_by == "highest_score":
        query = query.order_by(
            models.Subscription.score.desc(),
            # TODO: Temporary bypass for time_taken — FCFS by submit completion (updated_at)
            # models.Subscription.time_left.asc().nullslast(),
            models.Subscription.updated_at.asc().nullslast(),
        )
    else:
        query = query.order_by(
            models.Subscription.score.desc(),
            # TODO: Temporary bypass for time_taken — FCFS by submit completion (updated_at)
            # models.Subscription.time_left.asc().nullslast(),
            models.Subscription.updated_at.asc().nullslast(),
        )
        
    subscriptions = query.options(joinedload(models.Subscription.user)).all()
    results = []
    for sub in subscriptions:
        # سوپاپ اطمینان برای جلوگیری از کرش در صورت حذف شدن فیزیکی یک کاربر
        if not sub.user:
            continue
            
        time_taken_seconds = 0
        if sub.time_left:
            if hasattr(sub.time_left, "hour"):
                time_taken_seconds = (sub.time_left.hour * 3600) + (sub.time_left.minute * 60) + sub.time_left.second
            else:
                try: time_taken_seconds = int(sub.time_left)
                except Exception as e:
                    logger.warning(f"Error calculating time taken: {e}")
                    time_taken_seconds = 0
                
        national_id = sub.user.national_id or "----"
        last_four = national_id[-4:] if len(national_id) >= 4 else national_id
        
        results.append({
            "user_id": sub.user_id,
            "name": f"{sub.user.first_name} {sub.user.last_name or ''}".strip() or "کاربر بدون نام",
            "score": sub.score if sub.score is not None else 0,
            "time": time_taken_seconds,
            "time_taken": time_taken_seconds,
            "last_four_id": last_four
        })
        
    for idx, item in enumerate(results):
        item["rank"] = idx + 1
        
    return results

# ==========================================
# Admin: notifications
# ==========================================
@app.post("/admin/notifications", response_model=schemas.NotificationAdminOut, status_code=status.HTTP_201_CREATED)
def create_notification(
    payload: schemas.NotificationCreate,
    db: Session = Depends(database.get_db),
    current_admin: models.User = Depends(require_admin),
):
    if payload.user_id is not None:
        target = (
            db.query(models.User.id)
            .filter(models.User.id == payload.user_id, models.User.deleted_at.is_(None))
            .first()
        )
        if not target:
            raise HTTPException(status_code=404, detail="کاربر مورد نظر یافت نشد")

    notification = models.Notification(
        title=payload.title,
        content=payload.content,
        is_global=1 if payload.is_global else 0,
    )
    db.add(notification)
    db.flush()

    if payload.user_id is not None:
        db.add(models.NotificationUsers(notification_id=notification.id, user_id=payload.user_id, is_viewed=0))

    db.commit()
    db.refresh(notification)
    return {
        "id": notification.id,
        "title": notification.title,
        "content": notification.content,
        "is_global": bool(notification.is_global),
        "user_id": payload.user_id,
        "created_at": notification.created_at,
    }

# ==========================================
# Admin: Automated Bale Payments List
# ==========================================
BALE_PAYMENT_STATUSES = ("pending", "paid", "failed", "expired", "mismatched")

@app.get("/admin/transactions")
def get_admin_transactions(
    status_filter: Optional[str] = Query(None, alias="status"),
    search: Optional[str] = None,
    skip: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=200),
    db: Session = Depends(database.get_db),
    current_admin: models.User = Depends(require_admin),
):
    if status_filter is not None and status_filter not in BALE_PAYMENT_STATUSES:
        raise HTTPException(status_code=400, detail="وضعیت تراکنش نامعتبر است")

    # ابتدا فاکتورهای منقضی شده را بروز می‌کنیم تا ادمین وضعیت دقیق را ببیند
    bale_direct.expire_overdue(db)

    base = (
        db.query(models.BaleDirectPayment)
        .join(models.User, models.User.id == models.BaleDirectPayment.user_id)
    )

    if search and search.strip():
        raw = fa_to_en_digits(search.strip())
        term = f"%{raw}%"
        full_name = func.concat(
            func.coalesce(models.User.first_name, ""),
            " ",
            func.coalesce(models.User.last_name, ""),
        )
        conditions = [
            full_name.ilike(term),
            models.User.phone_number.ilike(term),
            models.BaleDirectPayment.payload_id.ilike(term),
            models.BaleDirectPayment.tracking_code.ilike(term),
        ]
        if raw.isdigit() and len(raw) <= 9:
            conditions.append(models.User.wallet_code == int(raw))
        base = base.filter(or_(*conditions))

    counts = dict(
        base.with_entities(models.BaleDirectPayment.status, func.count(models.BaleDirectPayment.id))
        .group_by(models.BaleDirectPayment.status)
        .all()
    )

    query = base.filter(models.BaleDirectPayment.status == status_filter) if status_filter else base
    total_count = query.count()
    rows = (
        query.with_entities(
            models.BaleDirectPayment,
            models.User.first_name,
            models.User.last_name,
            models.User.phone_number,
            models.User.wallet_code,
        )
        .order_by(models.BaleDirectPayment.created_at.desc())
        .offset(skip)
        .limit(limit)
        .all()
    )

    items = [
        {
            "id": str(tx.id),
            "user_id": str(tx.user_id),
            "user_name": f"{first_name or ''} {last_name or ''}".strip() or "کاربر بدون نام",
            "phone_number": phone_number,
            "wallet_code": wallet_code,
            "amount_irt": tx.amount_irt,
            "actual_charged_irr": tx.actual_charged_irr,
            "payload_id": tx.payload_id,
            "tracking_code": tx.tracking_code,
            "status": tx.status,
            "created_at": tx.created_at.isoformat() if tx.created_at else None,
        }
        for tx, first_name, last_name, phone_number, wallet_code in rows
    ]

    return {
        "items": items,
        "total_count": total_count,
        "status_counts": {s: counts.get(s, 0) for s in BALE_PAYMENT_STATUSES},
    }


@app.post("/admin/certificate-purchases/{purchase_id}/refund")
def refund_certificate_purchase(
    purchase_id: int,
    db: Session = Depends(database.get_db),
    current_admin: models.User = Depends(require_admin),
):
    """Refund a certificate purchase to the user's wallet and remove the purchase row.

    Also deactivates any active CertificateUser issuance for that (user, contest)
    so the refunded purchase cannot keep unlocking downloads.
    """
    try:
        purchase = (
            db.query(models.CertificatePurchase)
            .filter(models.CertificatePurchase.id == purchase_id)
            .with_for_update()
            .first()
        )
        if not purchase:
            raise HTTPException(status_code=404, detail="خرید گواهی یافت نشد.")

        user = (
            db.query(models.User)
            .filter(models.User.id == purchase.user_id)
            .with_for_update()
            .first()
        )
        if not user:
            raise HTTPException(status_code=404, detail="کاربر صاحب خرید یافت نشد.")

        admin_row = current_admin.admin
        if not admin_row:
            raise HTTPException(status_code=403, detail="دسترسی ادمین معتبر نیست.")

        refund_irt = int(purchase.amount_paid_irt or 0)
        if refund_irt <= 0:
            raise HTTPException(status_code=400, detail="مبلغ خرید برای بازپرداخت معتبر نیست.")

        contest_id = purchase.contest_id
        user_id = purchase.user_id

        user.wallet_balance = (user.wallet_balance or 0) + refund_irt

        now = utc_now()
        issuances = (
            db.query(models.CertificateUser)
            .join(models.Certificate, models.Certificate.id == models.CertificateUser.certificate_id)
            .filter(
                models.CertificateUser.user_id == user_id,
                models.Certificate.contest_id == contest_id,
                models.CertificateUser.deleted_at.is_(None),
                models.CertificateUser.is_active == 1,
            )
            .with_for_update()
            .all()
        )
        deactivated_ids = []
        for issuance in issuances:
            issuance.is_active = 0
            issuance.deleted_at = now
            deactivated_ids.append(issuance.id)

        db.delete(purchase)
        db.add(
            models.AdminLog(
                admin_id=admin_row.id,
                action="certificate_purchase_refund",
                target_model="certificate_purchases",
                target_id=purchase_id,
                description=(
                    f"purchase_id={purchase_id}; user_id={user_id}; contest_id={contest_id}; "
                    f"refunded_irt={refund_irt}; deactivated_issuances={deactivated_ids}"
                ),
            )
        )
        db.commit()
        db.refresh(user)
    except HTTPException:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        logger.exception(f"Failed to refund certificate purchase {purchase_id}")
        raise HTTPException(status_code=500, detail="خطا در بازپرداخت خرید گواهی.")

    return {
        "id": purchase_id,
        "contest_id": contest_id,
        "user_id": str(user_id),
        "refunded_irt": refund_irt,
        "wallet_balance": user.wallet_balance or 0,
        "deactivated_issuances": deactivated_ids,
        "message": "مبلغ خرید گواهی به کیف پول کاربر بازگردانده شد.",
    }


@app.post("/admin/transactions/{payment_id}/resolve")
def resolve_admin_transaction(
    payment_id: UUID,
    payload: schemas.BalePaymentResolveRequest,
    db: Session = Depends(database.get_db),
    current_admin: models.User = Depends(require_admin),
):
    """Resolve a mismatched Bale payment: credit the actual charged amount or mark failed."""
    try:
        row = (
            db.query(models.BaleDirectPayment)
            .filter(models.BaleDirectPayment.id == payment_id)
            .with_for_update()
            .first()
        )
        if not row:
            raise HTTPException(status_code=404, detail="تراکنش یافت نشد.")

        if row.status != models.BaleDirectPaymentStatus.mismatched.value:
            raise HTTPException(
                status_code=400,
                detail="فقط تراکنش‌های با وضعیت «مغایرت مبلغ» قابل رسیدگی هستند.",
            )

        user = (
            db.query(models.User)
            .filter(models.User.id == row.user_id)
            .with_for_update()
            .first()
        )
        if not user:
            raise HTTPException(status_code=404, detail="کاربر صاحب تراکنش یافت نشد.")

        admin_row = current_admin.admin
        if not admin_row:
            raise HTTPException(status_code=403, detail="دسترسی ادمین معتبر نیست.")

        note = (payload.note or "").strip() or None
        credited_irt = 0

        if payload.action == "credit_actual":
            if not row.actual_charged_irr or int(row.actual_charged_irr) <= 0:
                raise HTTPException(
                    status_code=400,
                    detail="مبلغ واقعی پرداخت‌شده برای این تراکنش ثبت نشده است.",
                )
            credited_irt = int(row.actual_charged_irr) // 10
            if credited_irt <= 0:
                raise HTTPException(
                    status_code=400,
                    detail="مبلغ واقعی برای شارژ کیف پول معتبر نیست.",
                )
            user.wallet_balance = (user.wallet_balance or 0) + credited_irt
            row.status = models.BaleDirectPaymentStatus.paid.value
            action_name = "bale_payment_resolve_credit_actual"
            description = (
                f"payment_id={row.id}; credited_irt={credited_irt}; "
                f"actual_charged_irr={row.actual_charged_irr}; "
                f"invoice_amount_irt={row.amount_irt}"
                + (f"; note={note}" if note else "")
            )
        else:
            row.status = models.BaleDirectPaymentStatus.failed.value
            action_name = "bale_payment_resolve_mark_failed"
            description = (
                f"payment_id={row.id}; actual_charged_irr={row.actual_charged_irr}; "
                f"invoice_amount_irt={row.amount_irt}"
                + (f"; note={note}" if note else "")
            )

        db.add(
            models.AdminLog(
                admin_id=admin_row.id,
                action=action_name,
                target_model="bale_direct_payments",
                target_id=None,
                description=description,
            )
        )
        db.commit()
        db.refresh(row)
        db.refresh(user)
    except HTTPException:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        logger.exception(f"Failed to resolve Bale payment {payment_id}")
        raise HTTPException(status_code=500, detail="خطا در رسیدگی به تراکنش.")

    return {
        "id": str(row.id),
        "status": row.status,
        "amount_irt": row.amount_irt,
        "actual_charged_irr": row.actual_charged_irr,
        "credited_irt": credited_irt if payload.action == "credit_actual" else 0,
        "wallet_balance": user.wallet_balance or 0,
        "message": (
            "مبلغ واقعی به کیف پول کاربر شارژ شد."
            if payload.action == "credit_actual"
            else "تراکنش به‌عنوان ناموفق ثبت شد."
        ),
    }


# ==========================================
# Bale Direct Payment Init & Webhook
# ==========================================
class BaleInitRequest(BaseModel):
    amount: int = Field(..., description="مبلغ به تومان")

@app.post("/bale/init", tags=["Wallet"])
def init_bale_payment(
    payload: BaleInitRequest,
    db: Session = Depends(database.get_db),
    current_user: models.User = Depends(auth.get_current_user)
):
    if not bale_direct.provider_token_configured():
        logger.error("BALE_PROVIDER_TOKEN is not configured; refusing /bale/init")
        raise HTTPException(
            status_code=503,
            detail="تنظیمات درگاه پرداخت بله کامل نیست. لطفاً بعداً دوباره تلاش کنید.",
        )
    if payload.amount < models.BALE_DIRECT_MIN_AMOUNT_IRT or payload.amount > models.BALE_DIRECT_MAX_AMOUNT_IRT:
        raise HTTPException(
            status_code=400,
            detail=f"مبلغ باید بین {models.BALE_DIRECT_MIN_AMOUNT_IRT:,} تا {models.BALE_DIRECT_MAX_AMOUNT_IRT:,} تومان باشد."
        )
    try:
        payment = bale_direct.create_payment(db, current_user.id, payload.amount)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"Payment init error: {e}")
        raise HTTPException(status_code=500, detail="خطا در ایجاد فاکتور پرداخت.")

    deep_link = bale_direct.generate_deep_link(payment.payload_id)
    if not deep_link:
        raise HTTPException(status_code=503, detail="تنظیمات ربات بله کامل نیست.")

    return {
        "payload_id": payment.payload_id,
        "deep_link": deep_link
    }

def _bale_secret_problem(candidate: Optional[str]) -> Optional[str]:
    expected = os.getenv("BALE_WEBHOOK_SECRET", "").strip()
    if not expected:
        return "BALE_WEBHOOK_SECRET is not set"
    if not candidate:
        return "request carries no secret"
    if not secrets.compare_digest(candidate.strip().encode(), expected.encode()):
        return "secret mismatch"
    return None

def _process_bale_update(raw: bytes) -> None:
    try:
        update = json.loads(raw)
    except Exception as e:
        # Malformed JSON will not succeed on retry — acknowledge and drop.
        logger.warning(f"Ignoring malformed Bale update: {e}")
        return
    if isinstance(update, dict):
        # DB/system errors propagate to the webhook handler (HTTP 500 → Bale retry).
        bale_direct.process_update_dict(update)

async def _handle_bale_webhook(request: Request, secret_candidate: Optional[str]):
    problem = _bale_secret_problem(secret_candidate)
    if problem:
        logger.warning(f"Rejected Bale webhook call: {problem}")
        return JSONResponse(status_code=403, content={"ok": False})

    raw = await request.body()
    try:
        await run_in_threadpool(_process_bale_update, raw)
    except Exception as e:
        logger.error(f"Bale webhook processing failed (returning 500 for retry): {e}")
        return JSONResponse(status_code=500, content={"ok": False})
    return {"ok": True}

@app.post("/webhook/bale", include_in_schema=False)
async def bale_webhook(request: Request):
    return await _handle_bale_webhook(request, request.headers.get("X-Telegram-Bot-Api-Secret-Token"))

@app.post("/webhook/bale/{secret}", include_in_schema=False)
async def bale_webhook_with_path_secret(secret: str, request: Request):
    return await _handle_bale_webhook(request, secret)

@app.get("/certificates/verify/{serial_number}", tags=["Certificates"])
def verify_certificate(
    serial_number: str,
    k: str = Query(..., min_length=8, max_length=32, description="کد اصالت برگرفته از شناسه کاربر"),
    db: Session = Depends(database.get_db),
):
    """استعلام عمومی اصالت گواهی از طریق اسکن QR Code"""
    normalized_serial = fa_to_en_digits(serial_number).strip()
    if not normalized_serial.isdigit():
        raise HTTPException(status_code=404, detail="گواهی معتبری با این مشخصات یافت نشد.")

    serial_int = int(normalized_serial)
    issuance = (
        db.query(models.CertificateUser)
        .filter(models.CertificateUser.serial_number == serial_int)
        .first()
    )
    if not issuance:
        raise HTTPException(status_code=404, detail="گواهی معتبری با این مشخصات یافت نشد.")

    expected_code = _certificate_verify_code(issuance.user_id, issuance.serial_number)
    if not secrets.compare_digest(k.strip().lower(), expected_code):
        raise HTTPException(status_code=404, detail="گواهی معتبری با این مشخصات یافت نشد.")

    if issuance.deleted_at is not None or issuance.is_active == 0:
        return {
            "valid": False,
            "status": "revoked",
            "message": "این گواهی‌نامه باطل شده است.",
            "serial_number": str(issuance.serial_number),
        }

    cert = db.query(models.Certificate).filter(models.Certificate.id == issuance.certificate_id).first()
    user = db.query(models.User).filter(models.User.id == issuance.user_id).first()
    contest = (
        db.query(models.Contest).filter(models.Contest.id == cert.contest_id).first()
        if cert else None
    )
    if not cert or not user or not contest or user.deleted_at is not None:
        raise HTTPException(status_code=404, detail="گواهی معتبری با این مشخصات یافت نشد.")

    sub = (
        db.query(models.Subscription)
        .filter(
            models.Subscription.user_id == user.id,
            models.Subscription.contest_id == contest.id,
            models.Subscription.deleted_at.is_(None),
        )
        .first()
    )
    score = sub.score if (sub and sub.score is not None) else 0

    nid = (user.national_id or "").strip()
    masked_nid = f"{nid[:3]}***{nid[-4:]}" if len(nid) >= 7 else "****"

    return {
        "valid": True,
        "status": "active",
        "serial_number": str(issuance.serial_number),
        "holder_name": f"{user.first_name or ''} {user.last_name or ''}".strip() or "شرکت‌کننده امتداد",
        "national_id_masked": masked_nid,
        "contest_title": contest.title,
        "certificate_title": cert.title,
        "rank": determine_rank(score),
        "issued_at": _jalali_date_from_utc(issuance.created_at).strftime("%Y/%m/%d")
        if issuance.created_at else "---",
    }