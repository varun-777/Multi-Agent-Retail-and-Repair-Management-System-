import re
import threading
import time
from collections import defaultdict, deque
from typing import Optional

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError
from pymysql.err import IntegrityError

import config
from database.connection import db_transaction, execute_query, log_audit

_ph = PasswordHasher()
_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")


class AuthError(ValueError):
    """Safe authentication or validation exception suitable for client display."""


def hash_password(plain_password: str) -> str:
    return _ph.hash(plain_password)


def verify_password(plain_password: str, password_hash: str) -> bool:
    try:
        return bool(_ph.verify(password_hash, plain_password))
    except (VerifyMismatchError, InvalidHashError):
        return False


def validate_email(email: str) -> str:
    if not isinstance(email, str):
        raise AuthError("A valid email address is required.")
    normalized = email.strip().lower()
    if len(normalized) > 255 or not _EMAIL_RE.match(normalized):
        raise AuthError("Please enter a valid email address.")
    return normalized


def validate_password_strength(password: str) -> None:
    if not isinstance(password, str) or len(password) < 8:
        raise AuthError("Password must be at least 8 characters long.")
    if len(password) > 128:
        raise AuthError("Password must be 128 characters or fewer.")


def sanitize_text(text: str, max_len: int = 2000) -> str:
    if not isinstance(text, str):
        raise ValueError("Text input must be a string.")
    cleaned = text.replace("\x00", "").strip()
    if not cleaned:
        raise ValueError("Input cannot be empty.")
    if len(cleaned) > max_len:
        raise ValueError(f"Input exceeds maximum length of {max_len} characters.")
    return cleaned


def create_access_token(customer_id: int, role: str, name: str) -> str:
    now = int(time.time())
    payload = {
        "sub": str(customer_id),
        "role": role,
        "name": name,
        "iat": now,
        "exp": now + config.TOKEN_TTL_SECONDS,
    }
    return jwt.encode(payload, config.JWT_SECRET, algorithm=config.JWT_ALGORITHM)


def get_customer_by_id(customer_id: int) -> Optional[dict]:
    return execute_query(
        """
        SELECT customer_id, name, email, phone, role, marketing_consent, is_active, created_at
        FROM customers
        WHERE customer_id = %s AND is_active = 1
        """,
        (customer_id,),
        fetch="one",
    )


def decode_access_token(token: str) -> Optional[dict]:
    if not token:
        return None
    try:
        payload = jwt.decode(
            token,
            config.JWT_SECRET,
            algorithms=[config.JWT_ALGORITHM],
        )
        cid = int(payload["sub"])
    except Exception:
        return None

    customer = get_customer_by_id(cid)
    if not customer:
        return None
    return customer


def register_customer(
    name: str,
    email: str,
    password: str,
    phone: Optional[str] = None,
    marketing_consent: bool = False,
) -> dict:
    clean_name = sanitize_text(name, max_len=120)
    clean_email = validate_email(email)
    validate_password_strength(password)
    clean_phone = phone.strip()[:30] if isinstance(phone, str) and phone.strip() else None
    pw_hash = hash_password(password)

    try:
        with db_transaction() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO customers
                        (name, email, password_hash, phone, role, marketing_consent)
                    VALUES (%s, %s, %s, %s, 'customer', %s)
                    """,
                    (
                        clean_name,
                        clean_email,
                        pw_hash,
                        clean_phone,
                        1 if marketing_consent else 0,
                    ),
                )
                customer_id = cur.lastrowid

                log_audit(
                    "customer",
                    str(customer_id),
                    "CUSTOMER_REGISTER",
                    "customer",
                    str(customer_id),
                    {"marketing_consent": bool(marketing_consent)},
                    "SUCCESS",
                    conn=conn,
                )
    except IntegrityError:
        raise AuthError("An account with this email already exists.")

    return get_customer_by_id(customer_id)


def authenticate_customer(email: str, password: str) -> dict:
    clean_email = validate_email(email)
    if not isinstance(password, str) or not password:
        raise AuthError("Invalid email or password.")

    row = execute_query(
        """
        SELECT customer_id, name, email, password_hash, phone, role, marketing_consent, is_active
        FROM customers
        WHERE email = %s
        """,
        (clean_email,),
        fetch="one",
    )

    if not row or not row["is_active"] or not verify_password(password, row["password_hash"]):
        log_audit(
            "public",
            clean_email,
            "LOGIN_FAILED",
            "customer",
            str(row["customer_id"]) if row else None,
            {"reason": "invalid_credentials"},
            "DENIED",
        )
        raise AuthError("Invalid email or password.")

    log_audit(
        row["role"],
        str(row["customer_id"]),
        "LOGIN_SUCCESS",
        "customer",
        str(row["customer_id"]),
        None,
        "SUCCESS",
    )
    return {
        "customer_id": row["customer_id"],
        "name": row["name"],
        "email": row["email"],
        "phone": row["phone"],
        "role": row["role"],
        "marketing_consent": bool(row["marketing_consent"]),
    }


class RateLimiter:
    """Thread-safe in-memory sliding-window rate limiter."""

    def __init__(self, max_requests: int, window_seconds: int) -> None:
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._lock = threading.Lock()
        self._hits: dict[str, deque[float]] = defaultdict(deque)

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        cutoff = now - self.window_seconds
        with self._lock:
            q = self._hits[key]
            while q and q[0] < cutoff:
                q.popleft()
            if len(q) >= self.max_requests:
                return False
            q.append(now)
            return True


auth_rate_limiter = RateLimiter(
    config.RATE_LIMIT_AUTH_MAX,
    config.RATE_LIMIT_WINDOW_SECONDS,
)
chat_rate_limiter = RateLimiter(
    config.RATE_LIMIT_CHAT_MAX,
    config.RATE_LIMIT_WINDOW_SECONDS,
)
