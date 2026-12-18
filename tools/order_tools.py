import hashlib
import json
import logging
import secrets
from datetime import timedelta
from decimal import Decimal
from typing import Literal, Optional

from argon2 import PasswordHasher
from langchain.tools import ToolRuntime, tool
from pymysql.err import IntegrityError

import config
from database.connection import db_transaction, execute_query, log_audit
from services.order_lifecycle import (
    cancel_customer_order_service,
    change_pickup_date_service,
    mark_order_collected_service,
    query_cancelled_orders,
    record_order_history,
    validate_pickup_date_policy,
)
from tools.email_tools import send_order_status_email
from tools.telegram_tools import send_order_approval_notification

log = logging.getLogger("city_computers")
_ph = PasswordHasher()


def _require_customer(runtime: ToolRuntime) -> tuple[Optional[int], Optional[str]]:
    ctx = getattr(runtime, "context", None)
    role = getattr(ctx, "role", "public")
    cid = getattr(ctx, "customer_id", None)
    if role != "customer" or cid is None:
        return None, json.dumps(
            {
                "ok": False,
                "auth_required": True,
                "error": "Customer login is required before placing or checking orders.",
            }
        )
    return int(cid), None


def _resolve_product_row(term: str, *, conn=None, for_update: bool = False) -> dict:
    """Resolve a product by product_name, model, or internal product_id."""
    clean = (term or "").strip()
    if not clean:
        raise ValueError("Product name is required.")

    lock_sql = " FOR UPDATE" if for_update else ""
    sql = f"""
        SELECT p.product_id, p.brand, p.model, p.price, p.is_active,
               COALESCE(i.stock_qty, 0) AS stock_qty
        FROM products p
        LEFT JOIN inventory i ON p.product_id = i.product_id
        WHERE p.is_active = 1
          AND (
              p.product_id = %s
              OR LOWER(p.model) = LOWER(%s)
              OR LOWER(CONCAT(p.brand, ' ', p.model)) = LOWER(%s)
              OR p.model LIKE %s
              OR CONCAT(p.brand, ' ', p.model) LIKE %s
          )
        ORDER BY
          (p.product_id = %s) DESC,
          (LOWER(CONCAT(p.brand, ' ', p.model)) = LOWER(%s)) DESC,
          (LOWER(p.model) = LOWER(%s)) DESC,
          p.price ASC
        LIMIT 3{lock_sql}
    """
    params = (
        clean.upper(),
        clean,
        clean,
        f"%{clean}%",
        f"%{clean}%",
        clean.upper(),
        clean,
        clean,
    )

    if conn is not None:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            rows = list(cur.fetchall())
    else:
        rows = execute_query(sql, params, fetch="all")

    if not rows:
        raise ValueError(f"Product '{clean}' was not found in our catalogue.")

    # Exact match wins immediately
    first = rows[0]
    first_full = f"{first['brand']} {first['model']}".lower()
    if (
        len(rows) > 1
        and first["product_id"] != clean.upper()
        and first_full != clean.lower()
        and first["model"].lower() != clean.lower()
    ):
        options = ", ".join(f"{r['brand']} {r['model']}" for r in rows)
        raise ValueError(f"Multiple products match '{clean}': {options}. Please specify which model.")

    return first


def _normalize_items(items: list[dict]) -> tuple[Optional[dict[str, int]], Optional[str]]:
    """Resolve user-supplied product names (or IDs) into merged {product_id: qty} without leaking IDs."""
    if not isinstance(items, list) or not items:
        return None, "Provide at least one item with product_name and quantity."

    merged: dict[str, int] = {}
    for entry in items:
        if not isinstance(entry, dict):
            return None, "Each item must specify product_name and quantity."
        term = str(entry.get("product_name") or entry.get("product_id") or "").strip()
        try:
            qty = int(entry.get("quantity", 0))
        except (TypeError, ValueError):
            qty = 0
        if not term or qty < 1 or qty > 50:
            return None, "Each item requires a valid product_name and quantity between 1 and 50."

        try:
            row = _resolve_product_row(term)
        except ValueError as exc:
            return None, str(exc)

        pid = row["product_id"]
        merged[pid] = merged.get(pid, 0) + qty
    return merged, None


def _price_and_validate_items(merged: dict[str, int]) -> tuple[list[dict], list[str], Decimal]:
    priced_items: list[dict] = []
    errors: list[str] = []
    grand_total = Decimal("0.00")

    for pid in sorted(merged.keys()):
        qty = merged[pid]
        row = execute_query(
            """
            SELECT p.product_id, p.brand, p.model, p.price, p.is_active,
                   COALESCE(i.stock_qty, 0) AS stock_qty
            FROM products p
            LEFT JOIN inventory i ON p.product_id = i.product_id
            WHERE p.product_id = %s
            """,
            (pid,),
            fetch="one",
        )
        if not row or not row["is_active"]:
            errors.append("Requested product is unavailable.")
            continue

        pname = f"{row['brand']} {row['model']}"
        avail = int(row["stock_qty"])
        if avail < qty:
            errors.append(
                f"{pname} is currently unavailable in the requested quantity."
            )
            continue

        unit_price = Decimal(str(row["price"]))
        line_total = unit_price * qty
        grand_total += line_total
        priced_items.append(
            {
                "product_name": pname,
                "quantity": qty,
                "unit_price_inr": float(unit_price),
                "line_total_inr": float(line_total),
                "available": True,
            }
        )
    return priced_items, errors, grand_total


@tool
def calculate_order_total(items: list[dict], runtime: ToolRuntime) -> str:
    """Calculate authoritative order line totals and grand total from MySQL prices.

    Args:
        items: List of {'product_name': str, 'quantity': int}.
    """
    _, err = _require_customer(runtime)
    if err:
        return err

    merged, norm_err = _normalize_items(items)
    if norm_err:
        return json.dumps({"ok": False, "error": norm_err})

    try:
        priced, errors, total = _price_and_validate_items(merged)
        return json.dumps(
            {
                "ok": len(errors) == 0,
                "items": priced,
                "total_amount_inr": float(total),
                "errors": errors,
            }
        )
    except Exception:
        log.exception("calculate_order_total failed")
        return json.dumps({"ok": False, "error": "Unable to calculate order total right now."})


@tool
def validate_order_request(items: list[dict], runtime: ToolRuntime) -> str:
    """Validate customer authentication, product existence, quantities, and stock before creating an order.

    Args:
        items: List of {'product_name': str, 'quantity': int}.
    """
    _, err = _require_customer(runtime)
    if err:
        return err

    merged, norm_err = _normalize_items(items)
    if norm_err:
        return json.dumps({"ok": False, "error": norm_err})

    try:
        priced, errors, total = _price_and_validate_items(merged)
        return json.dumps(
            {
                "ok": True,
                "valid": len(errors) == 0,
                "items": priced,
                "total_amount_inr": float(total),
                "errors": errors,
            }
        )
    except Exception:
        log.exception("validate_order_request failed")
        return json.dumps({"ok": False, "error": "Unable to validate order right now."})


@tool
def get_customer_orders_for_product(product_name: str, runtime: ToolRuntime) -> str:
    """Check the logged-in customer's actual MySQL order statuses (PENDING, ACCEPTED, REJECTED) for a product.

    Args:
        product_name: Product brand/model name.
    """
    cid, err = _require_customer(runtime)
    if err:
        return err

    try:
        prod = _resolve_product_row(product_name)
    except ValueError as exc:
        return json.dumps({"ok": False, "error": str(exc)})

    try:
        rows = execute_query(
            """
            SELECT o.order_number, o.status, o.total_amount, o.rejection_reason,
                   oi.quantity, o.created_at, o.reviewed_at
            FROM orders o
            JOIN order_items oi ON o.order_id = oi.order_id
            WHERE o.customer_id = %s AND oi.product_id = %s
            ORDER BY o.created_at DESC
            LIMIT 10
            """,
            (cid, prod["product_id"]),
            fetch="all",
        )
        orders = [
            {
                "order_number": r["order_number"],
                "status": r["status"],
                "quantity": int(r["quantity"]),
                "total_amount_inr": float(r["total_amount"]),
                "rejection_reason": r["rejection_reason"],
                "created_at": r["created_at"].isoformat() if r["created_at"] else None,
            }
            for r in rows
        ]
        pending_orders = [o for o in orders if o["status"] == "PENDING"]
        return json.dumps(
            {
                "ok": True,
                "product_name": f"{prod['brand']} {prod['model']}",
                "has_pending_order": len(pending_orders) > 0,
                "pending_orders": pending_orders,
                "recent_orders": orders,
            }
        )
    except Exception:
        log.exception("get_customer_orders_for_product failed")
        return json.dumps({"ok": False, "error": "Unable to check your order history right now."})


@tool
def add_quantity_to_pending_order(
    order_number: str,
    product_name: str,
    additional_quantity: int,
    runtime: ToolRuntime,
) -> str:
    """Add quantity of a product to an existing PENDING order owned by the authenticated customer.

    Args:
        order_number: Existing PENDING order number (e.g., 'ORD-1A2B3C').
        product_name: Product name to increase quantity for.
        additional_quantity: Positive integer quantity to add (1 to 20).
    """
    cid, err = _require_customer(runtime)
    if err:
        return err

    clean_num = (order_number or "").strip().upper()
    if not clean_num or additional_quantity < 1 or additional_quantity > 20:
        return json.dumps({"ok": False, "error": "Provide a valid order_number and additional_quantity (1-20)."})

    try:
        prod = _resolve_product_row(product_name)
    except ValueError as exc:
        return json.dumps({"ok": False, "error": str(exc)})

    pid = prod["product_id"]
    pname = f"{prod['brand']} {prod['model']}"

    try:
        with db_transaction() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT order_id, status
                    FROM orders
                    WHERE order_number = %s AND customer_id = %s
                    FOR UPDATE
                    """,
                    (clean_num, cid),
                )
                ord_row = cur.fetchone()
                if not ord_row:
                    return json.dumps({"ok": False, "error": f"Order '{clean_num}' was not found."})
                if ord_row["status"] != "PENDING":
                    return json.dumps(
                        {
                            "ok": False,
                            "error": f"Order {clean_num} is already {ord_row['status']} and cannot be modified. Place a new order instead.",
                        }
                    )

                cur.execute(
                    """
                    SELECT p.price, COALESCE(i.stock_qty, 0) AS stock_qty
                    FROM products p
                    LEFT JOIN inventory i ON p.product_id = i.product_id
                    WHERE p.product_id = %s
                    FOR UPDATE
                    """,
                    (pid,),
                )
                p_row = cur.fetchone()
                avail = int(p_row["stock_qty"])
                unit_price = Decimal(str(p_row["price"]))

                cur.execute(
                    """
                    SELECT order_item_id, quantity
                    FROM order_items
                    WHERE order_id = %s AND product_id = %s
                    FOR UPDATE
                    """,
                    (ord_row["order_id"], pid),
                )
                oi = cur.fetchone()
                current_qty = int(oi["quantity"]) if oi else 0
                new_qty = current_qty + int(additional_quantity)
                if avail < new_qty:
                    return json.dumps(
                        {
                            "ok": False,
                            "error": f"{pname} is currently unavailable in the requested total quantity.",
                        }
                    )

                new_line_total = unit_price * new_qty
                if oi:
                    cur.execute(
                        """
                        UPDATE order_items
                        SET quantity = %s, unit_price = %s, line_total = %s
                        WHERE order_item_id = %s
                        """,
                        (new_qty, unit_price, new_line_total, oi["order_item_id"]),
                    )
                else:
                    cur.execute(
                        """
                        INSERT INTO order_items (order_id, product_id, quantity, unit_price, line_total)
                        VALUES (%s, %s, %s, %s, %s)
                        """,
                        (ord_row["order_id"], pid, new_qty, unit_price, new_line_total),
                    )

                cur.execute(
                    "SELECT COALESCE(SUM(line_total), 0) AS total FROM order_items WHERE order_id = %s",
                    (ord_row["order_id"],),
                )
                new_total = Decimal(str(cur.fetchone()["total"]))
                cur.execute(
                    "UPDATE orders SET total_amount = %s WHERE order_id = %s",
                    (new_total, ord_row["order_id"]),
                )
                log_audit(
                    "customer",
                    str(cid),
                    "ORDER_PENDING_UPDATED",
                    "order",
                    clean_num,
                    {"product": pname, "new_qty": new_qty, "new_total": float(new_total)},
                    "SUCCESS",
                    conn=conn,
                )
                order_id = ord_row["order_id"]

        tg_res = send_order_approval_notification(order_id)
        return json.dumps(
            {
                "ok": True,
                "order_id": order_id,
                "order_number": clean_num,
                "status": "PENDING",
                "product_name": pname,
                "new_quantity": new_qty,
                "total_amount_inr": float(new_total),
                "owner_notified": tg_res["ok"],
            }
        )
    except Exception:
        log.exception("add_quantity_to_pending_order failed")
        return json.dumps({"ok": False, "error": "Unable to update pending order right now."})


@tool
def create_pending_order(
    items: list[dict],
    runtime: ToolRuntime,
    pickup_date: Optional[str] = None,
    customer_notes: str = "",
    idempotency_key: Optional[str] = None,
    allow_separate_order: bool = False,
) -> str:
    """Create a NEW PENDING customer order with a validated pickup date (within 4 days of booking date) and notify the owner via Telegram.
    Never deducts stock or approves the order; owner confirmation via Telegram is mandatory.
    Requires the customer's preferred pickup_date within 4 days from today.

    Args:
        items: List of {'product_name': str, 'quantity': int}.
        pickup_date: Required customer pickup date (YYYY-MM-DD or Day Month) within 4 days of booking date.
        customer_notes: Optional pickup instructions.
        idempotency_key: Optional explicit idempotency key.
        allow_separate_order: Set True only if customer explicitly wants a separate new order despite an existing PENDING order for the same item.
    """
    cid, err = _require_customer(runtime)
    if err:
        return err

    merged, norm_err = _normalize_items(items)
    if norm_err:
        return json.dumps({"ok": False, "error": norm_err})

    booking_date = config.get_local_today()
    max_pickup = booking_date + timedelta(days=4)
    if not (pickup_date and str(pickup_date).strip()):
        return json.dumps(
            {
                "ok": False,
                "pickup_date_required": True,
                "original_booking_date": booking_date.isoformat(),
                "min_pickup_date": booking_date.isoformat(),
                "max_pickup_date": max_pickup.isoformat(),
                "error": (
                    f"Please ask the customer for their preferred pickup date between "
                    f"{booking_date.isoformat()} and {max_pickup.isoformat()} (within 4 days of booking) before submitting the order."
                ),
            }
        )

    parsed_pickup, date_err = validate_pickup_date_policy(
        str(pickup_date),
        booking_date,
        is_modification=False,
        today=booking_date,
    )
    if date_err or parsed_pickup is None:
        return json.dumps(
            {
                "ok": False,
                "invalid_pickup_date": True,
                "original_booking_date": booking_date.isoformat(),
                "max_pickup_date": max_pickup.isoformat(),
                "error": date_err,
            }
        )

    ctx = runtime.context
    thread_id = getattr(ctx, "thread_id", None)
    request_nonce = getattr(ctx, "request_nonce", None) or secrets.token_hex(8)
    clean_notes = (customer_notes or "").strip()[:500] or None

    # Scope automatic idempotency strictly to this single turn/request_nonce so repeat purchases always work!
    if idempotency_key and str(idempotency_key).strip():
        idem_key = str(idempotency_key).strip()[:128]
    else:
        sig_payload = json.dumps(
            {"cid": cid, "nonce": request_nonce, "items": merged},
            sort_keys=True,
        )
        idem_key = f"turn-{hashlib.sha256(sig_payload.encode()).hexdigest()[:24]}"

    existing_same_turn = execute_query(
        """
        SELECT order_id, order_number, status, total_amount
        FROM orders
        WHERE idempotency_key = %s
        LIMIT 1
        """,
        (idem_key,),
        fetch="one",
    )
    if existing_same_turn:
        return json.dumps(
            {
                "ok": True,
                "duplicate_prevented": True,
                "order_id": existing_same_turn["order_id"],
                "order_number": existing_same_turn["order_number"],
                "status": existing_same_turn["status"],
                "total_amount_inr": float(existing_same_turn["total_amount"]),
                "message": "Your order was already submitted in this request and is awaiting owner approval.",
            }
        )

    # Check if customer genuinely has an open PENDING order for any of the same products
    if not allow_separate_order:
        placeholders = ", ".join(["%s"] * len(merged))
        pending_same = execute_query(
            f"""
            SELECT o.order_number, p.brand, p.model, oi.quantity, o.total_amount
            FROM orders o
            JOIN order_items oi ON o.order_id = oi.order_id
            JOIN products p ON oi.product_id = p.product_id
            WHERE o.customer_id = %s
              AND o.status = 'PENDING'
              AND oi.product_id IN ({placeholders})
            ORDER BY o.created_at DESC
            LIMIT 1
            """,
            (cid, *sorted(merged.keys())),
            fetch="one",
        )
        if pending_same:
            pname = f"{pending_same['brand']} {pending_same['model']}"
            return json.dumps(
                {
                    "ok": False,
                    "existing_pending_order": {
                        "order_number": pending_same["order_number"],
                        "product_name": pname,
                        "current_quantity": int(pending_same["quantity"]),
                        "total_amount_inr": float(pending_same["total_amount"]),
                        "status": "PENDING",
                    },
                    "error": (
                        f"You already have a PENDING order ({pending_same['order_number']}) for "
                        f"{pending_same['quantity']} x {pname} awaiting owner approval. "
                        "Ask if the customer wants to add quantity to that pending order or wait for the owner's decision."
                    ),
                }
            )

    order_number = f"ORD-{secrets.token_hex(3).upper()}"

    try:
        with db_transaction() as conn:
            with conn.cursor() as cur:
                priced_rows = []
                total_amount = Decimal("0.00")

                for pid in sorted(merged.keys()):
                    qty = merged[pid]
                    cur.execute(
                        """
                        SELECT p.product_id, p.brand, p.model, p.price, p.is_active,
                               COALESCE(i.stock_qty, 0) AS stock_qty
                        FROM products p
                        LEFT JOIN inventory i ON p.product_id = i.product_id
                        WHERE p.product_id = %s
                        FOR UPDATE
                        """,
                        (pid,),
                    )
                    row = cur.fetchone()
                    if not row or not row["is_active"]:
                        raise ValueError("Requested product is unavailable.")
                    avail = int(row["stock_qty"])
                    pname = f"{row['brand']} {row['model']}"
                    if avail < qty:
                        raise ValueError(
                            f"{pname} is currently unavailable in the requested quantity."
                        )

                    unit_price = Decimal(str(row["price"]))
                    line_total = unit_price * qty
                    total_amount += line_total
                    priced_rows.append((pid, qty, unit_price, line_total, pname))

                cur.execute(
                    """
                    INSERT INTO orders
                        (order_number, customer_id, thread_id, idempotency_key, status,
                         total_amount, original_booking_date, pickup_date, customer_notes)
                    VALUES (%s, %s, %s, %s, 'PENDING', %s, %s, %s, %s)
                    """,
                    (
                        order_number,
                        cid,
                        thread_id,
                        idem_key,
                        total_amount,
                        booking_date,
                        parsed_pickup,
                        clean_notes,
                    ),
                )
                order_id = cur.lastrowid

                for pid, qty, unit_price, line_total, _ in priced_rows:
                    cur.execute(
                        """
                        INSERT INTO order_items
                            (order_id, product_id, quantity, unit_price, line_total)
                        VALUES (%s, %s, %s, %s, %s)
                        """,
                        (order_id, pid, qty, unit_price, line_total),
                    )

                record_order_history(
                    conn,
                    order_id=order_id,
                    event_type="ORDER_CREATED_PENDING",
                    old_status=None,
                    new_status="PENDING",
                    old_pickup_date=None,
                    new_pickup_date=parsed_pickup,
                    actor_type="customer",
                    actor_id=str(cid),
                    details={"original_booking_date": booking_date.isoformat()},
                )
                log_audit(
                    "customer",
                    str(cid),
                    "ORDER_CREATED_PENDING",
                    "order",
                    order_number,
                    {
                        "order_id": order_id,
                        "total_amount": float(total_amount),
                        "original_booking_date": booking_date.isoformat(),
                        "pickup_date": parsed_pickup.isoformat(),
                        "items": [{"product_id": p, "qty": q} for p, q, _, _, _ in priced_rows],
                    },
                    "SUCCESS",
                    conn=conn,
                )

    except ValueError as val_err:
        return json.dumps({"ok": False, "error": str(val_err)})
    except IntegrityError:
        existing_retry = execute_query(
            "SELECT order_id, order_number, status, total_amount FROM orders WHERE idempotency_key = %s",
            (idem_key,),
            fetch="one",
        )
        if existing_retry:
            return json.dumps(
                {
                    "ok": True,
                    "duplicate_prevented": True,
                    "order_id": existing_retry["order_id"],
                    "order_number": existing_retry["order_number"],
                    "status": existing_retry["status"],
                    "total_amount_inr": float(existing_retry["total_amount"]),
                }
            )
        return json.dumps({"ok": False, "error": "Could not submit order due to a conflict. Please retry."})
    except Exception:
        log.exception("create_pending_order failed")
        return json.dumps({"ok": False, "error": "Database error while creating order."})

    tg_result = send_order_approval_notification(order_id)
    return json.dumps(
        {
            "ok": True,
            "order_id": order_id,
            "order_number": order_number,
            "status": "PENDING",
            "total_amount_inr": float(total_amount),
            "original_booking_date": booking_date.isoformat(),
            "pickup_date": parsed_pickup.isoformat(),
            "items": [
                {
                    "product_name": pname,
                    "quantity": q,
                    "unit_price_inr": float(up),
                    "line_total_inr": float(lt),
                }
                for _, q, up, lt, pname in priced_rows
            ],
            "owner_notified": tg_result["ok"],
            "notification_note": None if tg_result["ok"] else tg_result.get("error"),
        }
    )


@tool
def list_customer_orders(runtime: ToolRuntime) -> str:
    """List the logged-in customer's recent orders including order number, status, pickup date, and original booking date."""
    cid, err = _require_customer(runtime)
    if err:
        return err

    try:
        rows = execute_query(
            """
            SELECT o.order_id, o.order_number, o.status, o.total_amount,
                   o.original_booking_date, o.pickup_date, o.collected_at,
                   o.cancelled_at, o.cancellation_type, o.cancellation_reason,
                   o.rejection_reason, o.created_at
            FROM orders o
            WHERE o.customer_id = %s
            ORDER BY o.created_at DESC
            LIMIT 10
            """,
            (cid,),
            fetch="all",
        )
        orders_out = []
        for r in rows:
            items = execute_query(
                """
                SELECT oi.quantity, oi.line_total, p.brand, p.model
                FROM order_items oi
                JOIN products p ON oi.product_id = p.product_id
                WHERE oi.order_id = %s
                """,
                (r["order_id"],),
                fetch="all",
            )
            booking_d = r["original_booking_date"] or (r["created_at"].date() if r["created_at"] else None)
            orders_out.append(
                {
                    "order_number": r["order_number"],
                    "status": r["status"],
                    "total_amount_inr": float(r["total_amount"]),
                    "original_booking_date": booking_d.isoformat() if booking_d else None,
                    "pickup_date": r["pickup_date"].isoformat() if r["pickup_date"] else None,
                    "collected_at": r["collected_at"].isoformat() if r["collected_at"] else None,
                    "cancelled_at": r["cancelled_at"].isoformat() if r["cancelled_at"] else None,
                    "cancellation_reason": r["cancellation_reason"],
                    "rejection_reason": r["rejection_reason"],
                    "items": [
                        {
                            "product_name": f"{i['brand']} {i['model']}",
                            "quantity": int(i["quantity"]),
                            "line_total_inr": float(i["line_total"]),
                        }
                        for i in items
                    ],
                }
            )
        return json.dumps({"ok": True, "orders": orders_out})
    except Exception:
        log.exception("list_customer_orders failed")
        return json.dumps({"ok": False, "error": "Unable to retrieve your orders right now."})


@tool
def change_order_pickup_date(
    order_number: str,
    new_pickup_date: str,
    runtime: ToolRuntime,
) -> str:
    """Change the scheduled pickup date for an existing PENDING or ACCEPTED order belonging to the logged-in customer.
    Enforces that the new date stays within 4 days of the ORIGINAL booking date and cannot be changed after the scheduled pickup date.

    Args:
        order_number: Customer's order number (e.g., 'ORD-1A2B3C').
        new_pickup_date: New preferred pickup date (YYYY-MM-DD or Day Month).
    """
    cid, err = _require_customer(runtime)
    if err:
        return err
    return json.dumps(
        change_pickup_date_service(
            customer_id=cid,
            order_number=order_number,
            new_pickup_date_str=new_pickup_date,
        )
    )


@tool
def cancel_customer_order(
    order_number: str,
    cancellation_reason: str,
    runtime: ToolRuntime,
) -> str:
    """Cancel an authenticated customer's own order through chat (never requires owner approval).
    Requires a mandatory cancellation_reason provided by the customer. Never invent a reason.

    Args:
        order_number: Customer's order number (e.g., 'ORD-1A2B3C').
        cancellation_reason: Non-empty cancellation reason stated by the customer.
    """
    cid, err = _require_customer(runtime)
    if err:
        return err

    ctx = getattr(runtime, "context", None)
    if getattr(ctx, "channel", "web") != "web":
        return json.dumps({"ok": False, "error": "Customer order cancellation is only available through the customer web chat."})

    return json.dumps(
        cancel_customer_order_service(
            customer_id=cid,
            order_number=order_number,
            cancellation_reason=cancellation_reason,
        )
    )


@tool
def get_cancelled_orders(
    runtime: ToolRuntime,
    filter_mode: str = "all",
    order_number: Optional[str] = None,
    target_date: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
) -> str:
    """Retrieve cancelled order details for the store owner (OWNER ONLY via Telegram).

    Args:
        filter_mode: One of 'all', 'today', 'daily', 'weekly', 'custom'.
        order_number: Optional specific order number (e.g., 'ORD-1A2B3C') to inspect.
        target_date: Optional YYYY-MM-DD when filter_mode='daily'.
        start_date: Optional YYYY-MM-DD start date when filter_mode='custom' or 'weekly'.
        end_date: Optional YYYY-MM-DD end date when filter_mode='custom' or 'weekly'.
    """
    ctx = getattr(runtime, "context", None)
    if getattr(ctx, "role", None) != "owner":
        log_audit(
            str(getattr(ctx, "role", "public")),
            str(getattr(ctx, "customer_id", None)),
            "UNAUTHORIZED_CANCELLED_ORDERS_ACCESS",
            "order",
            order_number,
            {"filter_mode": filter_mode},
            "DENIED",
        )
        return json.dumps({"ok": False, "error": "Unauthorized: only the store owner can view cancelled orders."})

    try:
        return json.dumps(
            query_cancelled_orders(
                filter_mode=filter_mode,
                order_number=order_number,
                target_date=target_date,
                start_date=start_date,
                end_date=end_date,
            )
        )
    except Exception:
        log.exception("get_cancelled_orders failed")
        return json.dumps({"ok": False, "error": "Unable to retrieve cancelled orders right now."})


@tool
def mark_order_collected(order_number: str, runtime: ToolRuntime) -> str:
    """Mark an ACCEPTED customer order as COLLECTED when picked up in-store (OWNER ONLY).

    Args:
        order_number: Order number (e.g., 'ORD-1A2B3C').
    """
    ctx = getattr(runtime, "context", None)
    if getattr(ctx, "role", None) != "owner":
        return json.dumps({"ok": False, "error": "Owner authorization is required to mark orders as collected."})
    owner_id = str(getattr(ctx, "owner_chat_id", None) or "owner")
    return json.dumps(mark_order_collected_service(order_number=order_number, actor_type="owner", actor_id=owner_id))


@tool
def get_order_details(order_number: str, runtime: ToolRuntime) -> str:
    """Retrieve live status, items, total, and any rejection reason for an order from MySQL.

    Args:
        order_number: Order number (e.g., 'ORD-1A2B3C').
    """
    ctx = getattr(runtime, "context", None)
    role = getattr(ctx, "role", "public")
    cid = getattr(ctx, "customer_id", None)

    if role == "public" or (role == "customer" and cid is None):
        return json.dumps({"ok": False, "auth_required": True, "error": "Please log in to check your orders."})

    clean_num = (order_number or "").strip().upper()
    if not clean_num:
        return json.dumps({"ok": False, "error": "Order number is required."})

    try:
        if role == "owner":
            order = execute_query(
                """
                SELECT o.*, c.name AS customer_name
                FROM orders o
                JOIN customers c ON o.customer_id = c.customer_id
                WHERE o.order_number = %s
                """,
                (clean_num,),
                fetch="one",
            )
        else:
            order = execute_query(
                """
                SELECT o.*, c.name AS customer_name
                FROM orders o
                JOIN customers c ON o.customer_id = c.customer_id
                WHERE o.order_number = %s AND o.customer_id = %s
                """,
                (clean_num, int(cid)),
                fetch="one",
            )

        if not order:
            return json.dumps({"ok": False, "error": f"Order '{clean_num}' was not found."})

        items = execute_query(
            """
            SELECT oi.quantity, oi.unit_price, oi.line_total, p.brand, p.model
            FROM order_items oi
            JOIN products p ON oi.product_id = p.product_id
            WHERE oi.order_id = %s
            """,
            (order["order_id"],),
            fetch="all",
        )
        return json.dumps(
            {
                "ok": True,
                "order": {
                    "order_number": order["order_number"],
                    "status": order["status"],
                    "total_amount_inr": float(order["total_amount"]),
                    "original_booking_date": (
                        order["original_booking_date"].isoformat()
                        if order.get("original_booking_date")
                        else (order["created_at"].date().isoformat() if order.get("created_at") else None)
                    ),
                    "pickup_date": order["pickup_date"].isoformat() if order.get("pickup_date") else None,
                    "collected_at": order["collected_at"].isoformat() if order.get("collected_at") else None,
                    "cancelled_at": order["cancelled_at"].isoformat() if order.get("cancelled_at") else None,
                    "cancellation_type": order.get("cancellation_type"),
                    "cancellation_reason": order.get("cancellation_reason"),
                    "rejection_reason": order["rejection_reason"],
                    "customer_notes": order["customer_notes"],
                    "created_at": order["created_at"].isoformat() if order["created_at"] else None,
                    "reviewed_at": order["reviewed_at"].isoformat() if order["reviewed_at"] else None,
                    "items": [
                        {
                            "product_name": f"{i['brand']} {i['model']}",
                            "quantity": int(i["quantity"]),
                            "unit_price_inr": float(i["unit_price"]),
                            "line_total_inr": float(i["line_total"]),
                        }
                        for i in items
                    ],
                },
            }
        )
    except Exception:
        log.exception("get_order_details failed")
        return json.dumps({"ok": False, "error": "Unable to retrieve order details right now."})


# ---------------- OWNER-ONLY DIRECT BOOKING TOOL ----------------

def _get_or_create_owner_account(conn) -> int:
    with conn.cursor() as cur:
        cur.execute("SELECT customer_id FROM customers WHERE role = 'owner' ORDER BY customer_id ASC LIMIT 1")
        row = cur.fetchone()
        if row:
            return int(row["customer_id"])

        owner_email = "owner@citycomputers.local"
        cur.execute("SELECT customer_id FROM customers WHERE email = %s", (owner_email,))
        existing = cur.fetchone()
        if existing:
            return int(existing["customer_id"])

        cur.execute(
            """
            INSERT INTO customers (name, email, password_hash, role, marketing_consent)
            VALUES ('City Computers Owner', %s, %s, 'owner', 0)
            """,
            (owner_email, _ph.hash(secrets.token_urlsafe(24))),
        )
        return int(cur.lastrowid)


@tool
def create_owner_booking(
    product_name: str,
    runtime: ToolRuntime,
    quantity: int = 1,
    notes: str = "",
) -> str:
    """Create an owner-authorized booking/sale directly (OWNER ONLY via Telegram after owner confirmation).
    Validates stock transactionally, deducts inventory, records the sale, and logs an audit entry.

    Args:
        product_name: Product brand/model name to book.
        quantity: Number of units to book (1 to 20).
        notes: Optional booking/customer note.
    """
    ctx = getattr(runtime, "context", None)
    if getattr(ctx, "role", None) != "owner":
        return json.dumps({"ok": False, "error": "Owner authorization is required for direct bookings."})

    if quantity < 1 or quantity > 20:
        return json.dumps({"ok": False, "error": "Quantity must be between 1 and 20."})

    owner_chat_id = getattr(ctx, "owner_chat_id", None) or 0
    order_number = f"OWN-{secrets.token_hex(3).upper()}"
    idem_key = f"owner-{order_number}"

    try:
        with db_transaction() as conn:
            prod = _resolve_product_row(product_name, conn=conn, for_update=True)
            avail = int(prod["stock_qty"])
            if avail < quantity:
                return json.dumps(
                    {
                        "ok": False,
                        "error": f"Insufficient stock for {prod['brand']} {prod['model']}: requested {quantity}, available {avail}.",
                    }
                )

            owner_cid = _get_or_create_owner_account(conn)
            unit_price = Decimal(str(prod["price"]))
            total_amount = unit_price * int(quantity)

            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE inventory
                    SET stock_qty = stock_qty - %s
                    WHERE product_id = %s AND stock_qty >= %s
                    """,
                    (int(quantity), prod["product_id"], int(quantity)),
                )
                if cur.rowcount != 1:
                    raise ValueError("Concurrent stock update conflict.")

                cur.execute(
                    """
                    INSERT INTO orders
                        (order_number, customer_id, thread_id, idempotency_key, status,
                         total_amount, original_booking_date, stock_deducted, customer_notes,
                         booked_by_owner, reviewed_by, reviewed_at)
                    VALUES (%s, %s, %s, %s, 'ACCEPTED', %s, %s, 1, %s, 1, %s, NOW())
                    """,
                    (
                        order_number,
                        owner_cid,
                        getattr(ctx, "thread_id", None),
                        idem_key,
                        total_amount,
                        config.get_local_today(),
                        (notes or "").strip()[:500] or "Booked by owner via Telegram",
                        str(owner_chat_id),
                    ),
                )
                order_id = cur.lastrowid
                record_order_history(
                    conn,
                    order_id=order_id,
                    event_type="OWNER_BOOKING_CREATED",
                    old_status=None,
                    new_status="ACCEPTED",
                    actor_type="owner",
                    actor_id=str(owner_chat_id),
                )

                cur.execute(
                    """
                    INSERT INTO order_items (order_id, product_id, quantity, unit_price, line_total)
                    VALUES (%s, %s, %s, %s, %s)
                    """,
                    (order_id, prod["product_id"], int(quantity), unit_price, total_amount),
                )
                cur.execute(
                    """
                    INSERT INTO sales (order_id, customer_id, total_amount, recorded_at)
                    VALUES (%s, %s, %s, NOW())
                    """,
                    (order_id, owner_cid, total_amount),
                )
                log_audit(
                    "owner",
                    str(owner_chat_id),
                    "OWNER_BOOKING_CREATED",
                    "order",
                    order_number,
                    {"product_id": prod["product_id"], "qty": quantity, "total": float(total_amount)},
                    "SUCCESS",
                    conn=conn,
                )

        return json.dumps(
            {
                "ok": True,
                "order_number": order_number,
                "status": "ACCEPTED",
                "product_name": f"{prod['brand']} {prod['model']}",
                "quantity": int(quantity),
                "total_amount_inr": float(total_amount),
            }
        )
    except ValueError as exc:
        return json.dumps({"ok": False, "error": str(exc)})
    except Exception:
        log.exception("create_owner_booking failed")
        return json.dumps({"ok": False, "error": "Unable to complete owner booking right now."})


# ---------------- DETERMINISTIC OWNER ACCEPT / REJECT TRANSACTION ----------------

def process_owner_order_decision(
    *,
    order_id: int,
    decision: Literal["ACCEPTED", "REJECTED"],
    owner_chat_id: int,
    rejection_reason: Optional[str] = None,
) -> dict:
    """Atomically accept (deducting stock & recording sale) or reject an order inside a MySQL transaction."""
    if decision not in ("ACCEPTED", "REJECTED"):
        return {"ok": False, "error": "Decision must be ACCEPTED or REJECTED."}

    clean_reason = (rejection_reason or "").strip()[:500] or None
    if decision == "REJECTED" and not clean_reason:
        return {"ok": False, "error": "A rejection reason is required when rejecting an order."}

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
                    (order_id,),
                )
                order = cur.fetchone()
                if not order:
                    return {"ok": False, "error": "Order not found."}

                if order["status"] != "PENDING":
                    return {
                        "ok": False,
                        "already_handled": True,
                        "current_status": order["status"],
                        "order_number": order["order_number"],
                        "error": f"Order {order['order_number']} was already {order['status']}.",
                    }

                cur.execute(
                    """
                    SELECT oi.product_id, oi.quantity, oi.unit_price, oi.line_total,
                           p.brand, p.model
                    FROM order_items oi
                    JOIN products p ON oi.product_id = p.product_id
                    WHERE oi.order_id = %s
                    ORDER BY oi.product_id ASC
                    """,
                    (order_id,),
                )
                items = cur.fetchall()
                if not items:
                    return {"ok": False, "error": "Order has no line items."}

                if decision == "ACCEPTED":
                    for item in items:
                        cur.execute(
                            "SELECT stock_qty FROM inventory WHERE product_id = %s FOR UPDATE",
                            (item["product_id"],),
                        )
                        inv = cur.fetchone()
                        avail = int(inv["stock_qty"]) if inv else 0
                        if avail < int(item["quantity"]):
                            raise ValueError(
                                f"Insufficient stock for {item['brand']} {item['model']} ({item['product_id']}): "
                                f"needed {item['quantity']}, available {avail}."
                            )

                    for item in items:
                        cur.execute(
                            """
                            UPDATE inventory
                            SET stock_qty = stock_qty - %s
                            WHERE product_id = %s AND stock_qty >= %s
                            """,
                            (int(item["quantity"]), item["product_id"], int(item["quantity"])),
                        )
                        if cur.rowcount != 1:
                            raise ValueError(f"Concurrent stock update conflict on {item['product_id']}.")

                    cur.execute(
                        """
                        UPDATE orders
                        SET status = 'ACCEPTED',
                            stock_deducted = 1,
                            original_booking_date = COALESCE(original_booking_date, DATE(created_at)),
                            reviewed_by = %s,
                            reviewed_at = NOW()
                        WHERE order_id = %s
                        """,
                        (str(owner_chat_id), order_id),
                    )
                    cur.execute(
                        """
                        INSERT INTO sales (order_id, customer_id, total_amount, recorded_at)
                        VALUES (%s, %s, %s, NOW())
                        """,
                        (order_id, order["customer_id"], order["total_amount"]),
                    )
                    record_order_history(
                        conn,
                        order_id=order_id,
                        event_type="ORDER_ACCEPTED",
                        old_status="PENDING",
                        new_status="ACCEPTED",
                        old_pickup_date=order.get("pickup_date"),
                        new_pickup_date=order.get("pickup_date"),
                        actor_type="owner",
                        actor_id=str(owner_chat_id),
                    )
                    log_audit(
                        "owner",
                        str(owner_chat_id),
                        "ORDER_ACCEPTED",
                        "order",
                        order["order_number"],
                        {"total_amount": float(order["total_amount"])},
                        "SUCCESS",
                        conn=conn,
                    )
                else:
                    cur.execute(
                        """
                        UPDATE orders
                        SET status = 'REJECTED',
                            rejection_reason = %s,
                            reviewed_by = %s,
                            reviewed_at = NOW()
                        WHERE order_id = %s
                        """,
                        (clean_reason, str(owner_chat_id), order_id),
                    )
                    record_order_history(
                        conn,
                        order_id=order_id,
                        event_type="ORDER_REJECTED",
                        old_status="PENDING",
                        new_status="REJECTED",
                        old_pickup_date=order.get("pickup_date"),
                        new_pickup_date=order.get("pickup_date"),
                        actor_type="owner",
                        actor_id=str(owner_chat_id),
                        reason=clean_reason,
                    )
                    log_audit(
                        "owner",
                        str(owner_chat_id),
                        "ORDER_REJECTED",
                        "order",
                        order["order_number"],
                        {"rejection_reason": clean_reason},
                        "SUCCESS",
                        conn=conn,
                    )

        pickup_iso = order["pickup_date"].isoformat() if order.get("pickup_date") else None
        orig_iso = (
            order["original_booking_date"].isoformat()
            if order.get("original_booking_date")
            else (order["created_at"].date().isoformat() if order.get("created_at") else None)
        )
        formatted_items = [
            {
                "product_id": i["product_id"],
                "brand": i["brand"],
                "model": i["model"],
                "quantity": int(i["quantity"]),
                "line_total": float(i["line_total"]),
            }
            for i in items
        ]

        email_res = send_order_status_email(
            to_email=order["customer_email"],
            customer_name=order["customer_name"],
            order_number=order["order_number"],
            status=decision,
            total_amount=float(order["total_amount"]),
            items=formatted_items,
            rejection_reason=clean_reason,
            pickup_date=pickup_iso,
        )

        return {
            "ok": True,
            "order_id": order_id,
            "order_number": order["order_number"],
            "customer_id": order["customer_id"],
            "thread_id": order["thread_id"],
            "status": decision,
            "total_amount": float(order["total_amount"]),
            "original_booking_date": orig_iso,
            "pickup_date": pickup_iso,
            "items": formatted_items,
            "rejection_reason": clean_reason,
            "email_delivered": email_res["delivered"],
            "email_error": email_res.get("error"),
        }

    except ValueError as stock_err:
        log_audit(
            "owner",
            str(owner_chat_id),
            f"ORDER_{decision}_BLOCKED",
            "order",
            str(order_id),
            {"reason": str(stock_err)},
            "FAILURE",
        )
        return {"ok": False, "error": str(stock_err)}
    except Exception:
        log.exception("process_owner_order_decision failed for order_id=%s", order_id)
        return {"ok": False, "error": "Database error while processing order decision."}
