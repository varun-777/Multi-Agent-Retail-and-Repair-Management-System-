import json
import logging
import secrets
from datetime import date, datetime, timedelta
from typing import Optional

from langchain.tools import ToolRuntime, tool

import config
from database.connection import execute_query, log_audit
from services.pdf_report_service import generate_business_report_pdf
from services.reporting_service import build_report_package
from tools.email_tools import send_owner_report_email

log = logging.getLogger("city_computers")


def _require_owner(runtime: ToolRuntime) -> Optional[str]:
    ctx = getattr(runtime, "context", None)
    if getattr(ctx, "role", None) != "owner":
        return json.dumps(
            {
                "ok": False,
                "error": "Owner authorization is required to access business analytics.",
            }
        )
    return None


@tool
def get_daily_sales(runtime: ToolRuntime, target_date: Optional[str] = None) -> str:
    """Get total accepted sales count and revenue for a specific date (YYYY-MM-DD), defaulting to today (owner only).

    Args:
        target_date: Optional ISO date string (YYYY-MM-DD). Defaults to today.
    """
    err = _require_owner(runtime)
    if err:
        return err

    try:
        day = date.fromisoformat(target_date.strip()) if target_date else config.get_local_today()
    except ValueError:
        return json.dumps({"ok": False, "error": "target_date must be YYYY-MM-DD."})

    try:
        row = execute_query(
            """
            SELECT COUNT(DISTINCT s.order_id) AS order_count, COALESCE(SUM(s.total_amount), 0) AS total_revenue
            FROM sales s
            JOIN orders o ON s.order_id = o.order_id
            WHERE o.status IN ('ACCEPTED', 'COLLECTED')
              AND DATE(s.recorded_at) = %s
            """,
            (day.isoformat(),),
            fetch="one",
        )
        return json.dumps(
            {
                "ok": True,
                "date": day.isoformat(),
                "order_count": int(row["order_count"]),
                "total_revenue_inr": float(row["total_revenue"]),
            }
        )
    except Exception:
        log.exception("get_daily_sales failed")
        return json.dumps({"ok": False, "error": "Unable to query daily sales right now."})


@tool
def get_weekly_sales(runtime: ToolRuntime, end_date: Optional[str] = None) -> str:
    """Get total sales count, revenue, and daily breakdown for the 7-day window ending on end_date (owner only).

    Args:
        end_date: Optional inclusive end date (YYYY-MM-DD). Defaults to today.
    """
    err = _require_owner(runtime)
    if err:
        return err

    try:
        end_d = date.fromisoformat(end_date.strip()) if end_date else config.get_local_today()
    except ValueError:
        return json.dumps({"ok": False, "error": "end_date must be YYYY-MM-DD."})

    start_d = end_d - timedelta(days=6)
    try:
        summary = execute_query(
            """
            SELECT COUNT(DISTINCT s.order_id) AS order_count, COALESCE(SUM(s.total_amount), 0) AS total_revenue
            FROM sales s
            JOIN orders o ON s.order_id = o.order_id
            WHERE o.status IN ('ACCEPTED', 'COLLECTED')
              AND DATE(s.recorded_at) BETWEEN %s AND %s
            """,
            (start_d.isoformat(), end_d.isoformat()),
            fetch="one",
        )
        breakdown = execute_query(
            """
            SELECT DATE(s.recorded_at) AS sale_date,
                   COUNT(DISTINCT s.order_id) AS order_count,
                   COALESCE(SUM(s.total_amount), 0) AS revenue
            FROM sales s
            JOIN orders o ON s.order_id = o.order_id
            WHERE o.status IN ('ACCEPTED', 'COLLECTED')
              AND DATE(s.recorded_at) BETWEEN %s AND %s
            GROUP BY DATE(s.recorded_at)
            ORDER BY sale_date ASC
            """,
            (start_d.isoformat(), end_d.isoformat()),
            fetch="all",
        )
        return json.dumps(
            {
                "ok": True,
                "start_date": start_d.isoformat(),
                "end_date": end_d.isoformat(),
                "order_count": int(summary["order_count"]),
                "total_revenue_inr": float(summary["total_revenue"]),
                "daily_breakdown": [
                    {
                        "date": r["sale_date"].isoformat(),
                        "order_count": int(r["order_count"]),
                        "revenue_inr": float(r["revenue"]),
                    }
                    for r in breakdown
                ],
            }
        )
    except Exception:
        log.exception("get_weekly_sales failed")
        return json.dumps({"ok": False, "error": "Unable to query weekly sales right now."})


@tool
def get_monthly_sales(
    runtime: ToolRuntime,
    year: Optional[int] = None,
    month: Optional[int] = None,
) -> str:
    """Get monthly sales count, revenue, and category breakdown (owner only).

    Args:
        year: 4-digit year; defaults to current year.
        month: Month number (1-12); defaults to current month.
    """
    err = _require_owner(runtime)
    if err:
        return err

    now = config.get_local_now()
    y = int(year) if year is not None else now.year
    m = int(month) if month is not None else now.month
    if m < 1 or m > 12 or y < 2000 or y > 2100:
        return json.dumps({"ok": False, "error": "Provide a valid year and month (1-12)."})

    try:
        summary = execute_query(
            """
            SELECT COUNT(DISTINCT s.order_id) AS order_count, COALESCE(SUM(s.total_amount), 0) AS total_revenue
            FROM sales s
            JOIN orders o ON s.order_id = o.order_id
            WHERE o.status IN ('ACCEPTED', 'COLLECTED')
              AND YEAR(s.recorded_at) = %s AND MONTH(s.recorded_at) = %s
            """,
            (y, m),
            fetch="one",
        )
        by_cat = execute_query(
            """
            SELECT c.name AS category,
                   COALESCE(SUM(oi.quantity), 0) AS units_sold,
                   COALESCE(SUM(oi.line_total), 0) AS revenue
            FROM sales s
            JOIN orders o ON s.order_id = o.order_id
            JOIN order_items oi ON s.order_id = oi.order_id
            JOIN products p ON oi.product_id = p.product_id
            JOIN product_categories c ON p.category_id = c.category_id
            WHERE o.status IN ('ACCEPTED', 'COLLECTED')
              AND YEAR(s.recorded_at) = %s AND MONTH(s.recorded_at) = %s
            GROUP BY c.category_id, c.name
            ORDER BY revenue DESC
            """,
            (y, m),
            fetch="all",
        )
        return json.dumps(
            {
                "ok": True,
                "year": y,
                "month": m,
                "order_count": int(summary["order_count"]),
                "total_revenue_inr": float(summary["total_revenue"]),
                "by_category": [
                    {
                        "category": r["category"],
                        "units_sold": int(r["units_sold"]),
                        "revenue_inr": float(r["revenue"]),
                    }
                    for r in by_cat
                ],
            }
        )
    except Exception:
        log.exception("get_monthly_sales failed")
        return json.dumps({"ok": False, "error": "Unable to query monthly sales right now."})


@tool
def get_frequently_ordered_products(
    runtime: ToolRuntime,
    days: int = 30,
    limit: int = 5,
) -> str:
    """Rank the most frequently ordered products from accepted orders over the past N days (owner only).

    Args:
        days: Lookback window in days (1 to 365).
        limit: Number of top products to return (1 to 20).
    """
    err = _require_owner(runtime)
    if err:
        return err

    window = max(1, min(int(days), 365))
    top_n = max(1, min(int(limit), 20))
    try:
        rows = execute_query(
            """
            SELECT p.product_id, p.brand, p.model, c.name AS category,
                   COUNT(DISTINCT o.order_id) AS order_count,
                   SUM(oi.quantity) AS total_units,
                   SUM(oi.line_total) AS total_revenue
            FROM order_items oi
            JOIN orders o ON oi.order_id = o.order_id
            JOIN products p ON oi.product_id = p.product_id
            JOIN product_categories c ON p.category_id = c.category_id
            WHERE o.status IN ('ACCEPTED', 'COLLECTED')
              AND o.created_at >= DATE_SUB(NOW(), INTERVAL %s DAY)
            GROUP BY p.product_id, p.brand, p.model, c.name
            ORDER BY total_units DESC, order_count DESC
            LIMIT %s
            """,
            (window, top_n),
            fetch="all",
        )
        return json.dumps(
            {
                "ok": True,
                "days": window,
                "top_products": [
                    {
                        "product_id": r["product_id"],
                        "brand": r["brand"],
                        "model": r["model"],
                        "category": r["category"],
                        "order_count": int(r["order_count"]),
                        "total_units": int(r["total_units"]),
                        "total_revenue_inr": float(r["total_revenue"]),
                    }
                    for r in rows
                ],
            }
        )
    except Exception:
        log.exception("get_frequently_ordered_products failed")
        return json.dumps({"ok": False, "error": "Unable to query top products right now."})


@tool
def get_low_stock_summary(runtime: ToolRuntime, threshold: Optional[int] = None) -> str:
    """Summarize all active products whose stock is at or below LOW_STOCK_THRESHOLD (owner only).

    Args:
        threshold: Optional threshold override; defaults to LOW_STOCK_THRESHOLD.
    """
    err = _require_owner(runtime)
    if err:
        return err

    eff = config.LOW_STOCK_THRESHOLD if threshold is None else max(0, int(threshold))
    try:
        rows = execute_query(
            """
            SELECT p.product_id, p.sku, p.brand, p.model, c.name AS category, i.stock_qty
            FROM products p
            JOIN product_categories c ON p.category_id = c.category_id
            JOIN inventory i ON p.product_id = i.product_id
            WHERE p.is_active = 1 AND i.stock_qty <= %s
            ORDER BY i.stock_qty ASC, p.product_id ASC
            """,
            (eff,),
            fetch="all",
        )
        return json.dumps(
            {
                "ok": True,
                "threshold": eff,
                "count": len(rows),
                "items": [
                    {
                        "product_id": r["product_id"],
                        "sku": r["sku"],
                        "brand": r["brand"],
                        "model": r["model"],
                        "category": r["category"],
                        "stock_qty": int(r["stock_qty"]),
                    }
                    for r in rows
                ],
            }
        )
    except Exception:
        log.exception("get_low_stock_summary failed")
        return json.dumps({"ok": False, "error": "Unable to query low-stock inventory right now."})


@tool
def generate_and_email_business_report(
    runtime: ToolRuntime,
    report_type: str = "all",
    period: str = "daily",
    target_date: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    year: Optional[int] = None,
    month: Optional[int] = None,
) -> str:
    """Generate a detailed PDF business report (sales, low_stock, frequently_ordered, business_summary, or all) and email it to the configured owner email address (OWNER ONLY).

    Args:
        report_type: One of 'sales', 'low_stock', 'frequently_ordered', 'business_summary', or 'all' (combined report).
        period: One of 'daily', 'weekly', 'monthly', or 'custom'.
        target_date: Optional YYYY-MM-DD when period='daily'.
        start_date: Optional YYYY-MM-DD when period='custom' or 'weekly'.
        end_date: Optional YYYY-MM-DD when period='custom' or 'weekly'.
        year: Optional 4-digit year when period='monthly'.
        month: Optional month (1-12) when period='monthly'.
    """
    err = _require_owner(runtime)
    if err:
        return err

    ctx = getattr(runtime, "context", None)
    owner_chat_id = getattr(ctx, "owner_chat_id", None)

    try:
        pkg = build_report_package(
            report_type=report_type,
            period=period,
            target_date=target_date,
            start_date=start_date,
            end_date=end_date,
            year=year,
            month=month,
        )
    except ValueError as val_err:
        return json.dumps({"ok": False, "email_delivered": False, "error": str(val_err)})
    except Exception:
        log.exception("build_report_package failed")
        return json.dumps({"ok": False, "email_delivered": False, "error": "Failed retrieving report data from MySQL."})

    try:
        pdf_path = generate_business_report_pdf(pkg)
    except Exception as pdf_exc:
        log.exception("generate_business_report_pdf failed")
        log_audit(
            "owner",
            str(owner_chat_id) if owner_chat_id is not None else None,
            "OWNER_REPORT_PDF_FAILED",
            "business_report",
            report_type,
            {"error": str(pdf_exc)},
            "FAILURE",
        )
        return json.dumps({"ok": False, "email_delivered": False, "error": f"Failed generating PDF report: {pdf_exc}"})

    subject = f"City Computers — {pkg['title']} ({pkg['period_label']})"
    summary_lines = [
        f"Hello,",
        "",
        f"Attached is your requested {pkg['title']} for {pkg['period_label']}.",
        f"Generated on: {pkg['generated_at']} ({pkg['timezone']})",
        f"Sections included: {', '.join(s.replace('_', ' ').title() for s in pkg['sections'])}",
        "",
        "Regards,",
        "City Computers Reporting Service",
    ]
    ref_id = f"{pkg['period_key']}:{secrets.token_hex(4)}"

    email_res = send_owner_report_email(
        pdf_path=pdf_path,
        subject=subject,
        body="\n".join(summary_lines),
        report_ref_id=ref_id,
        owner_chat_id=owner_chat_id,
    )

    if not email_res.get("delivered"):
        log_audit(
            "owner",
            str(owner_chat_id) if owner_chat_id is not None else None,
            "OWNER_REPORT_EMAIL_FAILED",
            "business_report",
            ref_id,
            {"title": pkg["title"], "period": pkg["period_label"], "error": email_res.get("error")},
            "FAILURE",
        )
        return json.dumps(
            {
                "ok": False,
                "email_delivered": False,
                "report_title": pkg["title"],
                "period_label": pkg["period_label"],
                "recipient_email": email_res.get("recipient_email"),
                "error": email_res.get("error") or "Failed sending report email.",
            }
        )

    log_audit(
        "owner",
        str(owner_chat_id) if owner_chat_id is not None else None,
        "OWNER_REPORT_EMAILED",
        "business_report",
        ref_id,
        {"title": pkg["title"], "period": pkg["period_label"], "recipient": email_res.get("recipient_email")},
        "SUCCESS",
    )
    return json.dumps(
        {
            "ok": True,
            "email_delivered": True,
            "report_title": pkg["title"],
            "period_label": pkg["period_label"],
            "sections": pkg["sections"],
            "recipient_email": email_res.get("recipient_email"),
            "generated_at": pkg["generated_at"],
        }
    )
