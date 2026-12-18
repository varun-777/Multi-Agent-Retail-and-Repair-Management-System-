import logging
from typing import Callable, Optional

from database.connection import db_transaction, execute_query, log_audit

log = logging.getLogger("city_computers")

# Registered by owner_bot.py at startup so order_tools avoids circular imports
_order_notifier_fn: Optional[Callable[[dict], Optional[int]]] = None


def register_order_notifier(fn: Callable[[dict], Optional[int]]) -> None:
    """Register the Telegram bot callback used to notify the owner of new pending orders."""
    global _order_notifier_fn
    _order_notifier_fn = fn


def send_order_approval_notification(order_id: int) -> dict:
    """Fetch order + items from MySQL and send an Accept/Reject Telegram notification to the owner."""
    order = execute_query(
        """
        SELECT o.order_id, o.order_number, o.total_amount, o.customer_notes, o.status,
               o.original_booking_date, o.pickup_date,
               o.created_at, c.name AS customer_name, c.email AS customer_email, c.phone AS customer_phone
        FROM orders o
        JOIN customers c ON o.customer_id = c.customer_id
        WHERE o.order_id = %s
        """,
        (order_id,),
        fetch="one",
    )
    if not order:
        return {"ok": False, "error": "Order not found for notification."}

    items = execute_query(
        """
        SELECT oi.product_id, oi.quantity, oi.unit_price, oi.line_total,
               p.brand, p.model
        FROM order_items oi
        JOIN products p ON oi.product_id = p.product_id
        WHERE oi.order_id = %s
        ORDER BY oi.order_item_id ASC
        """,
        (order_id,),
        fetch="all",
    )

    payload = {
        "order_id": order["order_id"],
        "order_number": order["order_number"],
        "total_amount": float(order["total_amount"]),
        "customer_notes": order["customer_notes"],
        "status": order["status"],
        "original_booking_date": (
            order["original_booking_date"].isoformat() if order.get("original_booking_date") else None
        ),
        "pickup_date": order["pickup_date"].isoformat() if order.get("pickup_date") else None,
        "customer_name": order["customer_name"],
        "customer_email": order["customer_email"],
        "customer_phone": order["customer_phone"],
        "items": [
            {
                "product_id": i["product_id"],
                "brand": i["brand"],
                "model": i["model"],
                "quantity": int(i["quantity"]),
                "unit_price": float(i["unit_price"]),
                "line_total": float(i["line_total"]),
            }
            for i in items
        ],
    }

    if _order_notifier_fn is None:
        log.warning("Telegram owner notifier is not active; order %s remains PENDING.", order["order_number"])
        return {"ok": False, "telegram_message_id": None, "error": "Owner Telegram bot is offline."}

    try:
        msg_id = _order_notifier_fn(payload)
        if msg_id is not None:
            with db_transaction() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "UPDATE orders SET telegram_message_id = %s WHERE order_id = %s",
                        (int(msg_id), order_id),
                    )
        log_audit(
            "system",
            "telegram_tools",
            "ORDER_TELEGRAM_NOTIFIED",
            "order",
            order["order_number"],
            {"telegram_message_id": msg_id},
            "SUCCESS",
        )
        return {"ok": True, "telegram_message_id": msg_id, "error": None}
    except Exception as exc:
        log.exception("Failed sending Telegram approval notification for %s", order["order_number"])
        log_audit(
            "system",
            "telegram_tools",
            "ORDER_TELEGRAM_NOTIFY_FAILED",
            "order",
            order["order_number"],
            {"error": str(exc)},
            "FAILURE",
        )
        return {"ok": False, "telegram_message_id": None, "error": str(exc)}
