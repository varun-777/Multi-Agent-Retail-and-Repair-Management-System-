import json
import logging
import re
from datetime import date, datetime, time, timedelta
from typing import Optional

import config
from database.connection import db_transaction, execute_query, log_audit
from security.context import append_conversation_message
from tools.email_tools import send_order_status_email

log = logging.getLogger("city_computers")

AUTO_CANCEL_REASON = (
    "Automatically cancelled: order not collected within 24 hours after scheduled pickup date."
)

_EMPTY_REASON_WORDS = {"none", "na", "n/a", "null", "no", "nothing", "-"}


def parse_pickup_date_str(raw: str, reference_date: Optional[date] = None) -> date:
    """Parse flexible pickup date strings into a calendar date without guessing past the 4-day window."""
    text = (raw or "").strip()
    if not text:
        raise ValueError("Please provide a pickup date (YYYY-MM-DD).")

    ref = reference_date or config.get_local_today()
    lowered = text.lower().strip()
    if lowered == "today":
        return ref
    if lowered == "tomorrow":
        return ref + timedelta(days=1)

    # ISO YYYY-MM-DD
    try:
        return date.fromisoformat(text)
    except ValueError:
        pass

    # Explicit numeric formats
    for fmt in ("%d-%m-%Y", "%d/%m/%Y", "%Y/%m/%d", "%d %B %Y", "%d %b %Y", "%B %d %Y", "%b %d %Y", "%B %d, %Y", "%b %d, %Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue

    # Month/Day without explicit year (e.g., "8 December", "December 8")
    cleaned = re.sub(r"(\d+)(st|nd|rd|th)\b", r"\1", lowered, flags=re.IGNORECASE).replace(",", "").strip()
    for fmt in ("%d %B", "%d %b", "%B %d", "%b %d"):
        try:
            parsed_no_year = datetime.strptime(cleaned.title(), fmt)
            candidate = date(ref.year, parsed_no_year.month, parsed_no_year.day)
            if (candidate - ref).days < -180:
                candidate = date(ref.year + 1, parsed_no_year.month, parsed_no_year.day)
            return candidate
        except ValueError:
            continue

    raise ValueError(
        "Could not understand that pickup date. Please specify it as YYYY-MM-DD (e.g., 2026-12-06) or Day Month (e.g., 6 December)."
    )


def validate_pickup_date_policy(
    raw_date: str,
    original_booking_date: date,
    *,
    current_pickup_date: Optional[date] = None,
    is_modification: bool = False,
    today: Optional[date] = None,
) -> tuple[Optional[date], Optional[str]]:
    """Enforce deterministic 4-day pickup policy anchored to original_booking_date."""
    eff_today = today or config.get_local_today()
    max_allowed = original_booking_date + timedelta(days=4)

    if is_modification and current_pickup_date is not None and eff_today > current_pickup_date:
        return (
            None,
            f"Pickup date cannot be changed because the scheduled pickup date ({current_pickup_date.isoformat()}) has already passed.",
        )

    try:
        parsed = parse_pickup_date_str(raw_date, reference_date=eff_today)
    except ValueError as exc:
        return None, str(exc)

    if parsed < eff_today:
        return (
            None,
            f"Pickup date ({parsed.isoformat()}) cannot be in the past. Please select a date between {eff_today.isoformat()} and {max_allowed.isoformat()}.",
        )

    if parsed < original_booking_date:
        return (
            None,
            f"Pickup date ({parsed.isoformat()}) cannot be earlier than the original booking date ({original_booking_date.isoformat()}).",
        )

    if parsed > max_allowed:
        return (
            None,
            f"Pickup date ({parsed.isoformat()}) exceeds the 4-day limit from your original booking date ({original_booking_date.isoformat()}). Please choose a date on or before {max_allowed.isoformat()}.",
        )

    return parsed, None


def record_order_history(
    conn,
    *,
    order_id: int,
    event_type: str,
    old_status: Optional[str] = None,
    new_status: Optional[str] = None,
    old_pickup_date: Optional[date] = None,
    new_pickup_date: Optional[date] = None,
    actor_type: str = "system",
    actor_id: Optional[str] = None,
    reason: Optional[str] = None,
    details: Optional[dict] = None,
) -> None:
    """Insert an audit-grade order lifecycle transition inside the caller's transaction."""
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO order_history
                (order_id, event_type, old_status, new_status, old_pickup_date, new_pickup_date,
                 actor_type, actor_id, reason, details_json)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                order_id,
                event_type,
                old_status,
                new_status,
                old_pickup_date,
                new_pickup_date,
                actor_type,
                actor_id,
                reason[:500] if reason else None,
                json.dumps(details) if details is not None else None,
            ),
        )


def change_pickup_date_service(
    *,
    customer_id: int,
    order_number: str,
    new_pickup_date_str: str,
    today: Optional[date] = None,
) -> dict:
    """Validate and immediately persist a customer's pickup date change within the original 4-day window."""
    clean_num = (order_number or "").strip().upper()
    if not clean_num:
        return {"ok": False, "error": "Order number is required."}

    try:
        with db_transaction() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT order_id, order_number, status, original_booking_date, pickup_date,
                           collected_at, cancelled_at, created_at
                    FROM orders
                    WHERE order_number = %s AND customer_id = %s
                    FOR UPDATE
                    """,
                    (clean_num, customer_id),
                )
                order = cur.fetchone()
                if not order:
                    return {"ok": False, "error": f"Order '{clean_num}' was not found for your account."}

                if order["status"] == "COLLECTED" or order["collected_at"] is not None:
                    return {"ok": False, "error": f"Order {clean_num} has already been collected."}
                if order["status"] == "CANCELLED" or order["cancelled_at"] is not None:
                    return {"ok": False, "error": f"Order {clean_num} has already been cancelled."}
                if order["status"] == "REJECTED":
                    return {"ok": False, "error": f"Order {clean_num} was rejected and cannot be rescheduled."}
                if order["status"] not in ("PENDING", "ACCEPTED"):
                    return {"ok": False, "error": f"Order {clean_num} cannot be rescheduled in status {order['status']}."}

                orig_booking = order["original_booking_date"] or order["created_at"].date()
                current_pickup = order["pickup_date"]

                new_dt, val_err = validate_pickup_date_policy(
                    new_pickup_date_str,
                    orig_booking,
                    current_pickup_date=current_pickup,
                    is_modification=True,
                    today=today,
                )
                if val_err or new_dt is None:
                    return {
                        "ok": False,
                        "error": val_err,
                        "original_booking_date": orig_booking.isoformat(),
                        "current_pickup_date": current_pickup.isoformat() if current_pickup else None,
                        "max_allowed_pickup_date": (orig_booking + timedelta(days=4)).isoformat(),
                    }

                cur.execute(
                    """
                    UPDATE orders
                    SET pickup_date = %s,
                        original_booking_date = COALESCE(original_booking_date, %s)
                    WHERE order_id = %s
                    """,
                    (new_dt, orig_booking, order["order_id"]),
                )

                record_order_history(
                    conn,
                    order_id=order["order_id"],
                    event_type="PICKUP_DATE_CHANGED",
                    old_status=order["status"],
                    new_status=order["status"],
                    old_pickup_date=current_pickup,
                    new_pickup_date=new_dt,
                    actor_type="customer",
                    actor_id=str(customer_id),
                    details={"original_booking_date": orig_booking.isoformat()},
                )
                log_audit(
                    "customer",
                    str(customer_id),
                    "ORDER_PICKUP_DATE_CHANGED",
                    "order",
                    clean_num,
                    {
                        "old_pickup_date": current_pickup.isoformat() if current_pickup else None,
                        "new_pickup_date": new_dt.isoformat(),
                        "original_booking_date": orig_booking.isoformat(),
                    },
                    "SUCCESS",
                    conn=conn,
                )

        return {
            "ok": True,
            "order_number": clean_num,
            "status": order["status"],
            "original_booking_date": orig_booking.isoformat(),
            "old_pickup_date": current_pickup.isoformat() if current_pickup else None,
            "new_pickup_date": new_dt.isoformat(),
            "max_allowed_pickup_date": (orig_booking + timedelta(days=4)).isoformat(),
        }
    except Exception:
        log.exception("change_pickup_date_service failed for %s", clean_num)
        return {"ok": False, "error": "Unable to update pickup date right now."}


def _restore_stock_and_cancel_in_tx(
    conn,
    order: dict,
    *,
    cancellation_type: str,
    reason: str,
    actor_type: str,
    actor_id: Optional[str],
    now_dt: Optional[datetime] = None,
) -> bool:
    """Atomically cancel an order inside a locked transaction and restore deducted inventory once."""
    order_id = int(order["order_id"])
    old_status = order["status"]
    eff_now = now_dt or config.get_local_now()

    restored_now = False
    new_stock_restored = int(order.get("stock_restored") or 0)

    if int(order.get("stock_deducted") or 0) == 1 and new_stock_restored == 0:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT product_id, quantity
                FROM order_items
                WHERE order_id = %s
                ORDER BY product_id ASC
                """,
                (order_id,),
            )
            items = cur.fetchall()
            for item in items:
                cur.execute(
                    "SELECT stock_qty FROM inventory WHERE product_id = %s FOR UPDATE",
                    (item["product_id"],),
                )
                if cur.fetchone():
                    cur.execute(
                        "UPDATE inventory SET stock_qty = stock_qty + %s WHERE product_id = %s",
                        (int(item["quantity"]), item["product_id"]),
                    )
        new_stock_restored = 1
        restored_now = True

    with conn.cursor() as cur:
        # Remove completed sale record so cancelled orders never count as sales/revenue
        cur.execute("DELETE FROM sales WHERE order_id = %s", (order_id,))
        cur.execute(
            """
            UPDATE orders
            SET status = 'CANCELLED',
                cancelled_at = %s,
                cancellation_type = %s,
                cancellation_reason = %s,
                stock_restored = %s
            WHERE order_id = %s
              AND status IN ('PENDING', 'ACCEPTED')
            """,
            (eff_now, cancellation_type, reason[:500], new_stock_restored, order_id),
        )
        if cur.rowcount != 1:
            raise ValueError(f"Order {order['order_number']} could not be cancelled (status={old_status}).")

    record_order_history(
        conn,
        order_id=order_id,
        event_type=f"ORDER_CANCELLED_{cancellation_type}",
        old_status=old_status,
        new_status="CANCELLED",
        old_pickup_date=order.get("pickup_date"),
        new_pickup_date=order.get("pickup_date"),
        actor_type=actor_type,
        actor_id=actor_id,
        reason=reason,
        details={"stock_restored": restored_now},
    )
    log_audit(
        actor_type,
        actor_id,
        f"ORDER_CANCELLED_{cancellation_type}",
        "order",
        order["order_number"],
        {
            "old_status": old_status,
            "cancellation_type": cancellation_type,
            "reason": reason[:200],
            "stock_restored": restored_now,
        },
        "SUCCESS",
        conn=conn,
    )
    return restored_now


def cancel_customer_order_service(
    *,
    customer_id: int,
    order_number: str,
    cancellation_reason: str,
    today: Optional[date] = None,
) -> dict:
    """Cancel a customer's own order prior to collection without requiring owner approval."""
    clean_num = (order_number or "").strip().upper()
    if not clean_num:
        return {"ok": False, "error": "Order number is required."}

    clean_reason = (cancellation_reason or "").strip()[:500]
    if len(clean_reason) < 3 or clean_reason.lower() in _EMPTY_REASON_WORDS:
        return {
            "ok": False,
            "reason_required": True,
            "error": "Please provide a clear reason for cancelling your order.",
        }

    eff_today = today or config.get_local_today()
    now_dt = config.get_local_now()

    try:
        with db_transaction() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT o.*, c.name AS customer_name, c.email AS customer_email
                    FROM orders o
                    JOIN customers c ON o.customer_id = c.customer_id
                    WHERE o.order_number = %s AND o.customer_id = %s
                    FOR UPDATE
                    """,
                    (clean_num, customer_id),
                )
                order = cur.fetchone()
                if not order:
                    log_audit(
                        "customer",
                        str(customer_id),
                        "ORDER_CANCEL_DENIED",
                        "order",
                        clean_num,
                        {"reason": "Not found or not owned by customer"},
                        "DENIED",
                        conn=conn,
                    )
                    return {"ok": False, "error": f"Order '{clean_num}' was not found for your account."}

                if order["status"] == "COLLECTED" or order["collected_at"] is not None:
                    return {"ok": False, "error": f"Order {clean_num} has already been collected and cannot be cancelled."}
                if order["status"] == "CANCELLED" or order["cancelled_at"] is not None:
                    return {"ok": False, "error": f"Order {clean_num} has already been cancelled."}
                if order["status"] == "REJECTED":
                    return {"ok": False, "error": f"Order {clean_num} was already rejected and cannot be cancelled."}

                pickup_dt = order.get("pickup_date")
                if pickup_dt is not None and eff_today > pickup_dt:
                    return {
                        "ok": False,
                        "error": f"Order {clean_num} cannot be cancelled because its scheduled pickup date ({pickup_dt.isoformat()}) has already passed.",
                    }

                cur.execute(
                    """
                    SELECT oi.product_id, oi.quantity, oi.line_total, p.brand, p.model
                    FROM order_items oi
                    JOIN products p ON oi.product_id = p.product_id
                    WHERE oi.order_id = %s
                    """,
                    (order["order_id"],),
                )
                items = cur.fetchall()

                stock_restored = _restore_stock_and_cancel_in_tx(
                    conn,
                    order,
                    cancellation_type="CUSTOMER",
                    reason=clean_reason,
                    actor_type="customer",
                    actor_id=str(customer_id),
                    now_dt=now_dt,
                )
    except ValueError as val_err:
        return {"ok": False, "error": str(val_err)}
    except Exception:
        log.exception("cancel_customer_order_service failed for %s", clean_num)
        return {"ok": False, "error": "Unable to cancel your order right now."}

    email_res = send_order_status_email(
        to_email=order["customer_email"],
        customer_name=order["customer_name"],
        order_number=clean_num,
        status="CANCELLED",
        total_amount=float(order["total_amount"]),
        items=[
            {
                "product_id": i["product_id"],
                "brand": i["brand"],
                "model": i["model"],
                "quantity": int(i["quantity"]),
                "line_total": float(i["line_total"]),
            }
            for i in items
        ],
        pickup_date=order["pickup_date"].isoformat() if order.get("pickup_date") else None,
        cancellation_reason=clean_reason,
        cancellation_type="CUSTOMER",
    )

    return {
        "ok": True,
        "order_number": clean_num,
        "status": "CANCELLED",
        "cancellation_type": "CUSTOMER",
        "cancellation_reason": clean_reason,
        "cancelled_at": now_dt.isoformat(),
        "stock_restored": stock_restored,
        "email_delivered": bool(email_res.get("delivered")),
    }


def mark_order_collected_service(
    *,
    order_number: str,
    actor_type: str = "owner",
    actor_id: Optional[str] = None,
) -> dict:
    """Mark an ACCEPTED order as COLLECTED when the customer picks it up at the shop."""
    clean_num = (order_number or "").strip().upper()
    if not clean_num:
        return {"ok": False, "error": "Order number is required."}

    now_dt = config.get_local_now()
    try:
        with db_transaction() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT * FROM orders WHERE order_number = %s FOR UPDATE",
                    (clean_num,),
                )
                order = cur.fetchone()
                if not order:
                    return {"ok": False, "error": f"Order '{clean_num}' was not found."}
                if order["status"] == "COLLECTED" or order["collected_at"] is not None:
                    return {"ok": False, "error": f"Order {clean_num} is already marked COLLECTED."}
                if order["status"] != "ACCEPTED":
                    return {"ok": False, "error": f"Only ACCEPTED orders can be marked collected (current status: {order['status']})."}

                cur.execute(
                    "UPDATE orders SET status = 'COLLECTED', collected_at = %s WHERE order_id = %s",
                    (now_dt, order["order_id"]),
                )
                record_order_history(
                    conn,
                    order_id=order["order_id"],
                    event_type="ORDER_COLLECTED",
                    old_status="ACCEPTED",
                    new_status="COLLECTED",
                    old_pickup_date=order.get("pickup_date"),
                    new_pickup_date=order.get("pickup_date"),
                    actor_type=actor_type,
                    actor_id=actor_id,
                )
                log_audit(
                    actor_type,
                    actor_id,
                    "ORDER_COLLECTED",
                    "order",
                    clean_num,
                    {"collected_at": now_dt.isoformat()},
                    "SUCCESS",
                    conn=conn,
                )
        return {"ok": True, "order_number": clean_num, "status": "COLLECTED", "collected_at": now_dt.isoformat()}
    except Exception:
        log.exception("mark_order_collected_service failed for %s", clean_num)
        return {"ok": False, "error": "Unable to mark order as collected."}


def _append_auto_cancel_to_thread(order: dict, reason: str) -> None:
    tid = order.get("thread_id")
    if not tid:
        return
    row = execute_query(
        "SELECT conversation_id FROM conversations WHERE thread_id = %s",
        (tid,),
        fetch="one",
    )
    if not row:
        return
    pickup_str = order["pickup_date"].isoformat() if order.get("pickup_date") else "N/A"
    msg = (
        f"Order {order['order_number']} has been automatically cancelled because it was not "
        f"collected within 24 hours after the scheduled pickup date ({pickup_str})."
    )
    append_conversation_message(
        row["conversation_id"],
        "assistant",
        msg,
        metadata={
            "event": "order_auto_cancelled",
            "order_number": order["order_number"],
            "status": "CANCELLED",
            "cancellation_type": "AUTOMATIC",
            "cancellation_reason": reason,
        },
    )


def process_expired_pickup_orders(now_dt: Optional[datetime] = None) -> dict:
    """Cancel approved uncollected orders once 24 hours have elapsed after their scheduled pickup date."""
    eff_now = now_dt or config.get_local_now()
    candidates = execute_query(
        """
        SELECT order_id, order_number, pickup_date
        FROM orders
        WHERE status = 'ACCEPTED'
          AND pickup_date IS NOT NULL
          AND collected_at IS NULL
          AND cancelled_at IS NULL
        ORDER BY pickup_date ASC, order_id ASC
        LIMIT 50
        """,
        fetch="all",
    )

    processed = 0
    cancelled = 0
    restored_count = 0
    emailed = 0
    cancelled_orders: list[str] = []

    for cand in candidates:
        pdate = cand["pickup_date"]
        if isinstance(pdate, datetime):
            pdate = pdate.date()
        # Grace period ends at the end of the day following scheduled pickup_date (pickup_date + 24h)
        deadline = datetime.combine(pdate + timedelta(days=1), time(23, 59, 59))
        if eff_now <= deadline:
            continue

        processed += 1
        order_row = None
        items = []
        stock_restored = False

        try:
            with db_transaction() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT o.*, c.name AS customer_name, c.email AS customer_email
                        FROM orders o
                        JOIN customers c ON o.customer_id = c.customer_id
                        WHERE o.order_id = %s
                        FOR UPDATE
                        """,
                        (cand["order_id"],),
                    )
                    order_row = cur.fetchone()
                    if (
                        not order_row
                        or order_row["status"] != "ACCEPTED"
                        or order_row["collected_at"] is not None
                        or order_row["cancelled_at"] is not None
                        or order_row["pickup_date"] is None
                    ):
                        continue

                    cur.execute(
                        """
                        SELECT oi.product_id, oi.quantity, oi.line_total, p.brand, p.model
                        FROM order_items oi
                        JOIN products p ON oi.product_id = p.product_id
                        WHERE oi.order_id = %s
                        """,
                        (order_row["order_id"],),
                    )
                    items = cur.fetchall()

                    stock_restored = _restore_stock_and_cancel_in_tx(
                        conn,
                        order_row,
                        cancellation_type="AUTOMATIC",
                        reason=AUTO_CANCEL_REASON,
                        actor_type="system",
                        actor_id="pickup_expiry_worker",
                        now_dt=eff_now,
                    )
        except Exception:
            log.exception("Failed auto-cancelling expired pickup order_id=%s", cand["order_id"])
            continue

        cancelled += 1
        cancelled_orders.append(order_row["order_number"])
        if stock_restored:
            restored_count += 1

        try:
            _append_auto_cancel_to_thread(order_row, AUTO_CANCEL_REASON)
        except Exception:
            log.exception("Failed appending auto-cancel chat update for %s", order_row["order_number"])

        try:
            email_res = send_order_status_email(
                to_email=order_row["customer_email"],
                customer_name=order_row["customer_name"],
                order_number=order_row["order_number"],
                status="CANCELLED",
                total_amount=float(order_row["total_amount"]),
                items=[
                    {
                        "product_id": i["product_id"],
                        "brand": i["brand"],
                        "model": i["model"],
                        "quantity": int(i["quantity"]),
                        "line_total": float(i["line_total"]),
                    }
                    for i in items
                ],
                pickup_date=order_row["pickup_date"].isoformat(),
                cancellation_reason=AUTO_CANCEL_REASON,
                cancellation_type="AUTOMATIC",
            )
            if email_res.get("delivered"):
                emailed += 1
        except Exception:
            log.exception("Failed sending auto-cancel email for %s", order_row["order_number"])

    return {
        "processed": processed,
        "cancelled": cancelled,
        "stock_restored_orders": restored_count,
        "emailed": emailed,
        "cancelled_orders": cancelled_orders,
    }


def query_cancelled_orders(
    *,
    filter_mode: str = "all",
    order_number: Optional[str] = None,
    target_date: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    limit: int = 25,
) -> dict:
    """Owner-facing query for cancelled orders supporting all, daily, weekly, custom range, and Order ID lookup."""
    today = config.get_local_today()
    mode = (filter_mode or "all").strip().lower()
    where_clauses = ["o.status = 'CANCELLED'"]
    params: list = []

    if order_number and order_number.strip():
        clean_num = order_number.strip().upper()
        where_clauses.append("o.order_number = %s")
        params.append(clean_num)
        period_label = f"Order {clean_num}"
    elif mode in ("today", "daily"):
        day = date.fromisoformat(target_date.strip()) if target_date else today
        where_clauses.append("DATE(COALESCE(o.cancelled_at, o.updated_at)) = %s")
        params.append(day.isoformat())
        period_label = f"Date {day.isoformat()}"
    elif mode in ("week", "weekly", "this_week"):
        end_d = date.fromisoformat(end_date.strip()) if end_date else today
        start_d = date.fromisoformat(start_date.strip()) if start_date else (end_d - timedelta(days=6))
        where_clauses.append("DATE(COALESCE(o.cancelled_at, o.updated_at)) BETWEEN %s AND %s")
        params.extend([start_d.isoformat(), end_d.isoformat()])
        period_label = f"{start_d.isoformat()} to {end_d.isoformat()}"
    elif mode == "custom" and start_date and end_date:
        start_d = date.fromisoformat(start_date.strip())
        end_d = date.fromisoformat(end_date.strip())
        where_clauses.append("DATE(COALESCE(o.cancelled_at, o.updated_at)) BETWEEN %s AND %s")
        params.extend([start_d.isoformat(), end_d.isoformat()])
        period_label = f"{start_d.isoformat()} to {end_d.isoformat()}"
    else:
        period_label = "All Cancelled Orders"

    row_limit = max(1, min(int(limit), 100))
    where_sql = " AND ".join(where_clauses)
    rows = execute_query(
        f"""
        SELECT o.order_id, o.order_number, o.total_amount, o.original_booking_date,
               o.pickup_date, o.cancelled_at, o.cancellation_type, o.cancellation_reason,
               o.created_at, o.updated_at,
               c.name AS customer_name, c.phone AS customer_phone,
               GROUP_CONCAT(CONCAT(oi.quantity, ' x ', p.brand, ' ', p.model) ORDER BY oi.order_item_id SEPARATOR ', ') AS products_summary,
               COALESCE(SUM(oi.quantity), 0) AS total_quantity
        FROM orders o
        JOIN customers c ON o.customer_id = c.customer_id
        LEFT JOIN order_items oi ON o.order_id = oi.order_id
        LEFT JOIN products p ON oi.product_id = p.product_id
        WHERE {where_sql}
        GROUP BY o.order_id, o.order_number, o.total_amount, o.original_booking_date,
                 o.pickup_date, o.cancelled_at, o.cancellation_type, o.cancellation_reason,
                 o.created_at, o.updated_at, c.name, c.phone
        ORDER BY COALESCE(o.cancelled_at, o.updated_at) DESC, o.order_id DESC
        LIMIT %s
        """,
        (*params, row_limit),
        fetch="all",
    )

    records = []
    for r in rows:
        cancelled_ts = r["cancelled_at"] or r["updated_at"]
        booking_d = r["original_booking_date"] or (r["created_at"].date() if r["created_at"] else None)
        records.append(
            {
                "order_number": r["order_number"],
                "customer_name": r["customer_name"],
                "phone": r["customer_phone"] or "N/A",
                "products": r["products_summary"] or "N/A",
                "quantity": int(r["total_quantity"]),
                "total_amount_inr": float(r["total_amount"]),
                "booking_date": booking_d.isoformat() if booking_d else None,
                "pickup_date": r["pickup_date"].isoformat() if r["pickup_date"] else "Not scheduled",
                "cancellation_type": r["cancellation_type"] or "CUSTOMER",
                "cancellation_reason": r["cancellation_reason"] or "Not specified",
                "cancelled_at": cancelled_ts.strftime("%Y-%m-%d %H:%M:%S") if cancelled_ts else None,
            }
        )

    return {
        "ok": True,
        "filter_applied": period_label,
        "count": len(records),
        "cancelled_orders": records,
    }
