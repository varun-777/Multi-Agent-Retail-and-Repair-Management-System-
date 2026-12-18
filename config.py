import os
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent

load_dotenv(dotenv_path=BASE_DIR / ".env", override=True)

# ---------------- BUSINESS CONSTANTS ----------------
BUSINESS_NAME = "City Computers"
LOW_STOCK_THRESHOLD: int = int(os.environ.get("LOW_STOCK_THRESHOLD", "5"))
TIMEZONE: str = os.environ.get("APP_TIMEZONE", "Asia/Kolkata").strip()


def _resolve_tz():
    try:
        return ZoneInfo(TIMEZONE)
    except Exception:
        if TIMEZONE in ("Asia/Kolkata", "Asia/Calcutta", "IST"):
            return timezone(timedelta(hours=5, minutes=30))
        return datetime.now().astimezone().tzinfo


def get_local_now() -> datetime:
    """Return current wall-clock datetime in the configured store timezone (naive for MySQL comparison)."""
    return datetime.now(_resolve_tz()).replace(tzinfo=None)


def get_local_today():
    """Return today's calendar date in the configured store timezone."""
    return get_local_now().date()

# ---------------- LLM / GROQ ----------------
GROQ_API_KEY: str = os.environ.get("GROQ_API_KEY", "").strip()
GROQ_MODEL: str = os.environ.get("GROQ_MODEL", "openai/gpt-oss-120b").strip()

# ---------------- MYSQL DATABASE ----------------
DB_HOST: str = os.environ.get("DB_HOST", "127.0.0.1").strip()
DB_PORT: int = int(os.environ.get("DB_PORT", "3306").strip())
DB_NAME: str = os.environ.get("DB_NAME", "city_computers").strip()
DB_USER: str = os.environ.get("DB_USER", "root").strip()
DB_PASSWORD: str = os.environ.get("DB_PASSWORD", "").strip()

# ---------------- TELEGRAM ----------------
TELEGRAM_BOT_TOKEN: str = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
_owner_chat_raw = os.environ.get("OWNER_CHAT_ID", "0").strip()
OWNER_CHAT_ID: int = int(_owner_chat_raw) if _owner_chat_raw else 0

# ---------------- GMAIL SMTP ----------------
GMAIL_ADDRESS: str = os.environ.get("GMAIL_ADDRESS", "").strip()
GMAIL_APP_PASSWORD: str = (
    os.environ.get("GMAIL_APP_PASSWORD", "").replace(" ", "").strip()
)
OWNER_EMAIL: str = os.environ.get("OWNER_EMAIL", "").strip()

# ---------------- AUTH & SECURITY ----------------
def _load_or_create_jwt_secret() -> str:
    env_secret = (
        os.environ.get("JWT_SECRET", "").strip()
        or os.environ.get("APP_SECRET_KEY", "").strip()
    )
    if env_secret:
        return env_secret

    secret_file = BASE_DIR / ".jwt_secret"
    try:
        if secret_file.exists():
            stored = secret_file.read_text(encoding="utf-8").strip()
            if len(stored) >= 32:
                return stored
        generated = secrets.token_hex(32)
        secret_file.write_text(generated, encoding="utf-8")
        return generated
    except Exception:
        return secrets.token_hex(32)


JWT_SECRET: str = _load_or_create_jwt_secret()
JWT_ALGORITHM: str = "HS256"
SESSION_COOKIE_NAME: str = "cc_auth_token"
PUBLIC_COOKIE_NAME: str = "cc_public_session"
TOKEN_TTL_SECONDS: int = int(os.environ.get("TOKEN_TTL_SECONDS", "86400"))
TECHNICIAN_API_KEY: str = os.environ.get("TECHNICIAN_API_KEY", "").strip()

# ---------------- BACKGROUND WORKERS & EMAIL ----------------
REPAIR_POLL_INTERVAL_SECONDS: int = int(os.environ.get("REPAIR_POLL_INTERVAL_SECONDS", "5"))
EMAIL_MAX_RETRIES: int = int(os.environ.get("EMAIL_MAX_RETRIES", "3"))

# ---------------- RATE LIMITING ----------------
RATE_LIMIT_WINDOW_SECONDS: int = int(os.environ.get("RATE_LIMIT_WINDOW_SECONDS", "60"))
RATE_LIMIT_CHAT_MAX: int = int(os.environ.get("RATE_LIMIT_CHAT_MAX", "30"))
RATE_LIMIT_AUTH_MAX: int = int(os.environ.get("RATE_LIMIT_AUTH_MAX", "15"))

# ---------------- PATHS ----------------
DATA_DIR: Path = BASE_DIR / "data"
REPORTS_DIR: Path = DATA_DIR / "reports"
CHROMA_DIR: Path = DATA_DIR / "chroma"
SAMPLE_CATALOGUE_PATH: Path = DATA_DIR / "sample_catalogue.json"
TEMPLATES_DIR: Path = BASE_DIR / "templates"
STATIC_DIR: Path = BASE_DIR / "static"
LOG_FILE: Path = BASE_DIR / "team.log"
