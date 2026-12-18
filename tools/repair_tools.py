import json
import logging
import re
import secrets
from typing import Optional

from langchain.tools import ToolRuntime, tool

from database.connection import db_transaction, execute_query, log_audit
from tools.email_tools import retry_failed_notifications, send_repair_completion_email

log = logging.getLogger("city_computers")

REPAIR_CODE_RE = re.compile(r"^REP-[A-Z0-9]{4}-[A-Z0-9]{4}$")

REPAIR_STAGE_DESCRIPTIONS = {
    "RECEIVED": "Your device has been checked into our service desk and queued for diagnosis.",
    "DIAGNOSING": "A technician is currently inspecting the hardware/software issue.",
    "WAITING_PARTS": "Diagnosis is complete and we are awaiting replacement components.",
    "IN_REPAIR": "Your device is actively being repaired on the technician workbench.",
    "TESTING": "Repairs are complete and the device is undergoing quality & stability testing.",
    "COMPLETED": "Your repair is complete and the device is ready for store pickup.",
    "PICKED_UP": "Your device has been collected from City Computers.",
}


def generate_repair_code() -> str:
    """Generate a cryptographically random, non-sequential Repair ID."""
    part1 = secrets.token_hex(2).upper()
    part2 = secrets.token_hex(2).upper()
    return f"REP-{part1}-{part2}"


def _require_repair_reader(runtime: ToolRuntime) -> tuple[Optional[str], Optional[int], Optional[str]]:
    ctx = getattr(runtime, "context", None)
    role = getattr(ctx, "role", "public")
    cid = getattr(ctx, "customer_id", None)
    if role == "public" or (role == "customer" and cid is None):
        return None, None, json.dumps(
            {
                "ok": False,
                "auth_required": True,
                "error": "Please log in to check your repair ticket status.",
            }
        )
    return role, int(cid) if cid is not None else None, None


@tool
def validate_repair_id(repair_code: str, runtime: ToolRuntime) -> str:
    """Validate Repair ID format and verify it belongs to the authenticated customer.

    Args:
        repair_code: Repair ID in format REP-XXXX-XXXX.
    """
    role, cid, err = _require_repair_reader(runtime)
    if err:
        return err

    code = (repair_code or "").strip().upper()
    if not REPAIR_CODE_RE.match(code):
        return json.dumps(
            {
                "ok": True,
                "valid_format": False,
                "found": False,
                "error": "Repair ID must match format REP-XXXX-XXXX.",
            }
        )

    try:
        if role in ("owner", "technician"):
            row = execute_query(
                "SELECT repair_id FROM repairs WHERE repair_code = %s",
                (code,),
                fetch="one",
            )
        else:
            row = execute_query(
                "SELECT repair_id FROM repairs WHERE repair_code = %s AND customer_id = %s",
                (code, cid),
                fetch="one",
            )
        return json.dumps(
            {
                "ok": True,
                "valid_format": True,
                "found": bool(row),
                "repair_code": code,
            }
        )
    except Exception:
        log.exception("validate_repair_id failed")
        return json.dumps({"ok": False, "error": "Unable to validate repair ID right now."})


@tool
def get_repair_status(repair_code: str, runtime: ToolRuntime) -> str:
    """Retrieve repair stage, technician notes, and estimated cost for an authorized customer's repair ticket.

    Args:
        repair_code: Repair ID in format REP-XXXX-XXXX.
    """
    role, cid, err = _require_repair_reader(runtime)
    if err:
        return err

    code = (repair_code or "").strip().upper()
    if not REPAIR_CODE_RE.match(code):
        return json.dumps({"ok": False, "error": "Invalid Repair ID format. Expected REP-XXXX-XXXX."})

    try:
        if role in ("owner", "technician"):
            row = execute_query(
                """
                SELECT r.*, c.name AS customer_name
                FROM repairs r
                JOIN customers c ON r.customer_id = c.customer_id
                WHERE r.repair_code = %s
                """,
                (code,),
                fetch="one",
            )
        else:
            row = execute_query(
                """
                SELECT r.*, c.name AS customer_name
                FROM repairs r
                JOIN customers c ON r.customer_id = c.customer_id
                WHERE r.repair_code = %s AND r.customer_id = %s
                """,
                (code, cid),
                fetch="one",
            )

        if not row:
            log_audit(
                role or "customer",
                str(cid),
                "REPAIR_LOOKUP_MISS",
                "repair",
                code,
                None,
                "DENIED",
            )
            return json.dumps(
                {
                    "ok": False,
                    "error": f"No repair ticket '{code}' found for your account.",
                }
            )

        status = row["status"]
        return json.dumps(
            {
                "ok": True,
                "repair": {
                    "repair_code": row["repair_code"],
                    "device_name": row["device_name"],
                    "issue_description": row["issue_description"],
                    "status": status,
                    "stage_explanation": REPAIR_STAGE_DESCRIPTIONS.get(status, ""),
                    "technician_notes": row["technician_notes"],
                    "estimated_cost_inr": float(row["estimated_cost"]) if row["estimated_cost"] is not None else None,
                    "updated_at": row["updated_at"].isoformat() if row["updated_at"] else None,
                },
            }
        )
    except Exception:
        log.exception("get_repair_status failed")
        return json.dumps({"ok": False, "error": "Unable to retrieve repair status right now."})


def _notify_repair_completion(repair_row: dict) -> dict:
    """Send completion email via tracked outbox and update repairs.notification_status."""
    code = repair_row["repair_code"]
    email_res = send_repair_completion_email(
        to_email=repair_row["customer_email"],
        customer_name=repair_row["customer_name"],
        repair_code=code,
        device_name=repair_row["device_name"],
        technician_notes=repair_row.get("technician_notes"),
        estimated_cost=(
            float(repair_row["estimated_cost"])
            if repair_row.get("estimated_cost") is not None
            else None
        ),
    )

    with db_transaction() as conn:
        with conn.cursor() as cur:
            if email_res["delivered"]:
                cur.execute(
                    """
                    UPDATE repairs
                    SET notification_status = 'SENT',
                        completion_notified_at = COALESCE(completion_notified_at, NOW())
                    WHERE repair_id = %s
                    """,
                    (repair_row["repair_id"],),
                )
            else:
                cur.execute(
                    "UPDATE repairs SET notification_status = 'FAILED' WHERE repair_id = %s",
                    (repair_row["repair_id"],),
                )
    return email_res


def update_repair_status(
    *,
    repair_code: str,
    new_status: str,
    technician_notes: Optional[str] = None,
    estimated_cost: Optional[float] = None,
    actor_type: str = "technician",
    actor_id: str = "tech",
) -> dict:
    """Update a repair ticket status; triggers tracked completion email on transition to COMPLETED."""
    code = (repair_code or "").strip().upper()
    target_status = (new_status or "").strip().upper()
    if target_status not in REPAIR_STAGE_DESCRIPTIONS:
        return {"ok": False, "error": f"Invalid repair status '{target_status}'."}

    notes_clean = (
        technician_notes.strip()[:1000]
        if isinstance(technician_notes, str) and technician_notes.strip()
        else None
    )

    should_send_email = False
    repair_row = None

    try:
        with db_transaction() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT r.*, c.name AS customer_name, c.email AS customer_email
                    FROM repairs r
                    JOIN customers c ON r.customer_id = c.customer_id
                    WHERE r.repair_code = %s
                    FOR UPDATE
                    """,
                    (code,),
                )
                repair_row = cur.fetchone()
                if not repair_row:
                    return {"ok": False, "error": f"Repair ticket '{code}' not found."}

                previous_status = repair_row["status"]
                final_notes = notes_clean if notes_clean is not None else repair_row["technician_notes"]
                final_cost = (
                    float(estimated_cost)
                    if estimated_cost is not None
                    else repair_row["estimated_cost"]
                )

                cur.execute(
                    """
                    UPDATE repairs
                    SET status = %s,
                        technician_notes = %s,
                        estimated_cost = %s
                    WHERE repair_id = %s
                    """,
                    (target_status, final_notes, final_cost, repair_row["repair_id"]),
                )

                if target_status == "COMPLETED" and repair_row["completion_notified_at"] is None:
                    should_send_email = True
                    repair_row["technician_notes"] = final_notes
                    repair_row["estimated_cost"] = final_cost
                    cur.execute(
                        "UPDATE repairs SET notification_status = 'PENDING' WHERE repair_id = %s",
                        (repair_row["repair_id"],),
                    )

                log_audit(
                    actor_type,
                    actor_id,
                    "REPAIR_STATUS_UPDATED",
                    "repair",
                    code,
                    {"from": previous_status, "to": target_status},
                    "SUCCESS",
                    conn=conn,
                )

        email_result = None
        if should_send_email and repair_row is not None:
            email_result = _notify_repair_completion(repair_row)

        return {
            "ok": True,
            "repair_code": code,
            "status": target_status,
            "completion_email_triggered": should_send_email,
            "email_delivered": email_result["delivered"] if email_result else False,
            "email_error": email_result.get("error") if email_result else None,
        }
    except Exception:
        log.exception("update_repair_status failed for %s", code)
        return {"ok": False, "error": "Database error while updating repair status."}


def poll_completed_repairs_once() -> dict:
    """Detect repairs marked COMPLETED directly in MySQL and send tracked completion emails without duplicates."""
    claimed: list[dict] = []
    sent = 0
    failed = 0

    try:
        with db_transaction() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT r.*, c.name AS customer_name, c.email AS customer_email
                    FROM repairs r
                    JOIN customers c ON r.customer_id = c.customer_id
                    WHERE r.status = 'COMPLETED'
                      AND r.completion_notified_at IS NULL
                      AND (
                          r.notification_status IN ('NONE', 'FAILED')
                          OR (r.notification_status = 'PENDING' AND r.updated_at < DATE_SUB(NOW(), INTERVAL 60 SECOND))
                      )
                    ORDER BY r.updated_at ASC
                    LIMIT 10
                    FOR UPDATE SKIP LOCKED
                    """
                )
                rows = list(cur.fetchall())
                for row in rows:
                    cur.execute(
                        "UPDATE repairs SET notification_status = 'PENDING' WHERE repair_id = %s",
                        (row["repair_id"],),
                    )
                    claimed.append(row)
    except Exception:
        log.exception("poll_completed_repairs_once query failed")
        return {"processed": 0, "sent": 0, "failed": 0}

    for repair_row in claimed:
        try:
            res = _notify_repair_completion(repair_row)
            if res["delivered"]:
                sent += 1
            else:
                failed += 1
        except Exception:
            failed += 1
            log.exception(
                "Error notifying completion for repair %s",
                repair_row.get("repair_code"),
            )

    retry_summary = retry_failed_notifications()
    return {
        "processed": len(claimed),
        "sent": sent,
        "failed": failed,
        "retries": retry_summary,
    }
