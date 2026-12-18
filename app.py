import asyncio
import hmac
import logging
import secrets
import threading
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

import config
import owner_bot
from agents.supervisor import run_supervisor_turn
from database.connection import apply_schema, db_transaction, execute_query, log_audit
from security.auth import (
    AuthError,
    auth_rate_limiter,
    authenticate_customer,
    chat_rate_limiter,
    create_access_token,
    decode_access_token,
    register_customer,
    sanitize_text,
)
from security.context import (
    AgentRuntimeContext,
    append_conversation_message,
    create_customer_conversation,
    get_conversation_messages,
    list_customer_conversations,
    resolve_or_create_conversation,
)
from services.order_lifecycle import process_expired_pickup_orders
from tools.repair_tools import poll_completed_repairs_once, update_repair_status

# ---------------- LOGGING ----------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(message)s",
    handlers=[
        logging.FileHandler(config.LOG_FILE),
        logging.StreamHandler(),
    ],
)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("city_computers")

# Per-thread locks prevent race conditions on simultaneous requests from the same thread
_thread_locks_guard = threading.Lock()
_thread_locks: dict[str, threading.Lock] = {}


def _get_thread_lock(thread_id: str) -> threading.Lock:
    with _thread_locks_guard:
        lock = _thread_locks.get(thread_id)
        if lock is None:
            lock = threading.Lock()
            _thread_locks[thread_id] = lock
        return lock


async def _repair_notification_worker(stop_event: asyncio.Event) -> None:
    """Background worker that processes missed pickups, COMPLETED repairs in MySQL, and failed email retries."""
    log.info(
        "Background lifecycle & email outbox watcher started (interval=%ss).",
        config.REPAIR_POLL_INTERVAL_SECONDS,
    )
    while not stop_event.is_set():
        try:
            expiry_summary = await asyncio.to_thread(process_expired_pickup_orders)
            if expiry_summary.get("cancelled"):
                log.info("Missed-pickup auto-cancellation cycle: %s", expiry_summary)
        except Exception:
            log.exception("Missed-pickup auto-cancellation cycle error")

        try:
            summary = await asyncio.to_thread(poll_completed_repairs_once)
            if summary.get("processed") or summary.get("retries", {}).get("retried"):
                log.info("Background notification cycle: %s", summary)
        except Exception:
            log.exception("Repair notification background cycle error")

        try:
            await asyncio.wait_for(
                stop_event.wait(),
                timeout=max(2, config.REPAIR_POLL_INTERVAL_SECONDS),
            )
        except asyncio.TimeoutError:
            continue


@asynccontextmanager
async def lifespan(fastapi_app: FastAPI):
    try:
        await asyncio.to_thread(apply_schema)
    except Exception:
        log.exception("Failed verifying MySQL schema during startup")
    owner_bot.start_owner_bot()
    stop_event = asyncio.Event()
    watcher_task = asyncio.create_task(_repair_notification_worker(stop_event))
    try:
        yield
    finally:
        stop_event.set()
        watcher_task.cancel()
        try:
            await watcher_task
        except asyncio.CancelledError:
            pass


app = FastAPI(title="City Computers Multi-Agent Retail System", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(config.STATIC_DIR)), name="static")
templates = Jinja2Templates(directory=str(config.TEMPLATES_DIR))


# ---------------- REQUEST MODELS ----------------

class RegisterRequest(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    email: str = Field(min_length=5, max_length=255)
    password: str = Field(min_length=8, max_length=128)
    phone: Optional[str] = Field(default=None, max_length=30)
    marketing_consent: bool = False


class LoginRequest(BaseModel):
    email: str = Field(min_length=5, max_length=255)
    password: str = Field(min_length=1, max_length=128)


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=2000)
    thread_id: Optional[str] = Field(default=None, max_length=64)


class RepairStatusUpdateRequest(BaseModel):
    status: str = Field(min_length=3, max_length=32)
    technician_notes: Optional[str] = Field(default=None, max_length=1000)
    estimated_cost: Optional[float] = Field(default=None, ge=0)


class MarketingConsentRequest(BaseModel):
    marketing_consent: bool


# ---------------- AUTH & RATE LIMIT DEPENDENCIES ----------------

def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _extract_current_user(request: Request) -> Optional[dict]:
    token = request.cookies.get(config.SESSION_COOKIE_NAME)
    if not token:
        auth_header = request.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            token = auth_header[7:].strip()
    if not token:
        return None
    return decode_access_token(token)


def require_customer_user(request: Request) -> dict:
    user = _extract_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required.")
    return user


def _set_auth_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        key=config.SESSION_COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="lax",
        secure=False,
        max_age=config.TOKEN_TTL_SECONDS,
        path="/",
    )


def _safe_user_payload(user: dict) -> dict:
    return {
        "customer_id": user["customer_id"],
        "name": user["name"],
        "email": user["email"],
        "phone": user.get("phone"),
        "role": user["role"],
        "marketing_consent": bool(user.get("marketing_consent")),
    }


# ---------------- WEB & HEALTH ROUTES ----------------

@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    return templates.TemplateResponse(request, "index.html")


@app.get("/api/health")
def health():
    db_ok = False
    try:
        row = execute_query("SELECT 1 AS ok", fetch="one")
        db_ok = bool(row and row.get("ok") == 1)
    except Exception:
        db_ok = False
    return {
        "status": "ok" if db_ok else "degraded",
        "database_connected": db_ok,
        "owner_bot_ready": owner_bot.is_bot_ready(),
    }


# ---------------- AUTHENTICATION ROUTES ----------------

@app.get("/api/auth/me")
def auth_me(request: Request):
    user = _extract_current_user(request)
    if not user:
        return {"authenticated": False, "user": None}
    return {"authenticated": True, "user": _safe_user_payload(user)}


@app.post("/api/auth/register", status_code=201)
def register(payload: RegisterRequest, request: Request, response: Response):
    if not auth_rate_limiter.allow(f"reg:{_client_ip(request)}"):
        raise HTTPException(status_code=429, detail="Too many attempts. Please wait a minute.")

    try:
        user = register_customer(
            name=payload.name,
            email=payload.email,
            password=payload.password,
            phone=payload.phone,
            marketing_consent=payload.marketing_consent,
        )
    except (AuthError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception:
        log.exception("Registration failed")
        raise HTTPException(status_code=500, detail="Unable to register account right now.")

    token = create_access_token(user["customer_id"], user["role"], user["name"])
    _set_auth_cookie(response, token)
    conv = create_customer_conversation(user["customer_id"], title="Welcome Chat")
    return {
        "authenticated": True,
        "user": _safe_user_payload(user),
        "thread_id": conv["thread_id"],
    }


@app.post("/api/auth/login")
def login(payload: LoginRequest, request: Request, response: Response):
    if not auth_rate_limiter.allow(f"login:{_client_ip(request)}"):
        raise HTTPException(status_code=429, detail="Too many login attempts. Please wait a minute.")

    try:
        user = authenticate_customer(payload.email, payload.password)
    except AuthError as exc:
        raise HTTPException(status_code=401, detail=str(exc))
    except Exception:
        log.exception("Login error")
        raise HTTPException(status_code=500, detail="Unable to sign in right now.")

    token = create_access_token(user["customer_id"], user["role"], user["name"])
    _set_auth_cookie(response, token)
    _, tid = resolve_or_create_conversation(
        role=user["role"],
        customer_id=user["customer_id"],
        channel="web",
    )
    return {
        "authenticated": True,
        "user": _safe_user_payload(user),
        "thread_id": tid,
    }


@app.post("/api/auth/logout")
def logout(response: Response):
    response.delete_cookie(key=config.SESSION_COOKIE_NAME, path="/")
    return {"ok": True, "authenticated": False}


@app.patch("/api/auth/marketing-consent")
def update_marketing_consent(
    payload: MarketingConsentRequest,
    user: dict = Depends(require_customer_user),
):
    consent_val = 1 if payload.marketing_consent else 0
    with db_transaction() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE customers
                SET marketing_consent = %s
                WHERE customer_id = %s AND is_active = 1
                """,
                (consent_val, user["customer_id"]),
            )
            log_audit(
                "customer",
                str(user["customer_id"]),
                "MARKETING_CONSENT_UPDATED",
                "customer",
                str(user["customer_id"]),
                {"marketing_consent": bool(payload.marketing_consent)},
                "SUCCESS",
                conn=conn,
            )

    updated = dict(user)
    updated["marketing_consent"] = consent_val
    return {"ok": True, "user": _safe_user_payload(updated)}


# ---------------- CONVERSATION ROUTES ----------------

@app.get("/api/conversations")
def get_conversations(user: dict = Depends(require_customer_user)):
    convs = list_customer_conversations(user["customer_id"])
    for c in convs:
        if c.get("created_at"):
            c["created_at"] = c["created_at"].isoformat()
        if c.get("updated_at"):
            c["updated_at"] = c["updated_at"].isoformat()
    return {"conversations": convs}


@app.post("/api/conversations", status_code=201)
def new_conversation(user: dict = Depends(require_customer_user)):
    conv = create_customer_conversation(user["customer_id"])
    return conv


@app.get("/api/conversations/{thread_id}")
def get_conversation_history(thread_id: str, request: Request):
    user = _extract_current_user(request)
    role = user["role"] if user else "public"
    cid = user["customer_id"] if user else None

    # Validate strict ownership: never return another customer's or mismatched thread
    if role == "public":
        row = execute_query(
            "SELECT conversation_id, thread_id FROM conversations WHERE thread_id = %s AND customer_id IS NULL AND role_scope = 'public'",
            (thread_id.strip(),),
            fetch="one",
        )
    else:
        row = execute_query(
            "SELECT conversation_id, thread_id FROM conversations WHERE thread_id = %s AND customer_id = %s AND role_scope = 'customer'",
            (thread_id.strip(), cid),
            fetch="one",
        )

    if not row:
        raise HTTPException(status_code=404, detail="Conversation not found.")

    messages = get_conversation_messages(row["conversation_id"], limit=50)
    return {"thread_id": row["thread_id"], "messages": messages}


# ---------------- CHAT ROUTE (SUPERVISOR AGENT) ----------------

@app.post("/api/chat")
def chat(payload: ChatRequest, request: Request):
    user = _extract_current_user(request)
    rate_key = f"cust:{user['customer_id']}" if user else f"ip:{_client_ip(request)}"
    if not chat_rate_limiter.allow(rate_key):
        raise HTTPException(status_code=429, detail="Rate limit exceeded. Please slow down.")

    try:
        clean_message = sanitize_text(payload.message, max_len=2000)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    # Never allow web chat callers to assume 'owner' role
    if user:
        role = "customer" if user["role"] == "customer" else user["role"]
        if role == "owner":
            role = "customer"
        cid = user["customer_id"]
        cname = user["name"]
        cemail = user["email"]
    else:
        role = "public"
        cid = None
        cname = None
        cemail = None

    conv_id, verified_tid = resolve_or_create_conversation(
        role=role,
        customer_id=cid,
        requested_thread_id=payload.thread_id,
        channel="web",
    )

    lock = _get_thread_lock(verified_tid)
    with lock:
        history = get_conversation_messages(conv_id, limit=16)
        user_msg_row = append_conversation_message(
            conv_id,
            "user",
            clean_message,
            update_title=clean_message,
        )

        ctx = AgentRuntimeContext(
            role=role,
            thread_id=verified_tid,
            channel="web",
            customer_id=cid,
            customer_name=cname,
            customer_email=cemail,
            request_nonce=secrets.token_hex(8),
        )

        try:
            outcome = run_supervisor_turn(
                user_message=clean_message,
                history=history,
                context=ctx,
            )
        except Exception as exc:
            log.exception("Supervisor execution error (thread=%s)", verified_tid)
            if "rate_limit" in str(exc).lower() or "429" in str(exc):
                raise HTTPException(
                    status_code=503,
                    detail="Our AI assistant is temporarily busy due to rate limits. Please try again in a moment.",
                )
            raise HTTPException(
                status_code=500,
                detail="Sorry, our assistant encountered an issue. Please try again.",
            )

        pending_orders = outcome.get("pending_orders") or []
        assistant_meta = {"pending_orders": pending_orders} if pending_orders else None
        assistant_msg_row = append_conversation_message(
            conv_id,
            "assistant",
            outcome["reply"],
            metadata=assistant_meta,
        )

    return {
        "thread_id": verified_tid,
        "role": role,
        "reply": outcome["reply"],
        "pending_orders": pending_orders,
        "user_message": user_msg_row,
        "assistant_message": assistant_msg_row,
    }


# ---------------- ORDERS & REPAIRS ROUTES ----------------

@app.get("/api/orders")
def list_my_orders(user: dict = Depends(require_customer_user)):
    orders = execute_query(
        """
        SELECT order_id, order_number, status, total_amount, rejection_reason,
               original_booking_date, pickup_date, collected_at, cancelled_at,
               cancellation_type, cancellation_reason,
               customer_notes, created_at, reviewed_at
        FROM orders
        WHERE customer_id = %s
        ORDER BY created_at DESC
        LIMIT 25
        """,
        (user["customer_id"],),
        fetch="all",
    )
    for o in orders:
        o["total_amount"] = float(o["total_amount"])
        for dt_key in ("original_booking_date", "pickup_date", "collected_at", "cancelled_at", "created_at", "reviewed_at"):
            if o.get(dt_key):
                o[dt_key] = o[dt_key].isoformat()
    return {"orders": orders}


@app.get("/api/orders/{order_number}/status")
def get_my_order_status(order_number: str, user: dict = Depends(require_customer_user)):
    clean_num = order_number.strip().upper()
    order = execute_query(
        """
        SELECT order_id, order_number, status, total_amount, rejection_reason,
               original_booking_date, pickup_date, collected_at, cancelled_at,
               cancellation_type, cancellation_reason,
               customer_notes, created_at, reviewed_at
        FROM orders
        WHERE order_number = %s AND customer_id = %s
        """,
        (clean_num, user["customer_id"]),
        fetch="one",
    )
    if not order:
        raise HTTPException(status_code=404, detail="Order not found.")

    items = execute_query(
        """
        SELECT oi.product_id, oi.quantity, oi.unit_price, oi.line_total, p.brand, p.model
        FROM order_items oi
        JOIN products p ON oi.product_id = p.product_id
        WHERE oi.order_id = %s
        """,
        (order["order_id"],),
        fetch="all",
    )
    return {
        "order_number": order["order_number"],
        "status": order["status"],
        "total_amount_inr": float(order["total_amount"]),
        "original_booking_date": order["original_booking_date"].isoformat() if order.get("original_booking_date") else None,
        "pickup_date": order["pickup_date"].isoformat() if order.get("pickup_date") else None,
        "collected_at": order["collected_at"].isoformat() if order.get("collected_at") else None,
        "cancelled_at": order["cancelled_at"].isoformat() if order.get("cancelled_at") else None,
        "cancellation_type": order.get("cancellation_type"),
        "cancellation_reason": order.get("cancellation_reason"),
        "rejection_reason": order["rejection_reason"],
        "created_at": order["created_at"].isoformat() if order["created_at"] else None,
        "reviewed_at": order["reviewed_at"].isoformat() if order["reviewed_at"] else None,
        "items": [
            {
                "product_id": i["product_id"],
                "brand": i["brand"],
                "model": i["model"],
                "quantity": int(i["quantity"]),
                "unit_price_inr": float(i["unit_price"]),
                "line_total_inr": float(i["line_total"]),
            }
            for i in items
        ],
    }


@app.get("/api/repairs/{repair_code}")
def get_my_repair(repair_code: str, user: dict = Depends(require_customer_user)):
    code = repair_code.strip().upper()
    row = execute_query(
        """
        SELECT repair_code, device_name, issue_description, status,
               technician_notes, estimated_cost, updated_at
        FROM repairs
        WHERE repair_code = %s AND customer_id = %s
        """,
        (code, user["customer_id"]),
        fetch="one",
    )
    if not row:
        raise HTTPException(status_code=404, detail="Repair ticket not found.")
    return {
        "repair_code": row["repair_code"],
        "device_name": row["device_name"],
        "issue_description": row["issue_description"],
        "status": row["status"],
        "technician_notes": row["technician_notes"],
        "estimated_cost_inr": float(row["estimated_cost"]) if row["estimated_cost"] is not None else None,
        "updated_at": row["updated_at"].isoformat() if row["updated_at"] else None,
    }


@app.patch("/api/admin/repairs/{repair_code}/status")
def admin_update_repair_status(
    repair_code: str,
    payload: RepairStatusUpdateRequest,
    request: Request,
    x_technician_key: Optional[str] = Header(default=None),
):
    user = _extract_current_user(request)
    is_privileged_user = bool(user and user.get("role") in ("technician", "owner"))
    has_valid_api_key = bool(
        config.TECHNICIAN_API_KEY
        and x_technician_key
        and hmac.compare_digest(x_technician_key.strip(), config.TECHNICIAN_API_KEY)
    )
    if not (is_privileged_user or has_valid_api_key):
        raise HTTPException(status_code=403, detail="Technician or owner authorization required.")

    actor_type = user["role"] if is_privileged_user else "technician"
    actor_id = str(user["customer_id"]) if is_privileged_user else "api_key"

    res = update_repair_status(
        repair_code=repair_code,
        new_status=payload.status,
        technician_notes=payload.technician_notes,
        estimated_cost=payload.estimated_cost,
        actor_type=actor_type,
        actor_id=actor_id,
    )
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error", "Unable to update repair."))
    return res


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    log.exception("Unhandled error on %s", request.url.path)
    if request.url.path.startswith("/api/"):
        return JSONResponse(status_code=500, content={"detail": "Internal server error."})
    return JSONResponse(status_code=500, content={"detail": "Something went wrong."})


if __name__ == "__main__":
    import os
    import uvicorn

    host = os.environ.get("APP_HOST", "127.0.0.1")
    port = int(os.environ.get("APP_PORT", "8000"))
    print(f"Starting City Computers retail system at http://{host}:{port}")
    uvicorn.run(app, host=host, port=port, log_level="info")
