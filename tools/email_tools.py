import json
import logging
import smtplib
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from pathlib import Path
from typing import Optional

from langchain.tools import ToolRuntime, tool

import config
from database.connection import db_transaction, execute_query, log_audit

log = logging.getLogger("city_computers")

_PLACEHOLDER_EMAIL_SUFFIXES = ("@example.com", "@example.org", "@example.net", ".local", ".invalid", ".test")


def _is_placeholder_email(email_addr: str) -> bool:
    lowered = (email_addr or "").strip().lower()
    return any(lowered.endswith(suffix) for suffix in _PLACEHOLDER_EMAIL_SUFFIXES)


def _open_smtp_session(sender: str, password: str) -> smtplib.SMTP_SSL:
    server = smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=20)
    server.login(sender, password)
    return server


def send_email_smtp(
    to_email: str,
    subject: str,
    body: str,
    *,
    event_type: str = "SYSTEM_EMAIL",
    actor_type: str = "system",
    actor_id: Optional[str] = None,
    target_type: Optional[str] = None,
    target_id: Optional[str] = None,
    smtp_server: Optional[smtplib.SMTP_SSL] = None,
    attachments: Optional[list] = None,
) -> dict:
    """Submit an email via Gmail SMTP and return verified submission status."""
    sender = config.GMAIL_ADDRESS
    password = config.GMAIL_APP_PASSWORD

    if not sender or not password:
        err = "Gmail SMTP credentials are not configured."
        log.error("Email skipped (%s -> %s): %s", event_type, to_email, err)
        log_audit(
            actor_type,
            actor_id,
            event_type,
            target_type,
            target_id,
            {"to": to_email, "subject": subject, "error": err},
            "FAILURE",
        )
        return {"ok": False, "delivered": False, "error": err}

    msg = EmailMessage()
    msg["From"] = sender
    msg["Reply-To"] = sender
    msg["To"] = to_email.strip()
    msg["Subject"] = subject.strip()
    msg["Date"] = formatdate(localtime=True)
    sender_domain = sender.split("@", 1)[1].strip() if "@" in sender else None
    msg["Message-ID"] = make_msgid(domain=sender_domain)
    msg.set_content(body)

    if attachments:
        for att in attachments:
            if isinstance(att, (str, Path)):
                path_obj = Path(att)
                data = path_obj.read_bytes()
                filename = path_obj.name
                maintype, subtype = "application", "pdf"
            elif isinstance(att, dict):
                data = att["content"]
                filename = att.get("filename", "attachment.pdf")
                maintype = att.get("maintype", "application")
                subtype = att.get("subtype", "pdf")
            else:
                continue
            msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=filename)

    try:
        if smtp_server is not None:
            try:
                refused = smtp_server.send_message(msg)
            except smtplib.SMTPServerDisconnected:
                with _open_smtp_session(sender, password) as fresh_server:
                    refused = fresh_server.send_message(msg)
        else:
            with _open_smtp_session(sender, password) as server:
                refused = server.send_message(msg)

        if refused:
            err = f"SMTP server refused recipient(s): {list(refused.keys())}"
            log.error("SMTP refused recipient for %s: %s", to_email, err)
            log_audit(
                actor_type,
                actor_id,
                event_type,
                target_type,
                target_id,
                {"to": to_email, "subject": subject, "error": err},
                "FAILURE",
            )
            return {"ok": False, "delivered": False, "error": err}

        log.info("SMTP submission accepted for %s (%s)", to_email, subject)
        log_audit(
            actor_type,
            actor_id,
            event_type,
            target_type,
            target_id,
            {"to": to_email, "subject": subject},
            "SUCCESS",
        )
        return {"ok": True, "delivered": True, "error": None}
    except Exception as exc:
        log.exception("SMTP email submission failed for %s", to_email)
        log_audit(
            actor_type,
            actor_id,
            event_type,
            target_type,
            target_id,
            {"to": to_email, "subject": subject, "error": str(exc)},
            "FAILURE",
        )
        return {"ok": False, "delivered": False, "error": str(exc)}


_REAL_SEND_EMAIL_SMTP = send_email_smtp


def send_and_track_notification(
    *,
    event_type: str,
    ref_type: str,
    ref_id: str,
    to_email: str,
    subject: str,
    body: str,
    actor_type: str = "system",
    actor_id: Optional[str] = None,
    smtp_server: Optional[smtplib.SMTP_SSL] = None,
) -> dict:
    """Persist notification intent in email_notifications, deduplicate across restarts, and submit via SMTP."""
    notification_id = None
    try:
        with db_transaction() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT IGNORE INTO email_notifications
                        (event_type, ref_type, ref_id, recipient_email, subject, body, status, attempts)
                    VALUES (%s, %s, %s, %s, %s, %s, 'PENDING', 0)
                    """,
                    (event_type, ref_type, ref_id, to_email.strip(), subject.strip(), body),
                )
                cur.execute(
                    """
                    SELECT notification_id, status, attempts
                    FROM email_notifications
                    WHERE event_type = %s AND ref_type = %s AND ref_id = %s
                    FOR UPDATE
                    """,
                    (event_type, ref_type, ref_id),
                )
                row = cur.fetchone()
                if not row:
                    return {"ok": False, "delivered": False, "error": "Failed to record notification outbox row."}
                if row["status"] == "SENT":
                    return {"ok": True, "delivered": True, "already_sent": True, "error": None}

                notification_id = row["notification_id"]
                cur.execute(
                    """
                    UPDATE email_notifications
                    SET status = 'PENDING',
                        attempts = attempts + 1,
                        recipient_email = %s,
                        subject = %s,
                        body = %s
                    WHERE notification_id = %s
                    """,
                    (to_email.strip(), subject.strip(), body, notification_id),
                )
    except Exception as exc:
        log.exception("Failed preparing email_notifications row for %s:%s", event_type, ref_id)
        return {"ok": False, "delivered": False, "error": str(exc)}

    smtp_kwargs = {"smtp_server": smtp_server} if smtp_server is not None else {}
    res = send_email_smtp(
        to_email=to_email,
        subject=subject,
        body=body,
        event_type=event_type,
        actor_type=actor_type,
        actor_id=actor_id,
        target_type=ref_type,
        target_id=ref_id,
        **smtp_kwargs,
    )

    try:
        with db_transaction() as conn:
            with conn.cursor() as cur:
                if res["delivered"]:
                    cur.execute(
                        """
                        UPDATE email_notifications
                        SET status = 'SENT', sent_at = NOW(), last_error = NULL
                        WHERE notification_id = %s
                        """,
                        (notification_id,),
                    )
                else:
                    cur.execute(
                        """
                        UPDATE email_notifications
                        SET status = 'FAILED', last_error = %s
                        WHERE notification_id = %s
                        """,
                        ((res.get("error") or "Unknown SMTP error")[:1000], notification_id),
                    )
    except Exception:
        log.exception("Failed updating email_notifications status for notification_id=%s", notification_id)

    return res


def retry_failed_notifications(max_attempts: Optional[int] = None) -> dict:
    """Retry FAILED email notifications that have not exceeded retry limits."""
    cap = config.EMAIL_MAX_RETRIES if max_attempts is None else int(max_attempts)
    retried = 0
    succeeded = 0
    failed = 0

    rows = execute_query(
        """
        SELECT notification_id, event_type, ref_type, ref_id, recipient_email, subject, body, attempts
        FROM email_notifications
        WHERE status = 'FAILED'
          AND attempts < %s
          AND updated_at <= DATE_SUB(NOW(), INTERVAL 10 SECOND)
        ORDER BY updated_at ASC
        LIMIT 10
        """,
        (cap,),
        fetch="all",
    )

    for r in rows:
        retried += 1
        with db_transaction() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT status, attempts FROM email_notifications
                    WHERE notification_id = %s FOR UPDATE
                    """,
                    (r["notification_id"],),
                )
                locked = cur.fetchone()
                if not locked or locked["status"] != "FAILED" or locked["attempts"] >= cap:
                    continue
                cur.execute(
                    "UPDATE email_notifications SET status = 'PENDING', attempts = attempts + 1 WHERE notification_id = %s",
                    (r["notification_id"],),
                )

        res = send_email_smtp(
            to_email=r["recipient_email"],
            subject=r["subject"],
            body=r["body"],
            event_type=f"{r['event_type']}_RETRY",
            actor_type="system",
            target_type=r["ref_type"],
            target_id=r["ref_id"],
        )

        with db_transaction() as conn:
            with conn.cursor() as cur:
                if res["delivered"]:
                    succeeded += 1
                    cur.execute(
                        "UPDATE email_notifications SET status = 'SENT', sent_at = NOW(), last_error = NULL WHERE notification_id = %s",
                        (r["notification_id"],),
                    )
                else:
                    failed += 1
                    cur.execute(
                        "UPDATE email_notifications SET status = 'FAILED', last_error = %s WHERE notification_id = %s",
                        ((res.get("error") or "SMTP retry error")[:1000], r["notification_id"]),
                    )

    return {"retried": retried, "succeeded": succeeded, "failed": failed}


def send_order_status_email(
    *,
    to_email: str,
    customer_name: str,
    order_number: str,
    status: str,
    total_amount: float,
    items: list[dict],
    rejection_reason: Optional[str] = None,
    pickup_date: Optional[str] = None,
    cancellation_reason: Optional[str] = None,
    cancellation_type: Optional[str] = None,
) -> dict:
    """Send tracked transactional order status email (ACCEPTED, REJECTED, or CANCELLED) to customer."""
    lines = [f"Hello {customer_name},", ""]
    if status == "ACCEPTED":
        lines.append(
            f"Your City Computers order {order_number} has been ACCEPTED by our store owner."
        )
        lines.append("")
        lines.append("Order Summary:")
        for item in items:
            lines.append(
                f"- {item['quantity']} x {item['brand']} {item['model']} (Rs {item['line_total']:.2f})"
            )
        lines.append(f"Total Amount: Rs {total_amount:.2f}")
        if pickup_date:
            lines.append(f"Scheduled Pickup Date: {pickup_date}")
        lines.append("")
        lines.append(
            "If you are unable to collect your order on the selected pickup date, please change "
            "your pickup date through our website chat before the scheduled date. If the order is "
            "not collected, it will be automatically cancelled 24 hours after the scheduled pickup date."
        )
        subject = f"City Computers — Order {order_number} Confirmed"
    elif status == "CANCELLED":
        kind = "automatically cancelled" if cancellation_type == "AUTOMATIC" else "cancelled"
        lines.append(f"Your City Computers order {order_number} has been {kind}.")
        if cancellation_reason:
            lines.append(f"Reason: {cancellation_reason}")
        if pickup_date:
            lines.append(f"Scheduled Pickup Date: {pickup_date}")
        lines.append(f"Order Total: Rs {total_amount:.2f}")
        lines.append("")
        lines.append("Please visit our website chat if you would like to place a new order.")
        subject = f"City Computers — Order {order_number} Cancelled"
    else:
        lines.append(
            f"We are sorry, your City Computers order {order_number} could not be confirmed."
        )
        if rejection_reason:
            lines.append(f"Reason: {rejection_reason}")
        lines.append("")
        lines.append("Please visit our website chat if you would like alternative options.")
        subject = f"City Computers — Update on Order {order_number}"

    lines.extend(["", "Thank you,", "City Computers"])
    return send_and_track_notification(
        event_type=f"ORDER_{status}_EMAIL",
        ref_type="order",
        ref_id=order_number,
        to_email=to_email,
        subject=subject,
        body="\n".join(lines),
        actor_type="system",
    )


def send_owner_report_email(
    *,
    pdf_path: Path,
    subject: str,
    body: str,
    report_ref_id: str,
    owner_chat_id: Optional[int] = None,
) -> dict:
    """Email a generated PDF business report to config.OWNER_EMAIL with honest delivery status."""
    recipient = (config.OWNER_EMAIL or "").strip()
    if not recipient:
        err = "OWNER_EMAIL is not configured in .env."
        log.error("Owner report email aborted: %s", err)
        return {"ok": False, "delivered": False, "recipient_email": None, "error": err}

    if not pdf_path.exists():
        err = f"Generated PDF file not found: {pdf_path}"
        log.error(err)
        return {"ok": False, "delivered": False, "recipient_email": recipient, "error": err}

    res = send_email_smtp(
        to_email=recipient,
        subject=subject,
        body=body,
        event_type="OWNER_REPORT_EMAIL",
        actor_type="owner",
        actor_id=str(owner_chat_id) if owner_chat_id is not None else None,
        target_type="business_report",
        target_id=report_ref_id,
        attachments=[pdf_path],
    )

    try:
        with db_transaction() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO email_notifications
                        (event_type, ref_type, ref_id, recipient_email, subject, body, status, attempts, last_error, sent_at)
                    VALUES ('OWNER_REPORT_EMAIL', 'business_report', %s, %s, %s, %s, %s, 1, %s, %s)
                    ON DUPLICATE KEY UPDATE
                        status = VALUES(status),
                        attempts = attempts + 1,
                        last_error = VALUES(last_error),
                        sent_at = VALUES(sent_at)
                    """,
                    (
                        report_ref_id[:64],
                        recipient,
                        subject.strip()[:255],
                        body,
                        "SENT" if res["delivered"] else "FAILED",
                        None if res["delivered"] else (res.get("error") or "SMTP error")[:1000],
                        config.get_local_now() if res["delivered"] else None,
                    ),
                )
    except Exception:
        log.exception("Failed recording OWNER_REPORT_EMAIL row for %s", report_ref_id)

    return {
        "ok": bool(res.get("ok")),
        "delivered": bool(res.get("delivered")),
        "recipient_email": recipient,
        "error": res.get("error"),
    }


def send_repair_completion_email(
    *,
    to_email: str,
    customer_name: str,
    repair_code: str,
    device_name: str,
    technician_notes: Optional[str] = None,
    estimated_cost: Optional[float] = None,
) -> dict:
    """Send tracked automatic repair completion email when repair moves to COMPLETED."""
    lines = [
        f"Hello {customer_name},",
        "",
        f"Your repair ticket {repair_code} for {device_name} is now COMPLETED and ready for pickup at City Computers.",
    ]
    if technician_notes:
        lines.append(f"Technician Notes: {technician_notes}")
    if estimated_cost is not None:
        lines.append(f"Service Total: Rs {float(estimated_cost):.2f}")
    lines.extend(
        [
            "",
            "Pickup Hours: Monday–Saturday 10:00 AM–8:30 PM, Sunday 11:00 AM–6:00 PM.",
            "Please bring your Repair ID when collecting your device.",
            "",
            "Best regards,",
            "City Computers Service Desk",
        ]
    )
    return send_and_track_notification(
        event_type="REPAIR_COMPLETED_EMAIL",
        ref_type="repair",
        ref_id=repair_code,
        to_email=to_email,
        subject=f"City Computers — Repair {repair_code} Completed",
        body="\n".join(lines),
        actor_type="system",
    )


@tool
def draft_promotional_campaign(
    title: str,
    subject: str,
    body: str,
    runtime: ToolRuntime,
) -> str:
    """Save a DRAFT promotional email campaign for explicit owner review on Telegram. Never sends emails.

    Args:
        title: Short internal campaign name.
        subject: Email subject line.
        body: Clear, warm email body text for consenting customers.
    """
    ctx = getattr(runtime, "context", None)
    if getattr(ctx, "role", None) != "owner":
        return json.dumps({"ok": False, "error": "Owner authorization is required to draft promotional offers."})

    clean_title = (title or "").strip()[:160]
    clean_subject = (subject or "").strip()[:255]
    clean_body = (body or "").strip()
    if not clean_title or not clean_subject or not clean_body:
        return json.dumps({"ok": False, "error": "Title, subject, and body are all required."})

    try:
        with db_transaction() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT email
                    FROM customers
                    WHERE role = 'customer' AND is_active = 1 AND marketing_consent = 1
                    ORDER BY customer_id ASC
                    """
                )
                consented_rows = cur.fetchall()
                consented_emails = sorted(
                    [r["email"] for r in consented_rows],
                    key=lambda addr: (1 if _is_placeholder_email(addr) else 0, addr.lower()),
                )
                recipient_count = len(consented_emails)
                cur.execute(
                    """
                    SELECT COUNT(*) AS cnt
                    FROM customers
                    WHERE role = 'customer' AND is_active = 1 AND marketing_consent = 0
                    """
                )
                skipped_unconsented = int(cur.fetchone()["cnt"])

                cur.execute(
                    """
                    INSERT INTO email_campaigns
                        (created_by_chat_id, title, subject, body, status, recipient_count)
                    VALUES (%s, %s, %s, %s, 'DRAFT', %s)
                    """,
                    (
                        getattr(ctx, "owner_chat_id", None),
                        clean_title,
                        clean_subject,
                        clean_body,
                        recipient_count,
                    ),
                )
                campaign_id = cur.lastrowid
                log_audit(
                    "owner",
                    str(getattr(ctx, "owner_chat_id", "")),
                    "CAMPAIGN_DRAFTED",
                    "email_campaign",
                    str(campaign_id),
                    {"title": clean_title, "recipient_count": recipient_count},
                    "SUCCESS",
                    conn=conn,
                )

        return json.dumps(
            {
                "ok": True,
                "campaign_id": campaign_id,
                "status": "DRAFT",
                "title": clean_title,
                "subject": clean_subject,
                "body": clean_body,
                "consented_recipient_count": recipient_count,
                "recipient_emails": consented_emails,
                "skipped_unconsented_count": skipped_unconsented,
            }
        )
    except Exception:
        log.exception("draft_promotional_campaign failed")
        return json.dumps({"ok": False, "error": "Failed to save campaign draft."})


@tool
def create_active_offer(
    code: str,
    title: str,
    description: str,
    runtime: ToolRuntime,
    discount_percent: Optional[float] = None,
    flat_discount_inr: Optional[float] = None,
    applicable_category: Optional[str] = None,
    min_order_amount: float = 0.0,
) -> str:
    """Create an owner-approved active discount offer in MySQL so customers can see eligible discounts (OWNER ONLY).

    Args:
        code: Unique promo code (e.g., 'PRINTER10').
        title: Short offer title.
        description: Eligibility & discount explanation.
        discount_percent: Optional percentage discount (0-90).
        flat_discount_inr: Optional flat INR discount (>= 0).
        applicable_category: Optional category slug ('laptops', 'computer_accessories', 'printers', 'cctv_cameras').
        min_order_amount: Minimum order total in INR (default 0).
    """
    ctx = getattr(runtime, "context", None)
    if getattr(ctx, "role", None) != "owner":
        return json.dumps({"ok": False, "error": "Owner authorization is required to create offers."})

    clean_code = (code or "").strip().upper()[:40]
    clean_title = (title or "").strip()[:160]
    clean_desc = (description or "").strip()
    if not clean_code or not clean_title or not clean_desc:
        return json.dumps({"ok": False, "error": "Offer code, title, and description are required."})

    try:
        with db_transaction() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO offers
                        (code, title, description, discount_percent, flat_discount_inr,
                         applicable_category_slug, min_order_amount, is_active, created_by_chat_id)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, 1, %s)
                    ON DUPLICATE KEY UPDATE
                        title = VALUES(title),
                        description = VALUES(description),
                        discount_percent = VALUES(discount_percent),
                        flat_discount_inr = VALUES(flat_discount_inr),
                        applicable_category_slug = VALUES(applicable_category_slug),
                        min_order_amount = VALUES(min_order_amount),
                        is_active = 1
                    """,
                    (
                        clean_code,
                        clean_title,
                        clean_desc,
                        discount_percent,
                        flat_discount_inr,
                        applicable_category,
                        float(min_order_amount),
                        getattr(ctx, "owner_chat_id", None),
                    ),
                )
                log_audit(
                    "owner",
                    str(getattr(ctx, "owner_chat_id", "")),
                    "OFFER_CREATED",
                    "offer",
                    clean_code,
                    {"title": clean_title},
                    "SUCCESS",
                    conn=conn,
                )
        return json.dumps({"ok": True, "code": clean_code, "title": clean_title, "is_active": True})
    except Exception:
        log.exception("create_active_offer failed")
        return json.dumps({"ok": False, "error": "Unable to save promotional offer."})


def approve_campaign_draft(campaign_id: int, owner_chat_id: int) -> dict:
    """Transition a DRAFT campaign to APPROVED (does not send yet)."""
    with db_transaction() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT * FROM email_campaigns WHERE campaign_id = %s FOR UPDATE",
                (campaign_id,),
            )
            row = cur.fetchone()
            if not row:
                return {"ok": False, "error": "Campaign not found."}
            if row["status"] != "DRAFT":
                return {"ok": False, "error": f"Campaign is already in '{row['status']}' state."}

            cur.execute(
                """
                UPDATE email_campaigns
                SET status = 'APPROVED', approved_at = NOW()
                WHERE campaign_id = %s
                """,
                (campaign_id,),
            )
            log_audit(
                "owner",
                str(owner_chat_id),
                "CAMPAIGN_APPROVED",
                "email_campaign",
                str(campaign_id),
                None,
                "SUCCESS",
                conn=conn,
            )
            return {
                "ok": True,
                "campaign_id": campaign_id,
                "status": "APPROVED",
                "title": row["title"],
                "subject": row["subject"],
                "recipient_count": row["recipient_count"],
            }


def cancel_campaign_draft(campaign_id: int, owner_chat_id: int) -> dict:
    """Cancel a DRAFT or APPROVED campaign before sending."""
    with db_transaction() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT * FROM email_campaigns WHERE campaign_id = %s FOR UPDATE",
                (campaign_id,),
            )
            row = cur.fetchone()
            if not row:
                return {"ok": False, "error": "Campaign not found."}
            if row["status"] not in ("DRAFT", "APPROVED"):
                return {"ok": False, "error": f"Cannot cancel campaign in '{row['status']}' state."}

            cur.execute(
                "UPDATE email_campaigns SET status = 'CANCELLED' WHERE campaign_id = %s",
                (campaign_id,),
            )
            log_audit(
                "owner",
                str(owner_chat_id),
                "CAMPAIGN_CANCELLED",
                "email_campaign",
                str(campaign_id),
                None,
                "SUCCESS",
                conn=conn,
            )
            return {"ok": True, "campaign_id": campaign_id, "status": "CANCELLED"}


def send_approved_campaign(campaign_id: int, owner_chat_id: int) -> dict:
    """Explicitly send an APPROVED campaign to marketing-consented customers with tracked delivery."""
    with db_transaction() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT * FROM email_campaigns WHERE campaign_id = %s FOR UPDATE",
                (campaign_id,),
            )
            campaign = cur.fetchone()
            if not campaign:
                return {"ok": False, "error": "Campaign not found."}
            if campaign["status"] != "APPROVED":
                return {
                    "ok": False,
                    "error": f"Campaign must be APPROVED before sending (current status: {campaign['status']}).",
                }
            cur.execute(
                "UPDATE email_campaigns SET status = 'SENDING' WHERE campaign_id = %s",
                (campaign_id,),
            )

    recipients = execute_query(
        """
        SELECT customer_id, name, email
        FROM customers
        WHERE role = 'customer' AND is_active = 1 AND marketing_consent = 1
        ORDER BY customer_id ASC
        """,
        fetch="all",
    )
    recipients = sorted(
        recipients,
        key=lambda r: (1 if _is_placeholder_email(r["email"]) else 0, int(r["customer_id"])),
    )
    skipped_row = execute_query(
        """
        SELECT COUNT(*) AS cnt
        FROM customers
        WHERE role = 'customer' AND is_active = 1 AND marketing_consent = 0
        """,
        fetch="one",
    )
    skipped_unconsented = int(skipped_row["cnt"]) if skipped_row else 0

    sent_count = 0
    failed_count = 0
    sent_emails: list[str] = []
    failed_emails: list[str] = []
    errors: list[str] = []

    shared_server: Optional[smtplib.SMTP_SSL] = None
    if send_email_smtp is _REAL_SEND_EMAIL_SMTP and config.GMAIL_ADDRESS and config.GMAIL_APP_PASSWORD and recipients:
        try:
            shared_server = _open_smtp_session(config.GMAIL_ADDRESS, config.GMAIL_APP_PASSWORD)
        except Exception:
            log.warning("Could not pre-open shared SMTP session for campaign %s; falling back per recipient.", campaign_id)
            shared_server = None

    try:
        for rec in recipients:
            personalized_body = f"Hello {rec['name']},\n\n{campaign['body']}\n\n— City Computers"
            res = send_and_track_notification(
                event_type="CAMPAIGN_EMAIL",
                ref_type="campaign_recipient",
                ref_id=f"{campaign_id}:{rec['customer_id']}",
                to_email=rec["email"],
                subject=campaign["subject"],
                body=personalized_body,
                actor_type="owner",
                actor_id=str(owner_chat_id),
                smtp_server=shared_server,
            )
            if res["delivered"]:
                sent_count += 1
                sent_emails.append(rec["email"])
            else:
                failed_count += 1
                failed_emails.append(rec["email"])
                errors.append(f"{rec['email']}: {res['error']}")
    finally:
        if shared_server is not None:
            try:
                shared_server.quit()
            except Exception:
                pass

    if len(recipients) == 0:
        final_status = "SENT"
    elif failed_count == 0:
        final_status = "SENT"
    elif sent_count > 0:
        final_status = "PARTIAL_FAILURE"
    else:
        final_status = "FAILED"

    err_summary = "; ".join(errors[:5]) if errors else None

    with db_transaction() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE email_campaigns
                SET status = %s,
                    recipient_count = %s,
                    sent_count = %s,
                    failed_count = %s,
                    error_summary = %s,
                    sent_at = NOW()
                WHERE campaign_id = %s
                """,
                (
                    final_status,
                    len(recipients),
                    sent_count,
                    failed_count,
                    err_summary,
                    campaign_id,
                ),
            )
            log_audit(
                "owner",
                str(owner_chat_id),
                "CAMPAIGN_SENT",
                "email_campaign",
                str(campaign_id),
                {
                    "recipient_count": len(recipients),
                    "sent_count": sent_count,
                    "failed_count": failed_count,
                    "status": final_status,
                },
                "SUCCESS" if final_status in ("SENT", "PARTIAL_FAILURE") else "FAILURE",
                conn=conn,
            )

    return {
        "ok": final_status in ("SENT", "PARTIAL_FAILURE"),
        "campaign_id": campaign_id,
        "status": final_status,
        "recipient_count": len(recipients),
        "sent_count": sent_count,
        "failed_count": failed_count,
        "sent_emails": sent_emails,
        "failed_emails": failed_emails,
        "skipped_unconsented_count": skipped_unconsented,
        "error_summary": err_summary,
    }
