import logging
import re
from pathlib import Path
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.pdfgen import canvas
from reportlab.platypus import (
    KeepTogether,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

import config

log = logging.getLogger("city_computers")

BRAND_PRIMARY = colors.HexColor("#1B365D")
BRAND_ACCENT = colors.HexColor("#2E6F95")
BRAND_SURFACE = colors.HexColor("#F4F7FA")
BORDER_COLOR = colors.HexColor("#D0D7DE")
TEXT_MUTED = colors.HexColor("#57606A")


class _NumberedCanvas(canvas.Canvas):
    """Canvas that renders a clean footer with generation metadata and 'Page X of Y'."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._saved_page_states = []

    def showPage(self):
        self._saved_page_states.append(dict(self.__dict__))
        self._startPage()

    def save(self):
        num_pages = len(self._saved_page_states)
        for state in self._saved_page_states:
            self.__dict__.update(state)
            self._draw_footer(num_pages)
            super().showPage()
        super().save()

    def _draw_footer(self, page_count: int):
        page_width, _ = A4
        self.saveState()
        self.setStrokeColor(BORDER_COLOR)
        self.setLineWidth(0.5)
        self.line(15 * mm, 15 * mm, page_width - 15 * mm, 15 * mm)
        self.setFont("Helvetica", 8)
        self.setFillColor(TEXT_MUTED)
        self.drawString(15 * mm, 10 * mm, f"{config.BUSINESS_NAME} | Confidential Internal Business Report")
        self.drawRightString(page_width - 15 * mm, 10 * mm, f"Page {self._pageNumber} of {page_count}")
        self.restoreState()


def _fmt_inr(value: float) -> str:
    return f"Rs {float(value):,.2f}"


def _p(text: str, style: ParagraphStyle) -> Paragraph:
    return Paragraph(escape(str(text or "")), style)


def _styled_table(data: list[list], col_widths: list[float], *, align_right_cols: tuple[int, ...] = ()) -> Table:
    tbl = Table(data, colWidths=col_widths, repeatRows=1)
    commands = [
        ("BACKGROUND", (0, 0), (-1, 0), BRAND_PRIMARY),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, 0), 8.5),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("GRID", (0, 0), (-1, -1), 0.4, BORDER_COLOR),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, BRAND_SURFACE]),
    ]
    for col_idx in align_right_cols:
        commands.append(("ALIGN", (col_idx, 1), (col_idx, -1), "RIGHT"))
    tbl.setStyle(TableStyle(commands))
    return tbl


def generate_business_report_pdf(report_pkg: dict, output_path: Path | None = None) -> Path:
    """Render a multi-section ReportLab PDF fitting cleanly within A4 margins."""
    config.REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    if output_path is None:
        slug = re.sub(r"[^a-z0-9_]+", "_", report_pkg["title"].lower()).strip("_")
        stamp = config.get_local_now().strftime("%Y%m%d_%H%M%S")
        output_path = config.REPORTS_DIR / f"city_computers_{slug}_{stamp}.pdf"

    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "CCBrandTitle",
        parent=styles["Heading1"],
        fontName="Helvetica-Bold",
        fontSize=18,
        textColor=BRAND_PRIMARY,
        spaceAfter=2,
    )
    subtitle_style = ParagraphStyle(
        "CCSubtitle",
        parent=styles["Heading2"],
        fontName="Helvetica-Bold",
        fontSize=13,
        textColor=BRAND_ACCENT,
        spaceAfter=6,
    )
    meta_style = ParagraphStyle(
        "CCMeta",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=9,
        textColor=TEXT_MUTED,
        spaceAfter=2,
    )
    section_heading = ParagraphStyle(
        "CCSection",
        parent=styles["Heading2"],
        fontName="Helvetica-Bold",
        fontSize=12,
        textColor=BRAND_PRIMARY,
        spaceBefore=12,
        spaceAfter=6,
    )
    sub_heading = ParagraphStyle(
        "CCSubSection",
        parent=styles["Heading3"],
        fontName="Helvetica-Bold",
        fontSize=10,
        textColor=BRAND_ACCENT,
        spaceBefore=8,
        spaceAfter=4,
    )
    body_style = ParagraphStyle(
        "CCBody",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=9,
        leading=12,
        spaceAfter=4,
    )
    cell_style = ParagraphStyle(
        "CCCell",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=8.5,
        leading=11,
    )
    cell_right_style = ParagraphStyle(
        "CCCellRight",
        parent=cell_style,
        alignment=2,  # TA_RIGHT
    )
    header_cell_style = ParagraphStyle(
        "CCHeaderCell",
        parent=styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=8.5,
        leading=11,
        textColor=colors.white,
    )

    # Usable A4 width: 210mm - 30mm margins = 180mm (~510 pt)
    usable_width = A4[0] - 30 * mm
    story = []

    # Document Header
    story.append(Paragraph(escape(config.BUSINESS_NAME), title_style))
    story.append(Paragraph(escape(report_pkg["title"]), subtitle_style))
    story.append(Paragraph(f"Reporting Period: {escape(report_pkg['period_label'])}", meta_style))
    story.append(
        Paragraph(
            f"Generated On: {escape(report_pkg['generated_at'])} ({escape(report_pkg['timezone'])})",
            meta_style,
        )
    )
    story.append(Spacer(1, 8))

    # Executive Summary Box
    sections = report_pkg["sections"]
    data = report_pkg["data"]
    exec_bullets = [f"Sections Included: {', '.join(s.replace('_', ' ').title() for s in sections)}"]
    if "business_summary" in data:
        bs = data["business_summary"]
        exec_bullets.append(
            f"Completed Sales: {bs['completed_orders']} orders totaling {_fmt_inr(bs['total_revenue_inr'])} ({bs['total_products_sold']} units sold)."
        )
        exec_bullets.append(
            f"Non-Sale Orders: {bs['pending_orders']} pending, {bs['rejected_orders']} rejected, {bs['cancelled_orders']} cancelled (excluded from revenue)."
        )
    elif "sales" in data:
        sr = data["sales"]
        exec_bullets.append(
            f"Completed Sales: {sr['completed_orders']} orders totaling {_fmt_inr(sr['total_revenue_inr'])}, Avg Order Value {_fmt_inr(sr['average_order_value_inr'])}."
        )
    if "low_stock" in data:
        ls = data["low_stock"]
        exec_bullets.append(
            f"Low-Stock Alerts: {ls['low_stock_count']} active products at or below threshold ({ls['out_of_stock_count']} out of stock)."
        )

    exec_table = Table(
        [[Paragraph("<b>Executive Summary</b><br/>" + "<br/>".join(escape(b) for b in exec_bullets), body_style)]],
        colWidths=[usable_width],
    )
    exec_table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, -1), BRAND_SURFACE),
                ("BOX", (0, 0), (-1, -1), 0.75, BRAND_ACCENT),
                ("TOPPADDING", (0, 0), (-1, -1), 8),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
                ("LEFTPADDING", (0, 0), (-1, -1), 10),
                ("RIGHTPADDING", (0, 0), (-1, -1), 10),
            ]
        )
    )
    story.append(exec_table)
    story.append(Spacer(1, 8))

    # SECTION D: Overall Business Summary
    if "business_summary" in data:
        bs = data["business_summary"]
        story.append(Paragraph("Overall Business Summary", section_heading))
        kpi_rows = [
            [_p("Metric", header_cell_style), _p("Value", header_cell_style), _p("Notes", header_cell_style)],
            [_p("Total Orders Created", cell_style), _p(bs["total_orders"], cell_right_style), _p("All statuses in reporting period", cell_style)],
            [_p("Completed Sales Orders", cell_style), _p(bs["completed_orders"], cell_right_style), _p(f"Accepted + Collected ({bs['collected_orders']} collected)", cell_style)],
            [_p("Pending Approval Orders", cell_style), _p(bs["pending_orders"], cell_right_style), _p("Awaiting owner Telegram decision", cell_style)],
            [_p("Rejected Orders", cell_style), _p(bs["rejected_orders"], cell_right_style), _p("Excluded from completed sales", cell_style)],
            [
                _p("Cancelled Orders", cell_style),
                _p(bs["cancelled_orders"], cell_right_style),
                _p(f"Customer: {bs['customer_cancelled_orders']} | Auto (24h missed pickup): {bs['auto_cancelled_orders']}", cell_style),
            ],
            [_p("Completed Revenue", cell_style), _p(_fmt_inr(bs["total_revenue_inr"]), cell_right_style), _p("Calculated strictly from completed sales", cell_style)],
            [_p("Total Products Sold", cell_style), _p(bs["total_products_sold"], cell_right_style), _p("Units across completed sales only", cell_style)],
            [_p("Low-Stock Products", cell_style), _p(bs["low_stock_count"], cell_right_style), _p("At or below minimum stock threshold", cell_style)],
        ]
        story.append(_styled_table(kpi_rows, [usable_width * 0.34, usable_width * 0.22, usable_width * 0.44]))

        if bs["top_performing_products"]:
            story.append(Paragraph("Top-Performing Products (Completed Sales)", sub_heading))
            top_rows = [
                [
                    _p("Product Name", header_cell_style),
                    _p("Category", header_cell_style),
                    _p("Units Sold", header_cell_style),
                    _p("Revenue", header_cell_style),
                ]
            ]
            for item in bs["top_performing_products"]:
                top_rows.append(
                    [
                        _p(item["product_name"], cell_style),
                        _p(item["category"], cell_style),
                        _p(item["units_sold"], cell_right_style),
                        _p(_fmt_inr(item["revenue_inr"]), cell_right_style),
                    ]
                )
            story.append(_styled_table(top_rows, [usable_width * 0.42, usable_width * 0.22, usable_width * 0.14, usable_width * 0.22]))
        else:
            story.append(Paragraph("No completed product sales recorded in this reporting period.", body_style))

    # SECTION A: Sales & Revenue Report
    if "sales" in data:
        sr = data["sales"]
        story.append(Paragraph("Sales & Revenue Report", section_heading))
        summary_tbl = [
            [_p("Sales Metric", header_cell_style), _p("Value", header_cell_style)],
            [_p("Total Completed Sales (Orders)", cell_style), _p(sr["total_sales"], cell_right_style)],
            [_p("Total Revenue (Completed Orders Only)", cell_style), _p(_fmt_inr(sr["total_revenue_inr"]), cell_right_style)],
            [_p("Total Products Sold (Units)", cell_style), _p(sr["total_products_sold"], cell_right_style)],
            [_p("Average Order Value", cell_style), _p(_fmt_inr(sr["average_order_value_inr"]), cell_right_style)],
        ]
        story.append(_styled_table(summary_tbl, [usable_width * 0.65, usable_width * 0.35]))

        story.append(Paragraph("Order Status Summary (Sales vs Non-Sale Orders)", sub_heading))
        if sr["order_status_summary"]:
            st_rows = [
                [
                    _p("Order Status", header_cell_style),
                    _p("Orders", header_cell_style),
                    _p("Order Value", header_cell_style),
                    _p("Counted in Sales?", header_cell_style),
                ]
            ]
            for row in sr["order_status_summary"]:
                st_rows.append(
                    [
                        _p(row["status"], cell_style),
                        _p(row["order_count"], cell_right_style),
                        _p(_fmt_inr(row["order_value_inr"]), cell_right_style),
                        _p("Yes" if row["counted_as_sale"] else "No", cell_style),
                    ]
                )
            story.append(_styled_table(st_rows, [usable_width * 0.25, usable_width * 0.18, usable_width * 0.32, usable_width * 0.25]))
        else:
            story.append(Paragraph("No orders recorded during this reporting period.", body_style))

        story.append(Paragraph("Sales Breakdown by Product", sub_heading))
        if sr["by_product"]:
            prod_rows = [
                [
                    _p("Product", header_cell_style),
                    _p("Category", header_cell_style),
                    _p("Orders", header_cell_style),
                    _p("Units", header_cell_style),
                    _p("Revenue", header_cell_style),
                ]
            ]
            for item in sr["by_product"]:
                prod_rows.append(
                    [
                        _p(item["product_name"], cell_style),
                        _p(item["category"], cell_style),
                        _p(item["completed_orders"], cell_right_style),
                        _p(item["units_sold"], cell_right_style),
                        _p(_fmt_inr(item["revenue_inr"]), cell_right_style),
                    ]
                )
            prod_rows.append(
                [
                    _p("<b>Total</b>", cell_style),
                    _p("", cell_style),
                    _p(sr["completed_orders"], cell_right_style),
                    _p(sr["total_products_sold"], cell_right_style),
                    _p(f"<b>{_fmt_inr(sr['total_revenue_inr'])}</b>", cell_right_style),
                ]
            )
            story.append(
                _styled_table(
                    prod_rows,
                    [usable_width * 0.36, usable_width * 0.20, usable_width * 0.12, usable_width * 0.11, usable_width * 0.21],
                )
            )
        else:
            story.append(Paragraph("No completed product sales found for this reporting period.", body_style))

        story.append(Paragraph("Sales Breakdown by Date", sub_heading))
        if sr["by_date"]:
            date_rows = [
                [
                    _p("Date", header_cell_style),
                    _p("Completed Orders", header_cell_style),
                    _p("Units Sold", header_cell_style),
                    _p("Revenue", header_cell_style),
                ]
            ]
            for d in sr["by_date"]:
                date_rows.append(
                    [
                        _p(d["date"], cell_style),
                        _p(d["completed_orders"], cell_right_style),
                        _p(d["units_sold"], cell_right_style),
                        _p(_fmt_inr(d["revenue_inr"]), cell_right_style),
                    ]
                )
            story.append(_styled_table(date_rows, [usable_width * 0.28, usable_width * 0.24, usable_width * 0.20, usable_width * 0.28]))
        else:
            story.append(Paragraph("No dated sales breakdown available for this reporting period.", body_style))

    # SECTION B: Low-Stock Products Report
    if "low_stock" in data:
        ls = data["low_stock"]
        heading_blk = KeepTogether(
            [
                Paragraph("Low-Stock Products Report", section_heading),
                Paragraph(
                    f"Products at or below configured minimum stock threshold: {ls['low_stock_count']} "
                    f"(Out of Stock: {ls['out_of_stock_count']}).",
                    body_style,
                ),
            ]
        )
        story.append(heading_blk)
        if ls["items"]:
            ls_rows = [
                [
                    _p("Product Name", header_cell_style),
                    _p("Category", header_cell_style),
                    _p("Available", header_cell_style),
                    _p("Threshold", header_cell_style),
                    _p("Status", header_cell_style),
                ]
            ]
            for item in ls["items"]:
                ls_rows.append(
                    [
                        _p(item["product_name"], cell_style),
                        _p(item["category"], cell_style),
                        _p(item["available_stock"], cell_right_style),
                        _p(item["min_threshold"], cell_right_style),
                        _p(item["stock_status"], cell_style),
                    ]
                )
            story.append(
                _styled_table(
                    ls_rows,
                    [usable_width * 0.37, usable_width * 0.21, usable_width * 0.12, usable_width * 0.12, usable_width * 0.18],
                )
            )
        else:
            story.append(Paragraph("All active products are currently above their low-stock thresholds.", body_style))

    # SECTION C: Frequently Ordered Products Report
    if "frequently_ordered" in data:
        fq = data["frequently_ordered"]
        story.append(Paragraph("Frequently Ordered Products Report", section_heading))
        story.append(Paragraph(escape(fq["ranking_criteria"]), body_style))
        if fq["products"]:
            fq_rows = [
                [
                    _p("Product Name", header_cell_style),
                    _p("Category", header_cell_style),
                    _p("Completed Orders", header_cell_style),
                    _p("Sold Qty", header_cell_style),
                    _p("Sales Value", header_cell_style),
                    _p("All Demand (Cancelled)", header_cell_style),
                ]
            ]
            for item in fq["products"]:
                demand_text = f"{item['total_demand_qty']} units ({item['cancelled_qty']} cancelled)"
                fq_rows.append(
                    [
                        _p(item["product_name"], cell_style),
                        _p(item["category"], cell_style),
                        _p(item["completed_order_count"], cell_right_style),
                        _p(item["completed_qty"], cell_right_style),
                        _p(_fmt_inr(item["completed_sales_value_inr"]), cell_right_style),
                        _p(demand_text, cell_style),
                    ]
                )
            story.append(
                _styled_table(
                    fq_rows,
                    [
                        usable_width * 0.28,
                        usable_width * 0.16,
                        usable_width * 0.13,
                        usable_width * 0.10,
                        usable_width * 0.17,
                        usable_width * 0.16,
                    ],
                )
            )
        else:
            story.append(Paragraph("No product order activity found for this reporting period.", body_style))

    doc = SimpleDocTemplate(
        str(output_path),
        pagesize=A4,
        leftMargin=15 * mm,
        rightMargin=15 * mm,
        topMargin=15 * mm,
        bottomMargin=22 * mm,
        title=report_pkg["title"],
        author=config.BUSINESS_NAME,
    )
    doc.build(story, canvasmaker=_NumberedCanvas)
    return output_path
