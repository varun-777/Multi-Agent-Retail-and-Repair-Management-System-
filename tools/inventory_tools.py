import json
import logging
from typing import Optional

from langchain.tools import ToolRuntime, tool

import config
from database.connection import execute_query
from tools.product_tools import _normalize_category

log = logging.getLogger("city_computers")


def _get_role(runtime: ToolRuntime) -> str:
    ctx = getattr(runtime, "context", None)
    return str(getattr(ctx, "role", "public"))


@tool
def check_inventory(product_name: str, runtime: ToolRuntime) -> str:
    """Check whether a product is currently available (True/False) for an authenticated customer.
    Never exposes exact stock quantities or internal product IDs to customers.

    Args:
        product_name: Product brand and/or model name (e.g., 'SafeVision HomeDome Wi-Fi 2MP').
    """
    role = _get_role(runtime)
    if role == "public":
        return json.dumps(
            {
                "ok": False,
                "auth_required": True,
                "error": "Authentication required. Please log in to check product availability.",
            }
        )

    term = (product_name or "").strip()
    if not term:
        return json.dumps({"ok": False, "error": "Product name is required."})

    try:
        rows = execute_query(
            """
            SELECT p.brand, p.model, i.stock_qty
            FROM products p
            JOIN inventory i ON p.product_id = i.product_id
            WHERE p.is_active = 1
              AND (p.model LIKE %s OR CONCAT(p.brand, ' ', p.model) LIKE %s)
            ORDER BY p.price ASC
            LIMIT 5
            """,
            (f"%{term}%", f"%{term}%"),
            fetch="all",
        )
        if not rows:
            return json.dumps({"ok": False, "error": f"No active product matched '{term}'."})

        matches = [
            {
                "product_name": f"{r['brand']} {r['model']}",
                "available": int(r["stock_qty"]) > 0,
            }
            for r in rows
        ]
        return json.dumps({"ok": True, "matches": matches})
    except Exception:
        log.exception("check_inventory failed")
        return json.dumps({"ok": False, "error": "Unable to check availability right now."})


@tool
def get_exact_inventory_levels(
    runtime: ToolRuntime,
    product_or_category: Optional[str] = None,
) -> str:
    """Retrieve exact stock quantities for products or a category (OWNER ONLY via Telegram).

    Args:
        product_or_category: Optional product name/ID or category filter.
    """
    if _get_role(runtime) != "owner":
        return json.dumps(
            {
                "ok": False,
                "error": "I can confirm whether a product is available, but I cannot disclose exact stock quantities.",
            }
        )

    term = (product_or_category or "").strip()
    cat_slug = _normalize_category(term) if term else None

    try:
        if cat_slug in ("laptops", "computer_accessories", "printers", "cctv_cameras"):
            rows = execute_query(
                """
                SELECT p.product_id, p.sku, p.brand, p.model, p.price, c.name AS category,
                       i.stock_qty, i.low_stock_threshold
                FROM products p
                JOIN product_categories c ON p.category_id = c.category_id
                JOIN inventory i ON p.product_id = i.product_id
                WHERE p.is_active = 1 AND c.slug = %s
                ORDER BY i.stock_qty ASC, p.model ASC
                """,
                (cat_slug,),
                fetch="all",
            )
        elif term:
            like_q = f"%{term}%"
            rows = execute_query(
                """
                SELECT p.product_id, p.sku, p.brand, p.model, p.price, c.name AS category,
                       i.stock_qty, i.low_stock_threshold
                FROM products p
                JOIN product_categories c ON p.category_id = c.category_id
                JOIN inventory i ON p.product_id = i.product_id
                WHERE p.is_active = 1
                  AND (p.product_id = %s OR p.sku = %s OR p.model LIKE %s OR CONCAT(p.brand, ' ', p.model) LIKE %s)
                ORDER BY p.model ASC
                """,
                (term, term, like_q, like_q),
                fetch="all",
            )
        else:
            rows = execute_query(
                """
                SELECT p.product_id, p.sku, p.brand, p.model, p.price, c.name AS category,
                       i.stock_qty, i.low_stock_threshold
                FROM products p
                JOIN product_categories c ON p.category_id = c.category_id
                JOIN inventory i ON p.product_id = i.product_id
                WHERE p.is_active = 1
                ORDER BY c.name ASC, i.stock_qty ASC
                """,
                fetch="all",
            )

        items = [
            {
                "product_id": r["product_id"],
                "sku": r["sku"],
                "product_name": f"{r['brand']} {r['model']}",
                "category": r["category"],
                "price_inr": float(r["price"]),
                "stock_qty": int(r["stock_qty"]),
                "is_low_stock": int(r["stock_qty"]) <= int(r["low_stock_threshold"]),
            }
            for r in rows
        ]
        return json.dumps({"ok": True, "count": len(items), "items": items})
    except Exception:
        log.exception("get_exact_inventory_levels failed")
        return json.dumps({"ok": False, "error": "Unable to retrieve inventory quantities right now."})


@tool
def get_low_stock_products(
    runtime: ToolRuntime,
    threshold: Optional[int] = None,
) -> str:
    """List products whose stock quantity is at or below LOW_STOCK_THRESHOLD (OWNER ONLY).

    Args:
        threshold: Optional custom stock threshold; defaults to LOW_STOCK_THRESHOLD.
    """
    if _get_role(runtime) != "owner":
        return json.dumps(
            {
                "ok": False,
                "error": "Owner authorization is required for low-stock reports.",
            }
        )

    effective_threshold = config.LOW_STOCK_THRESHOLD if threshold is None else max(0, int(threshold))
    try:
        rows = execute_query(
            """
            SELECT p.product_id, p.sku, p.brand, p.model, p.price, c.name AS category, i.stock_qty
            FROM products p
            JOIN product_categories c ON p.category_id = c.category_id
            JOIN inventory i ON p.product_id = i.product_id
            WHERE p.is_active = 1 AND i.stock_qty <= %s
            ORDER BY i.stock_qty ASC, p.product_id ASC
            """,
            (effective_threshold,),
            fetch="all",
        )
        items = [
            {
                "product_id": r["product_id"],
                "sku": r["sku"],
                "product_name": f"{r['brand']} {r['model']}",
                "category": r["category"],
                "price_inr": float(r["price"]),
                "stock_qty": int(r["stock_qty"]),
            }
            for r in rows
        ]
        return json.dumps(
            {
                "ok": True,
                "threshold": effective_threshold,
                "count": len(items),
                "low_stock_items": items,
            }
        )
    except Exception:
        log.exception("get_low_stock_products failed")
        return json.dumps({"ok": False, "error": "Unable to retrieve low-stock summary."})


@tool
def validate_stock_for_order(items: list[dict], runtime: ToolRuntime) -> str:
    """Validate whether requested quantities are available without exposing exact stock counts to customers.

    Args:
        items: List of {'product_name': str, 'quantity': int}.
    """
    role = _get_role(runtime)
    if role == "public":
        return json.dumps(
            {
                "ok": False,
                "auth_required": True,
                "error": "Authentication required. Please log in to validate product availability.",
            }
        )

    if not isinstance(items, list) or not items:
        return json.dumps({"ok": False, "error": "At least one item is required for stock validation."})

    shortages = []
    validated = []
    try:
        for entry in items:
            if not isinstance(entry, dict):
                return json.dumps({"ok": False, "error": "Each item must specify product_name and quantity."})
            term = str(entry.get("product_name") or entry.get("product_id") or "").strip()
            try:
                qty = int(entry.get("quantity", 0))
            except (TypeError, ValueError):
                qty = 0
            if not term or qty < 1:
                return json.dumps({"ok": False, "error": "Each item requires a valid product_name and quantity >= 1."})

            row = execute_query(
                """
                SELECT p.product_id, p.brand, p.model, p.price, i.stock_qty
                FROM products p
                JOIN inventory i ON p.product_id = i.product_id
                WHERE p.is_active = 1
                  AND (p.product_id = %s OR p.model LIKE %s OR CONCAT(p.brand, ' ', p.model) LIKE %s)
                ORDER BY (p.product_id = %s) DESC
                LIMIT 1
                """,
                (term.upper(), f"%{term}%", f"%{term}%", term.upper()),
                fetch="one",
            )
            if not row:
                shortages.append({"product_name": term, "available": False, "reason": "Product not found."})
                continue

            avail = int(row["stock_qty"])
            pname = f"{row['brand']} {row['model']}"
            if avail < qty:
                shortages.append(
                    {
                        "product_name": pname,
                        "available": False,
                        "reason": "Insufficient stock available for the requested quantity.",
                    }
                )
            else:
                validated.append(
                    {
                        "product_name": pname,
                        "quantity": qty,
                        "available": True,
                        "unit_price_inr": float(row["price"]),
                    }
                )

        return json.dumps(
            {
                "ok": True,
                "valid": len(shortages) == 0,
                "validated_items": validated,
                "shortages": shortages,
            }
        )
    except Exception:
        log.exception("validate_stock_for_order failed")
        return json.dumps({"ok": False, "error": "Unable to validate stock right now."})
