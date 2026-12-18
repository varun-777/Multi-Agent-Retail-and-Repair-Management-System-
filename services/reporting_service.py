import calendar
import logging
from datetime import date, datetime, time, timedelta
from typing import Optional

import config
from database.connection import execute_query

log = logging.getLogger("city_computers")

VALID_REPORT_SECTIONS = ("sales", "low_stock", "frequently_ordered", "business_summary")


def normalize_report_types(report_type: str) -> list[str]:
    """Normalize requested report_type ('all', 'combined', single name, or comma-separated) into canonical sections."""
    raw = (report_type or "all").strip().lower()
    if raw in ("all", "combined", "full", "business_all", ""):
        return ["business_summary", "sales", "low_stock", "frequently_ordered"]

    alias_map = {
        "sales": "sales",
        "revenue": "sales",
        "sales_revenue": "sales",
        "sales_report": "sales",
        "low_stock": "low_stock",
        "low-stock": "low_stock",
        "lowstock": "low_stock",
        "stock": "low_stock",
        "frequently_ordered": "frequently_ordered",
        "frequent": "frequently_ordered",
        "top_products": "frequently_ordered",
        "business_summary": "business_summary",
        "summary": "business_summary",
        "overview": "business_summary",
    }

    sections: list[str] = []
    for token in raw.replace("+", ",").split(","):
        cleaned = token.strip()
        mapped = alias_map.get(cleaned)
        if mapped and mapped not in sections:
            sections.append(mapped)

    return sections or ["sales"]


def resolve_reporting_period(
    period: str = "daily",
    *,
    target_date: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    year: Optional[int] = None,
    month: Optional[int] = None,
) -> dict:
    """Resolve daily, weekly, monthly, or custom reporting boundaries using the app's configured timezone."""
    today = config.get_local_today()
    mode = (period or "daily").strip().lower()

    if start_date and end_date:
        start_d = date.fromisoformat(start_date.strip())
        end_d = date.fromisoformat(end_date.strip())
        if start_d > end_d:
            raise ValueError("start_date cannot be after end_date.")
        period_key = "custom"
        label = f"Custom ({start_d.isoformat()} to {end_d.isoformat()})"
    elif mode in ("weekly", "week", "this_week"):
        end_d = date.fromisoformat(end_date.strip()) if end_date else today
        start_d = date.fromisoformat(start_date.strip()) if start_date else (end_d - timedelta(days=6))
        if start_d > end_d:
            raise ValueError("start_date cannot be after end_date.")
        period_key = "weekly"
        label = f"Weekly ({start_d.isoformat()} to {end_d.isoformat()})"
    elif mode in ("monthly", "month", "this_month"):
        y = int(year) if year is not None else today.year
        m = int(month) if month is not None else today.month
        if m < 1 or m > 12 or y < 2000 or y > 2100:
            raise ValueError("Invalid year or month for monthly report.")
        start_d = date(y, m, 1)
        last_day = calendar.monthrange(y, m)[1]
        end_d = date(y, m, last_day)
        period_key = "monthly"
        label = f"Monthly ({start_d.strftime('%B %Y')}: {start_d.isoformat()} to {end_d.isoformat()})"
    else:
        day = date.fromisoformat(target_date.strip()) if target_date else today
        start_d = day
        end_d = day
        period_key = "daily"
        label = f"Daily ({day.isoformat()})"

    return {
        "period": period_key,
        "start_date": start_d,
        "end_date": end_d,
        "ts_start": datetime.combine(start_d, time.min),
        "ts_end": datetime.combine(end_d, time.max),
        "label": label,
    }


def _build_sales_section(ts_start: datetime, ts_end: datetime) -> dict:
    # Completed sales strictly exclude PENDING, REJECTED, and CANCELLED orders
    completed_summary = execute_query(
        """
        SELECT COUNT(DISTINCT o.order_id) AS completed_orders,
               COALESCE(SUM(o.total_amount), 0) AS total_revenue
        FROM orders o
        LEFT JOIN sales s ON o.order_id = s.order_id
        WHERE o.status IN ('ACCEPTED', 'COLLECTED')
          AND COALESCE(s.recorded_at, o.reviewed_at, o.created_at) BETWEEN %s AND %s
        """,
        (ts_start, ts_end),
        fetch="one",
    )
    units_row = execute_query(
        """
        SELECT COALESCE(SUM(oi.quantity), 0) AS units_sold
        FROM orders o
        JOIN order_items oi ON o.order_id = oi.order_id
        LEFT JOIN sales s ON o.order_id = s.order_id
        WHERE o.status IN ('ACCEPTED', 'COLLECTED')
          AND COALESCE(s.recorded_at, o.reviewed_at, o.created_at) BETWEEN %s AND %s
        """,
        (ts_start, ts_end),
        fetch="one",
    )

    completed_orders = int(completed_summary["completed_orders"] or 0)
    total_revenue = float(completed_summary["total_revenue"] or 0.0)
    total_units = int(units_row["units_sold"] or 0)
    avg_order_val = round(total_revenue / completed_orders, 2) if completed_orders > 0 else 0.0

    by_product = execute_query(
        """
        SELECT CONCAT(p.brand, ' ', p.model) AS product_name,
               c.name AS category,
               COUNT(DISTINCT o.order_id) AS completed_orders,
               COALESCE(SUM(oi.quantity), 0) AS units_sold,
               COALESCE(SUM(oi.line_total), 0) AS revenue_inr
        FROM orders o
        JOIN order_items oi ON o.order_id = oi.order_id
        JOIN products p ON oi.product_id = p.product_id
        JOIN product_categories c ON p.category_id = c.category_id
        LEFT JOIN sales s ON o.order_id = s.order_id
        WHERE o.status IN ('ACCEPTED', 'COLLECTED')
          AND COALESCE(s.recorded_at, o.reviewed_at, o.created_at) BETWEEN %s AND %s
        GROUP BY p.product_id, p.brand, p.model, c.name
        ORDER BY revenue_inr DESC, units_sold DESC
        """,
        (ts_start, ts_end),
        fetch="all",
    )

    by_date = execute_query(
        """
        SELECT DATE(COALESCE(s.recorded_at, o.reviewed_at, o.created_at)) AS sale_date,
               COUNT(DISTINCT o.order_id) AS completed_orders,
               COALESCE(SUM(oi.quantity), 0) AS units_sold,
               COALESCE(SUM(oi.line_total), 0) AS revenue_inr
        FROM orders o
        JOIN order_items oi ON o.order_id = oi.order_id
        LEFT JOIN sales s ON o.order_id = s.order_id
        WHERE o.status IN ('ACCEPTED', 'COLLECTED')
          AND COALESCE(s.recorded_at, o.reviewed_at, o.created_at) BETWEEN %s AND %s
        GROUP BY DATE(COALESCE(s.recorded_at, o.reviewed_at, o.created_at))
        ORDER BY sale_date ASC
        """,
        (ts_start, ts_end),
        fetch="all",
    )

    status_rows = execute_query(
        """
        SELECT o.status,
               COUNT(*) AS order_count,
               COALESCE(SUM(o.total_amount), 0) AS order_value
        FROM orders o
        WHERE o.created_at BETWEEN %s AND %s
        GROUP BY o.status
        ORDER BY FIELD(o.status, 'COLLECTED', 'ACCEPTED', 'PENDING', 'REJECTED', 'CANCELLED')
        """,
        (ts_start, ts_end),
        fetch="all",
    )

    most_sold = sorted(
        by_product,
        key=lambda r: (int(r["units_sold"]), float(r["revenue_inr"])),
        reverse=True,
    )[:5]

    return {
        "total_sales": completed_orders,
        "completed_orders": completed_orders,
        "total_revenue_inr": total_revenue,
        "total_products_sold": total_units,
        "average_order_value_inr": avg_order_val,
        "by_product": [
            {
                "product_name": r["product_name"],
                "category": r["category"],
                "completed_orders": int(r["completed_orders"]),
                "units_sold": int(r["units_sold"]),
                "revenue_inr": float(r["revenue_inr"]),
            }
            for r in by_product
        ],
        "by_date": [
            {
                "date": r["sale_date"].isoformat(),
                "completed_orders": int(r["completed_orders"]),
                "units_sold": int(r["units_sold"]),
                "revenue_inr": float(r["revenue_inr"]),
            }
            for r in by_date
        ],
        "most_sold_products": [
            {
                "product_name": r["product_name"],
                "category": r["category"],
                "units_sold": int(r["units_sold"]),
                "revenue_inr": float(r["revenue_inr"]),
            }
            for r in most_sold
        ],
        "order_status_summary": [
            {
                "status": r["status"],
                "order_count": int(r["order_count"]),
                "order_value_inr": float(r["order_value"]),
                "counted_as_sale": r["status"] in ("ACCEPTED", "COLLECTED"),
            }
            for r in status_rows
        ],
    }


def _build_low_stock_section(threshold_override: Optional[int] = None) -> dict:
    if threshold_override is not None:
        rows = execute_query(
            """
            SELECT CONCAT(p.brand, ' ', p.model) AS product_name,
                   c.name AS category,
                   i.stock_qty,
                   %s AS min_threshold
            FROM products p
            JOIN product_categories c ON p.category_id = c.category_id
            JOIN inventory i ON p.product_id = i.product_id
            WHERE p.is_active = 1 AND i.stock_qty <= %s
            ORDER BY i.stock_qty ASC, product_name ASC
            """,
            (int(threshold_override), int(threshold_override)),
            fetch="all",
        )
    else:
        rows = execute_query(
            """
            SELECT CONCAT(p.brand, ' ', p.model) AS product_name,
                   c.name AS category,
                   i.stock_qty,
                   i.low_stock_threshold AS min_threshold
            FROM products p
            JOIN product_categories c ON p.category_id = c.category_id
            JOIN inventory i ON p.product_id = i.product_id
            WHERE p.is_active = 1 AND i.stock_qty <= i.low_stock_threshold
            ORDER BY i.stock_qty ASC, product_name ASC
            """,
            fetch="all",
        )

    items = []
    out_of_stock_cnt = 0
    for r in rows:
        qty = int(r["stock_qty"])
        thresh = int(r["min_threshold"])
        if qty == 0:
            stock_status = "OUT OF STOCK"
            out_of_stock_cnt += 1
        elif qty <= max(1, thresh // 2):
            stock_status = "CRITICAL LOW"
        else:
            stock_status = "LOW STOCK"

        items.append(
            {
                "product_name": r["product_name"],
                "category": r["category"],
                "available_stock": qty,
                "min_threshold": thresh,
                "stock_status": stock_status,
            }
        )

    return {
        "low_stock_count": len(items),
        "out_of_stock_count": out_of_stock_cnt,
        "items": items,
    }


def _build_frequently_ordered_section(ts_start: datetime, ts_end: datetime, limit: int = 20) -> dict:
    top_n = max(1, min(int(limit), 50))
    rows = execute_query(
        """
        SELECT CONCAT(p.brand, ' ', p.model) AS product_name,
               c.name AS category,
               COUNT(DISTINCT CASE WHEN o.status IN ('ACCEPTED', 'COLLECTED') THEN o.order_id END) AS completed_order_count,
               COALESCE(SUM(CASE WHEN o.status IN ('ACCEPTED', 'COLLECTED') THEN oi.quantity ELSE 0 END), 0) AS completed_qty,
               COALESCE(SUM(CASE WHEN o.status IN ('ACCEPTED', 'COLLECTED') THEN oi.line_total ELSE 0 END), 0) AS completed_sales_value,
               COUNT(DISTINCT o.order_id) AS total_demand_orders,
               COALESCE(SUM(oi.quantity), 0) AS total_demand_qty,
               COALESCE(SUM(CASE WHEN o.status = 'CANCELLED' THEN oi.quantity ELSE 0 END), 0) AS cancelled_qty
        FROM order_items oi
        JOIN orders o ON oi.order_id = o.order_id
        JOIN products p ON oi.product_id = p.product_id
        JOIN product_categories c ON p.category_id = c.category_id
        WHERE o.created_at BETWEEN %s AND %s
        GROUP BY p.product_id, p.brand, p.model, c.name
        HAVING completed_order_count > 0 OR total_demand_orders > 0
        ORDER BY completed_order_count DESC, completed_qty DESC, total_demand_orders DESC
        LIMIT %s
        """,
        (ts_start, ts_end, top_n),
        fetch="all",
    )

    products = [
        {
            "product_name": r["product_name"],
            "category": r["category"],
            "completed_order_count": int(r["completed_order_count"]),
            "completed_qty": int(r["completed_qty"]),
            "completed_sales_value_inr": float(r["completed_sales_value"]),
            "total_demand_orders": int(r["total_demand_orders"]),
            "total_demand_qty": int(r["total_demand_qty"]),
            "cancelled_qty": int(r["cancelled_qty"]),
        }
        for r in rows
    ]

    return {
        "ranking_criteria": "Ranked by completed order frequency (ACCEPTED/COLLECTED orders), then completed quantity sold; cancelled demand is tracked separately and excluded from completed sales.",
        "products": products,
    }


def _build_business_summary_section(
    ts_start: datetime,
    ts_end: datetime,
    sales_section: dict,
    low_stock_section: dict,
) -> dict:
    order_counts = execute_query(
        """
        SELECT COUNT(*) AS total_orders,
               SUM(CASE WHEN status IN ('ACCEPTED', 'COLLECTED') THEN 1 ELSE 0 END) AS completed_orders,
               SUM(CASE WHEN status = 'COLLECTED' THEN 1 ELSE 0 END) AS collected_orders,
               SUM(CASE WHEN status = 'PENDING' THEN 1 ELSE 0 END) AS pending_orders,
               SUM(CASE WHEN status = 'REJECTED' THEN 1 ELSE 0 END) AS rejected_orders,
               SUM(CASE WHEN status = 'CANCELLED' THEN 1 ELSE 0 END) AS cancelled_orders,
               SUM(CASE WHEN status = 'CANCELLED' AND cancellation_type = 'AUTOMATIC' THEN 1 ELSE 0 END) AS auto_cancelled_orders,
               SUM(CASE WHEN status = 'CANCELLED' AND (cancellation_type = 'CUSTOMER' OR cancellation_type IS NULL) THEN 1 ELSE 0 END) AS customer_cancelled_orders
        FROM orders
        WHERE created_at BETWEEN %s AND %s
        """,
        (ts_start, ts_end),
        fetch="one",
    )

    return {
        "total_orders": int(order_counts["total_orders"] or 0),
        "completed_orders": int(order_counts["completed_orders"] or 0),
        "collected_orders": int(order_counts["collected_orders"] or 0),
        "pending_orders": int(order_counts["pending_orders"] or 0),
        "rejected_orders": int(order_counts["rejected_orders"] or 0),
        "cancelled_orders": int(order_counts["cancelled_orders"] or 0),
        "auto_cancelled_orders": int(order_counts["auto_cancelled_orders"] or 0),
        "customer_cancelled_orders": int(order_counts["customer_cancelled_orders"] or 0),
        "total_revenue_inr": sales_section["total_revenue_inr"],
        "total_products_sold": sales_section["total_products_sold"],
        "low_stock_count": low_stock_section["low_stock_count"],
        "top_performing_products": sales_section["most_sold_products"][:5],
    }


def build_report_package(
    *,
    report_type: str = "all",
    period: str = "daily",
    target_date: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    year: Optional[int] = None,
    month: Optional[int] = None,
    threshold_override: Optional[int] = None,
) -> dict:
    """Assemble deterministic report payload from MySQL for one or more report sections."""
    sections = normalize_report_types(report_type)
    period_info = resolve_reporting_period(
        period,
        target_date=target_date,
        start_date=start_date,
        end_date=end_date,
        year=year,
        month=month,
    )
    ts_start = period_info["ts_start"]
    ts_end = period_info["ts_end"]

    data: dict = {}
    sales_data = None
    low_stock_data = None

    if "sales" in sections or "business_summary" in sections:
        sales_data = _build_sales_section(ts_start, ts_end)
    if "low_stock" in sections or "business_summary" in sections:
        low_stock_data = _build_low_stock_section(threshold_override=threshold_override)

    if "business_summary" in sections:
        data["business_summary"] = _build_business_summary_section(
            ts_start, ts_end, sales_data, low_stock_data
        )
    if "sales" in sections:
        data["sales"] = sales_data
    if "low_stock" in sections:
        data["low_stock"] = low_stock_data
    if "frequently_ordered" in sections:
        data["frequently_ordered"] = _build_frequently_ordered_section(ts_start, ts_end)

    title_map = {
        ("sales",): "Sales & Revenue Report",
        ("low_stock",): "Low-Stock Products Report",
        ("frequently_ordered",): "Frequently Ordered Products Report",
        ("business_summary",): "Overall Business Summary Report",
    }
    report_title = title_map.get(tuple(sections), "Comprehensive Business Report")

    return {
        "title": report_title,
        "sections": sections,
        "period_key": period_info["period"],
        "period_label": period_info["label"],
        "start_date": period_info["start_date"].isoformat(),
        "end_date": period_info["end_date"].isoformat(),
        "timezone": config.TIMEZONE,
        "generated_at": config.get_local_now().strftime("%Y-%m-%d %H:%M:%S"),
        "data": data,
    }
