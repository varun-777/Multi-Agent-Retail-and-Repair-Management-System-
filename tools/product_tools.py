import json
import logging
from typing import Literal, Optional

from langchain.tools import ToolRuntime, tool

from database.connection import execute_query

log = logging.getLogger("city_computers")

CATEGORY_ALIASES = {
    "laptop": "laptops",
    "laptops": "laptops",
    "notebook": "laptops",
    "accessory": "computer_accessories",
    "accessories": "computer_accessories",
    "computer accessory": "computer_accessories",
    "computer accessories": "computer_accessories",
    "computer_accessories": "computer_accessories",
    "printer": "printers",
    "printers": "printers",
    "cctv": "cctv_cameras",
    "cctv camera": "cctv_cameras",
    "cctv cameras": "cctv_cameras",
    "cctv_cameras": "cctv_cameras",
    "camera": "cctv_cameras",
    "cameras": "cctv_cameras",
}


def _normalize_category(category: Optional[str]) -> Optional[str]:
    if not category:
        return None
    cleaned = category.strip().lower()
    return CATEGORY_ALIASES.get(cleaned, cleaned)


def _runtime_role(runtime: ToolRuntime) -> str:
    ctx = getattr(runtime, "context", None)
    return str(getattr(ctx, "role", "public"))


def _format_product_row(
    row: dict,
    *,
    role: str,
    detail_level: Literal["summary", "full"] = "summary",
) -> dict:
    """Format product record strictly enforcing disclosure rules by role and detail level."""
    specs = row.get("specs_json")
    if isinstance(specs, str):
        specs = json.loads(specs)

    product_name = f"{row['brand']} {row['model']}"
    item: dict = {
        "product_name": product_name,
        "brand": row["brand"],
        "model": row["model"],
        "category": row["category_name"],
        "price_inr": float(row["price"]),
    }

    if detail_level == "full":
        item["warranty"] = row["warranty"]
        item["specifications"] = specs or {}

    stock_qty = int(row.get("stock_qty", 0))
    if role in ("customer", "technician", "owner"):
        item["available"] = stock_qty > 0
    else:
        item["availability_note"] = "Log in to check availability or place an order."

    # NEVER return product_id, sku, or stock_qty to customer/public or in discovery summaries
    return item


@tool
def list_product_categories(runtime: ToolRuntime) -> str:
    """List only the product categories sold at City Computers without dumping individual products."""
    try:
        rows = execute_query(
            "SELECT name, description FROM product_categories ORDER BY category_id ASC",
            fetch="all",
        )
        categories = [{"category": r["name"], "description": r["description"]} for r in rows]
        return json.dumps({"ok": True, "categories": categories})
    except Exception:
        log.exception("list_product_categories failed")
        return json.dumps({"ok": False, "error": "Unable to retrieve product categories right now."})


@tool
def search_products(
    runtime: ToolRuntime,
    query: str = "",
    category: Optional[str] = None,
    detail_level: Literal["summary", "full"] = "summary",
    limit: int = 8,
) -> str:
    """Search the MySQL product catalogue by keyword and/or category.
    Use detail_level='summary' for category browsing (names & prices only) and 'full' only for specific product inspection.

    Args:
        query: Search keyword (brand, model, CPU, RTX, printer type, camera type). Empty string lists the category.
        category: Optional category ('laptops', 'computer_accessories', 'printers', 'cctv_cameras').
        detail_level: 'summary' (names & prices only) or 'full' (includes specifications & warranty).
        limit: Max products to return (1 to 10).
    """
    role = _runtime_role(runtime)
    cat_slug = _normalize_category(category)
    bounded_limit = max(1, min(int(limit), 10))
    clean_q = (query or "").strip()

    conditions = ["p.is_active = 1"]
    params: list = []

    if cat_slug:
        conditions.append("c.slug = %s")
        params.append(cat_slug)

    if clean_q:
        like_term = f"%{clean_q}%"
        conditions.append(
            "(p.brand LIKE %s OR p.model LIKE %s OR CONCAT(p.brand, ' ', p.model) LIKE %s OR CAST(p.specs_json AS CHAR) LIKE %s)"
        )
        params.extend([like_term, like_term, like_term, like_term])

    sql = f"""
        SELECT
            p.brand, p.model, p.price, p.warranty, p.specs_json,
            c.slug AS category_slug, c.name AS category_name,
            COALESCE(i.stock_qty, 0) AS stock_qty
        FROM products p
        JOIN product_categories c ON p.category_id = c.category_id
        LEFT JOIN inventory i ON p.product_id = i.product_id
        WHERE {' AND '.join(conditions)}
        ORDER BY p.price ASC
        LIMIT %s
    """
    params.append(bounded_limit)

    try:
        rows = execute_query(sql, tuple(params), fetch="all")
        products = [
            _format_product_row(r, role=role, detail_level=detail_level)
            for r in rows
        ]
        return json.dumps({"ok": True, "count": len(products), "products": products})
    except Exception:
        log.exception("search_products failed")
        return json.dumps({"ok": False, "error": "Unable to search product catalogue right now."})


@tool
def get_product_specs(product_name: str, runtime: ToolRuntime) -> str:
    """Retrieve complete technical specifications, warranty, and price for a single specific product by name or model.

    Args:
        product_name: Brand and/or model name (e.g., 'NovaPC ProWork 14').
    """
    term = (product_name or "").strip()
    if not term:
        return json.dumps({"ok": False, "error": "Product name or model is required."})

    role = _runtime_role(runtime)
    try:
        row = execute_query(
            """
            SELECT
                p.brand, p.model, p.price, p.warranty, p.specs_json,
                c.slug AS category_slug, c.name AS category_name,
                COALESCE(i.stock_qty, 0) AS stock_qty
            FROM products p
            JOIN product_categories c ON p.category_id = c.category_id
            LEFT JOIN inventory i ON p.product_id = i.product_id
            WHERE p.is_active = 1
              AND (p.model LIKE %s OR CONCAT(p.brand, ' ', p.model) LIKE %s)
            ORDER BY p.price ASC
            LIMIT 1
            """,
            (f"%{term}%", f"%{term}%"),
            fetch="one",
        )
        if not row:
            return json.dumps({"ok": False, "error": f"No active product matched '{term}'."})
        return json.dumps(
            {
                "ok": True,
                "product": _format_product_row(row, role=role, detail_level="full"),
            }
        )
    except Exception:
        log.exception("get_product_specs failed")
        return json.dumps({"ok": False, "error": "Unable to retrieve product details right now."})


@tool
def filter_products_by_budget(
    category: str,
    max_price: float,
    runtime: ToolRuntime,
    min_price: float = 0.0,
    detail_level: Literal["summary", "full"] = "summary",
) -> str:
    """Filter products in a category by INR budget, ordered from highest value within budget downward.

    Args:
        category: Category ('laptops', 'computer_accessories', 'printers', 'cctv_cameras').
        max_price: Maximum budget in INR (> 0).
        min_price: Minimum budget in INR (default 0).
        detail_level: 'summary' (recommended for concise list) or 'full' (when specs justification is needed).
    """
    if max_price <= 0 or min_price < 0 or min_price > max_price:
        return json.dumps({"ok": False, "error": "Invalid budget range provided."})

    role = _runtime_role(runtime)
    cat_slug = _normalize_category(category)
    try:
        rows = execute_query(
            """
            SELECT
                p.brand, p.model, p.price, p.warranty, p.specs_json,
                c.slug AS category_slug, c.name AS category_name,
                COALESCE(i.stock_qty, 0) AS stock_qty
            FROM products p
            JOIN product_categories c ON p.category_id = c.category_id
            LEFT JOIN inventory i ON p.product_id = i.product_id
            WHERE p.is_active = 1
              AND c.slug = %s
              AND p.price BETWEEN %s AND %s
            ORDER BY p.price DESC
            """,
            (cat_slug, float(min_price), float(max_price)),
            fetch="all",
        )
        products = [
            _format_product_row(r, role=role, detail_level=detail_level)
            for r in rows
        ]
        return json.dumps(
            {
                "ok": True,
                "category": cat_slug,
                "max_price_inr": float(max_price),
                "count": len(products),
                "products": products,
            }
        )
    except Exception:
        log.exception("filter_products_by_budget failed")
        return json.dumps({"ok": False, "error": "Unable to filter products by budget right now."})


@tool
def compare_products(product_names: list[str], runtime: ToolRuntime) -> str:
    """Retrieve full specifications for 2 to 4 named products so they can be compared accurately side by side.

    Args:
        product_names: List of 2 to 4 product/model names (e.g., ['PrintJet MonoLaser M110w', 'OptiPage InkTank Smart 420']).
    """
    if not isinstance(product_names, list) or len(product_names) < 2 or len(product_names) > 4:
        return json.dumps({"ok": False, "error": "Provide between 2 and 4 product names to compare."})

    role = _runtime_role(runtime)
    found = []
    missing = []
    seen_models = set()

    try:
        for raw in product_names:
            term = str(raw).strip()
            if not term:
                continue
            row = execute_query(
                """
                SELECT
                    p.brand, p.model, p.price, p.warranty, p.specs_json,
                    c.slug AS category_slug, c.name AS category_name,
                    COALESCE(i.stock_qty, 0) AS stock_qty
                FROM products p
                JOIN product_categories c ON p.category_id = c.category_id
                LEFT JOIN inventory i ON p.product_id = i.product_id
                WHERE p.is_active = 1
                  AND (p.model LIKE %s OR CONCAT(p.brand, ' ', p.model) LIKE %s)
                ORDER BY p.price ASC
                LIMIT 1
                """,
                (f"%{term}%", f"%{term}%"),
                fetch="one",
            )
            if not row:
                missing.append(term)
            else:
                full_name = f"{row['brand']} {row['model']}"
                if full_name not in seen_models:
                    seen_models.add(full_name)
                    found.append(_format_product_row(row, role=role, detail_level="full"))

        if len(found) < 2:
            return json.dumps(
                {
                    "ok": False,
                    "error": "Could not find at least two distinct products to compare.",
                    "missing": missing,
                }
            )
        return json.dumps({"ok": True, "products": found, "missing": missing})
    except Exception:
        log.exception("compare_products failed")
        return json.dumps({"ok": False, "error": "Unable to compare products right now."})


@tool
def check_product_compatibility(
    primary_product: str,
    accessory_or_peripheral: str,
    runtime: ToolRuntime,
) -> str:
    """Check technical compatibility between two products using recorded catalogue port/compatibility fields.

    Args:
        primary_product: Main device brand/model (e.g., 'ApexTech BookLite 15').
        accessory_or_peripheral: Accessory or peripheral brand/model (e.g., 'OmniDock 7-in-1').
    """
    role = _runtime_role(runtime)

    def _fetch(term: str):
        clean = term.strip()
        return execute_query(
            """
            SELECT
                p.brand, p.model, p.price, p.warranty, p.specs_json,
                c.slug AS category_slug, c.name AS category_name,
                COALESCE(i.stock_qty, 0) AS stock_qty
            FROM products p
            JOIN product_categories c ON p.category_id = c.category_id
            LEFT JOIN inventory i ON p.product_id = i.product_id
            WHERE p.is_active = 1
              AND (p.model LIKE %s OR CONCAT(p.brand, ' ', p.model) LIKE %s)
            ORDER BY p.price ASC
            LIMIT 1
            """,
            (f"%{clean}%", f"%{clean}%"),
            fetch="one",
        )

    try:
        row_a = _fetch(primary_product)
        row_b = _fetch(accessory_or_peripheral)
        if not row_a or not row_b:
            return json.dumps({"ok": False, "error": "One or both products could not be found in the catalogue."})

        prod_a = _format_product_row(row_a, role=role, detail_level="full")
        prod_b = _format_product_row(row_b, role=role, detail_level="full")
        specs_a = prod_a["specifications"]
        specs_b = prod_b["specifications"]

        ports_a = str(specs_a.get("ports", "")).lower()
        compat_b = str(specs_b.get("compatibility", "")).lower()
        compat_a = str(specs_a.get("compatibility", "")).lower()

        if "dp alt mode" in compat_b and ports_a:
            compatible = "dp alt mode" in ports_a or "thunderbolt" in ports_a
            evidence = (
                f"{prod_b['product_name']} requires USB-C with DP Alt Mode and Power Delivery. "
                f"{prod_a['product_name']} ports: '{specs_a.get('ports')}'."
            )
            return json.dumps(
                {
                    "ok": True,
                    "compatible": compatible,
                    "determinable": True,
                    "evidence": evidence,
                    "primary_product": prod_a["product_name"],
                    "secondary_product": prod_b["product_name"],
                }
            )

        if ("usb-c" in compat_b and "usb-c" in ports_a) or ("usb-a" in compat_b and "usb-a" in ports_a):
            return json.dumps(
                {
                    "ok": True,
                    "compatible": True,
                    "determinable": True,
                    "evidence": (
                        f"{prod_a['product_name']} provides matching ports ({specs_a.get('ports')}) "
                        f"for {prod_b['product_name']} ({specs_b.get('compatibility')})."
                    ),
                    "primary_product": prod_a["product_name"],
                    "secondary_product": prod_b["product_name"],
                }
            )

        if compat_a or compat_b:
            return json.dumps(
                {
                    "ok": True,
                    "compatible": None,
                    "determinable": False,
                    "evidence": "Recorded specifications are insufficient to guarantee full compatibility.",
                }
            )

        return json.dumps(
            {
                "ok": True,
                "compatible": None,
                "determinable": False,
                "evidence": "Compatibility cannot be confirmed from recorded catalogue fields alone.",
            }
        )
    except Exception:
        log.exception("check_product_compatibility failed")
        return json.dumps({"ok": False, "error": "Unable to evaluate product compatibility right now."})


@tool
def get_active_offers(
    runtime: ToolRuntime,
    product_name: Optional[str] = None,
    category: Optional[str] = None,
) -> str:
    """Check active, owner-approved discounts and promotional offers in MySQL. Never invent unapproved discounts.

    Args:
        product_name: Optional product name to check specific eligibility.
        category: Optional category ('laptops', 'computer_accessories', 'printers', 'cctv_cameras').
    """
    cat_slug = _normalize_category(category)
    clean_prod = (product_name or "").strip()

    try:
        matched_product_id = None
        if clean_prod:
            prod = execute_query(
                """
                SELECT p.product_id, c.slug AS category_slug
                FROM products p
                JOIN product_categories c ON p.category_id = c.category_id
                WHERE p.is_active = 1
                  AND (p.model LIKE %s OR CONCAT(p.brand, ' ', p.model) LIKE %s)
                LIMIT 1
                """,
                (f"%{clean_prod}%", f"%{clean_prod}%"),
                fetch="one",
            )
            if prod:
                matched_product_id = prod["product_id"]
                if not cat_slug:
                    cat_slug = prod["category_slug"]

        rows = execute_query(
            """
            SELECT code, title, description, discount_percent, flat_discount_inr,
                   applicable_category_slug, applicable_product_id, min_order_amount, valid_until
            FROM offers
            WHERE is_active = 1
              AND (valid_from IS NULL OR valid_from <= NOW())
              AND (valid_until IS NULL OR valid_until >= NOW())
            ORDER BY created_at DESC
            """,
            fetch="all",
        )

        applicable = []
        for r in rows:
            req_cat = r.get("applicable_category_slug")
            req_pid = r.get("applicable_product_id")
            if req_pid and matched_product_id and req_pid != matched_product_id:
                continue
            if req_pid and not matched_product_id:
                continue
            if req_cat and cat_slug and req_cat != cat_slug:
                continue
            applicable.append(
                {
                    "code": r["code"],
                    "title": r["title"],
                    "description": r["description"],
                    "discount_percent": float(r["discount_percent"]) if r["discount_percent"] is not None else None,
                    "flat_discount_inr": float(r["flat_discount_inr"]) if r["flat_discount_inr"] is not None else None,
                    "min_order_amount_inr": float(r["min_order_amount"]),
                    "valid_until": r["valid_until"].isoformat() if r["valid_until"] else None,
                }
            )

        if not applicable:
            return json.dumps(
                {
                    "ok": True,
                    "has_offers": False,
                    "offers": [],
                    "message": "No applicable discount is currently available for this product.",
                }
            )
        return json.dumps({"ok": True, "has_offers": True, "offers": applicable})
    except Exception:
        log.exception("get_active_offers failed")
        return json.dumps({"ok": False, "error": "Unable to check active offers right now."})
