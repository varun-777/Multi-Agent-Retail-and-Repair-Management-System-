import asyncio
import logging
import secrets
import threading
import uuid
from typing import Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

import config
from agents.supervisor import run_supervisor_turn
from database.connection import execute_query, log_audit
from security.context import (
    AgentRuntimeContext,
    append_conversation_message,
    get_conversation_messages,
    resolve_or_create_conversation,
)
from services.order_lifecycle import mark_order_collected_service, query_cancelled_orders
from tools.email_tools import (
    approve_campaign_draft,
    cancel_campaign_draft,
    send_approved_campaign,
)
from tools.order_tools import process_owner_order_decision
from tools.repair_tools import update_repair_status
from tools.telegram_tools import register_order_notifier

log = logging.getLogger("city_computers")

PRESET_REJECTION_REASONS = {
    "stock": "Insufficient stock available at this time.",
    "unavailable": "Requested product is temporarily unavailable.",
    "verify": "Order details or configuration require verification.",
}

_bot_app: Optional[Application] = None
_bot_loop: Optional[asyncio.AbstractEventLoop] = None
_bot_ready = threading.Event()
_bot_thread: Optional[threading.Thread] = None
_bot_start_lock = threading.Lock()

# Owner-only pending custom rejection reason state: chat_id -> {order_id, message_id, base_text}
_awaiting_reason_lock = threading.Lock()
_awaiting_reason: dict[int, dict] = {}


def _is_authorized_owner(chat_or_user_id: Optional[int]) -> bool:
    return bool(
        config.OWNER_CHAT_ID
        and chat_or_user_id is not None
        and int(chat_or_user_id) == config.OWNER_CHAT_ID
    )


def _format_order_message(order_payload: dict) -> str:
    lines = [
        f"New Pending Order: {order_payload['order_number']}",
        f"Customer: {order_payload['customer_name']}",
        f"Email: {order_payload['customer_email']}",
    ]
    if order_payload.get("customer_phone"):
        lines.append(f"Phone: {order_payload['customer_phone']}")
    if order_payload.get("original_booking_date"):
        lines.append(f"Booking Date: {order_payload['original_booking_date']}")
    if order_payload.get("pickup_date"):
        lines.append(f"Pickup Date: {order_payload['pickup_date']}")
    lines.append("")
    lines.append("Items:")
    for item in order_payload.get("items", []):
        lines.append(
            f"- {item['quantity']} x {item['brand']} {item['model']} ({item['product_id']}) = Rs {item['line_total']:.2f}"
        )
    lines.append(f"\nTotal: Rs {order_payload['total_amount']:.2f}")
    if order_payload.get("customer_notes"):
        lines.append(f"Notes: {order_payload['customer_notes']}")
    return "\n".join(lines)


def _append_order_update_to_thread(decision_result: dict) -> None:
    """Persist owner order decision inside the customer's conversation thread."""
    tid = decision_result.get("thread_id")
    if not tid:
        return
    row = execute_query(
        "SELECT conversation_id FROM conversations WHERE thread_id = %s",
        (tid,),
        fetch="one",
    )
    if not row:
        return

    order_num = decision_result["order_number"]
    email_delivered = bool(decision_result.get("email_delivered"))
    if decision_result["status"] == "ACCEPTED":
        items = decision_result.get("items") or []
        items_text = ", ".join(
            f"{i['quantity']} x {i['brand']} {i['model']}" for i in items
        ) or "See order details"
        pickup_str = decision_result.get("pickup_date") or "As scheduled"
        email_note = (
            "A confirmation email has been submitted to your registered email address."
            if email_delivered
            else "Note: Confirmation email submission is pending retry; your order is confirmed in our system."
        )
        msg = (
            f"Order Confirmed!\n"
            f"- Order ID: {order_num}\n"
            f"- Products: {items_text}\n"
            f"- Total Amount: Rs {decision_result['total_amount']:.2f}\n"
            f"- Pickup Date: {pickup_str}\n"
            f"- Status: ACCEPTED\n\n"
            f"If you are unable to collect your order on the selected pickup date, please change your pickup date "
            f"through this chat before the scheduled date. If the order is not collected, it will be automatically "
            f"cancelled 24 hours after the scheduled pickup date.\n\n"
            f"{email_note}"
        )
    else:
        reason = decision_result.get("rejection_reason") or "Not specified"
        email_note = (
            "An update email has been submitted to your registered email address."
            if email_delivered
            else "Note: Email notification is pending retry."
        )
        msg = (
            f"Order {order_num} was REJECTED by the store owner. "
            f"Reason: {reason}. {email_note}"
        )

    append_conversation_message(
        row["conversation_id"],
        "assistant",
        msg,
        metadata={
            "event": "owner_order_decision",
            "order_number": order_num,
            "status": decision_result["status"],
            "rejection_reason": decision_result.get("rejection_reason"),
        },
    )


def send_order_notification_sync(order_payload: dict) -> Optional[int]:
    """Thread-safe bridge invoked by tools/telegram_tools.py when a customer creates an order."""
    if not _bot_ready.wait(timeout=10) or _bot_app is None or _bot_loop is None:
        raise RuntimeError("Owner Telegram bot is not ready.")

    oid = order_payload["order_id"]
    buttons = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("Accept Order", callback_data=f"ord_accept|{oid}"),
                InlineKeyboardButton("Reject Order", callback_data=f"ord_reject|{oid}"),
            ]
        ]
    )
    text = _format_order_message(order_payload)
    future = asyncio.run_coroutine_threadsafe(
        _bot_app.bot.send_message(
            chat_id=config.OWNER_CHAT_ID,
            text=text,
            reply_markup=buttons,
        ),
        _bot_loop,
    )
    sent_msg = future.result(timeout=15)
    return sent_msg.message_id


def is_bot_ready() -> bool:
    return _bot_ready.is_set() and _bot_app is not None and _bot_loop is not None


async def _start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id if update.effective_chat else None
    if not _is_authorized_owner(chat_id):
        log_audit("public", str(chat_id), "TELEGRAM_UNAUTHORIZED_START", "telegram", None, None, "DENIED")
        return

    if update.message:
        await update.message.reply_text(
            "City Computers Owner Bot is active.\n\n"
            "Available workflows:\n"
            "- Receive & Accept/Reject customer orders\n"
            "- Ask natural-language analytics (e.g. 'What are today's sales?', 'Which products have low stock?')\n"
            "- Draft & send promotional offers (e.g. 'Create an offer: 10% off printers')\n"
            "- Request cancelled orders or PDF business reports via natural language\n"
            "- Commands: /pending, /lowstock, /cancelled [today|week|<ORDER_ID>], /collect <ORDER_ID>, /complete_repair <REPAIR_CODE> [notes]"
        )


async def _pending_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id if update.effective_chat else None
    if not _is_authorized_owner(chat_id):
        return

    rows = await asyncio.to_thread(
        execute_query,
        """
        SELECT o.order_id, o.order_number, o.total_amount, o.customer_notes,
               o.original_booking_date, o.pickup_date,
               c.name AS customer_name, c.email AS customer_email, c.phone AS customer_phone
        FROM orders o
        JOIN customers c ON o.customer_id = c.customer_id
        WHERE o.status = 'PENDING'
        ORDER BY o.created_at ASC
        LIMIT 10
        """,
        None,
        fetch="all",
    )
    if not rows:
        await update.message.reply_text("There are currently no pending orders.")
        return

    for r in rows:
        items = await asyncio.to_thread(
            execute_query,
            """
            SELECT oi.product_id, oi.quantity, oi.unit_price, oi.line_total, p.brand, p.model
            FROM order_items oi
            JOIN products p ON oi.product_id = p.product_id
            WHERE oi.order_id = %s
            """,
            (r["order_id"],),
            fetch="all",
        )
        payload = {
            "order_id": r["order_id"],
            "order_number": r["order_number"],
            "total_amount": float(r["total_amount"]),
            "customer_notes": r["customer_notes"],
            "original_booking_date": r["original_booking_date"].isoformat() if r.get("original_booking_date") else None,
            "pickup_date": r["pickup_date"].isoformat() if r.get("pickup_date") else None,
            "customer_name": r["customer_name"],
            "customer_email": r["customer_email"],
            "customer_phone": r["customer_phone"],
            "items": [
                {
                    "product_id": i["product_id"],
                    "brand": i["brand"],
                    "model": i["model"],
                    "quantity": int(i["quantity"]),
                    "line_total": float(i["line_total"]),
                }
                for i in items
            ],
        }
        buttons = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("Accept Order", callback_data=f"ord_accept|{r['order_id']}"),
                    InlineKeyboardButton("Reject Order", callback_data=f"ord_reject|{r['order_id']}"),
                ]
            ]
        )
        await update.message.reply_text(_format_order_message(payload), reply_markup=buttons)


async def _lowstock_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id if update.effective_chat else None
    if not _is_authorized_owner(chat_id):
        return
    await _run_owner_supervisor_prompt(update, "Which products currently have low stock?")


async def _complete_repair_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id if update.effective_chat else None
    if not _is_authorized_owner(chat_id) or not update.message:
        return

    args = context.args or []
    if not args:
        await update.message.reply_text("Usage: /complete_repair <REPAIR_CODE> [optional notes]")
        return

    repair_code = args[0].strip().upper()
    notes = " ".join(args[1:]).strip() if len(args) > 1 else None
    res = await asyncio.to_thread(
        update_repair_status,
        repair_code=repair_code,
        new_status="COMPLETED",
        technician_notes=notes,
        actor_type="owner",
        actor_id=str(chat_id),
    )
    if not res["ok"]:
        await update.message.reply_text(f"Error: {res['error']}")
        return

    email_note = (
        "Customer notified via email."
        if res["email_delivered"]
        else f"Email not sent ({res.get('email_error') or 'already notified'})."
    )
    await update.message.reply_text(
        f"Repair {res['repair_code']} marked COMPLETED.\n{email_note}"
    )


async def _cancelled_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id if update.effective_chat else None
    if not _is_authorized_owner(chat_id) or not update.message:
        return

    args = context.args or []
    arg = args[0].strip() if args else "all"
    lowered = arg.lower()
    if lowered in ("today", "daily"):
        res = await asyncio.to_thread(query_cancelled_orders, filter_mode="today")
    elif lowered in ("week", "weekly"):
        res = await asyncio.to_thread(query_cancelled_orders, filter_mode="weekly")
    elif lowered == "all":
        res = await asyncio.to_thread(query_cancelled_orders, filter_mode="all")
    else:
        res = await asyncio.to_thread(query_cancelled_orders, order_number=arg)

    orders = res.get("cancelled_orders") or []
    if not orders:
        await update.message.reply_text(f"No cancelled orders found ({res.get('filter_applied')}).")
        return

    lines = [f"Cancelled Orders ({res['filter_applied']} — {len(orders)} found):"]
    for o in orders[:10]:
        lines.append(
            f"\n- Order ID: {o['order_number']}\n"
            f"  Customer: {o['customer_name']} ({o['phone']})\n"
            f"  Products: {o['products']} (Qty: {o['quantity']})\n"
            f"  Total: Rs {o['total_amount_inr']:.2f}\n"
            f"  Booking Date: {o['booking_date']} | Pickup Date: {o['pickup_date']}\n"
            f"  Type: {o['cancellation_type']} | Cancelled At: {o['cancelled_at']}\n"
            f"  Reason: {o['cancellation_reason']}"
        )
    await update.message.reply_text("\n".join(lines)[:4000])


async def _collect_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id if update.effective_chat else None
    if not _is_authorized_owner(chat_id) or not update.message:
        return

    args = context.args or []
    if not args:
        await update.message.reply_text("Usage: /collect <ORDER_NUMBER>")
        return

    res = await asyncio.to_thread(
        mark_order_collected_service,
        order_number=args[0].strip().upper(),
        actor_type="owner",
        actor_id=str(chat_id),
    )
    if res.get("ok"):
        await update.message.reply_text(f"Order {res['order_number']} marked as COLLECTED at {res['collected_at']}.")
    else:
        await update.message.reply_text(f"Cannot mark collected: {res.get('error')}")


async def _run_owner_supervisor_prompt(update: Update, text: str) -> None:
    chat_id = update.effective_chat.id
    conv_id, tid = await asyncio.to_thread(
        resolve_or_create_conversation,
        role="owner",
        customer_id=None,
        requested_thread_id=f"tg-owner-{chat_id}",
        channel="telegram",
    )
    history = await asyncio.to_thread(get_conversation_messages, conv_id, 10)
    await asyncio.to_thread(append_conversation_message, conv_id, "user", text)

    ctx = AgentRuntimeContext(
        role="owner",
        thread_id=tid,
        channel="telegram",
        owner_chat_id=chat_id,
        request_nonce=secrets.token_hex(8),
    )
    try:
        outcome = await asyncio.to_thread(
            run_supervisor_turn,
            user_message=text,
            history=history,
            context=ctx,
        )
        reply = outcome["reply"]
        await asyncio.to_thread(append_conversation_message, conv_id, "assistant", reply)

        drafts = outcome.get("draft_campaigns") or []
        if drafts:
            draft = drafts[-1]
            cid = draft["campaign_id"]
            rec_emails = draft.get("recipient_emails") or []
            rec_list = ", ".join(rec_emails) if rec_emails else "None"
            skipped_cnt = draft.get("skipped_unconsented_count", 0)
            preview = (
                f"{reply}\n\n"
                f"--- Campaign Draft #{cid} ---\n"
                f"Title: {draft['title']}\n"
                f"Subject: {draft['subject']}\n"
                f"Consented Recipients ({draft['consented_recipient_count']}): {rec_list}\n"
                f"Skipped (not opted in): {skipped_cnt}\n\n"
                f"{draft['body']}"
            )
            markup = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton("Approve Draft", callback_data=f"cmp_approve|{cid}"),
                        InlineKeyboardButton("Cancel", callback_data=f"cmp_cancel|{cid}"),
                    ]
                ]
            )
            await update.message.reply_text(preview[:4000], reply_markup=markup)
        else:
            await update.message.reply_text(reply[:4000])
    except Exception:
        log.exception("Owner Telegram supervisor error")
        await update.message.reply_text("Sorry, an internal error occurred while processing that request.")


async def _on_owner_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id if update.effective_chat else None
    if not _is_authorized_owner(chat_id):
        log_audit("public", str(chat_id), "TELEGRAM_UNAUTHORIZED_MSG", "telegram", None, None, "DENIED")
        return

    if not update.message or not update.message.text:
        return
    text = update.message.text.strip()
    if not text:
        return

    # Check if owner is replying with a custom rejection reason
    pending_custom = None
    with _awaiting_reason_lock:
        if chat_id in _awaiting_reason:
            pending_custom = _awaiting_reason.pop(chat_id)

    if pending_custom is not None:
        oid = pending_custom["order_id"]
        res = await asyncio.to_thread(
            process_owner_order_decision,
            order_id=oid,
            decision="REJECTED",
            owner_chat_id=chat_id,
            rejection_reason=text,
        )
        if res.get("ok"):
            await asyncio.to_thread(_append_order_update_to_thread, res)
            email_note = (
                "Customer notified via email."
                if res.get("email_delivered")
                else f"Email note: {res.get('email_error') or 'not sent'}."
            )
            await update.message.reply_text(
                f"Order {res['order_number']} REJECTED.\nReason: {res['rejection_reason']}\n{email_note}"
            )
            try:
                await context.bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=pending_custom["message_id"],
                    text=pending_custom["base_text"] + f"\n\nStatus: REJECTED\nReason: {res['rejection_reason']}",
                )
            except BadRequest:
                pass
        else:
            await update.message.reply_text(f"Could not reject order: {res.get('error')}")
        return

    await _run_owner_supervisor_prompt(update, text)


async def _on_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query:
        return

    uid = query.from_user.id if query.from_user else None
    if not _is_authorized_owner(uid):
        await query.answer("Unauthorized.", show_alert=True)
        log_audit("public", str(uid), "TELEGRAM_UNAUTHORIZED_BTN", "telegram", None, {"data": query.data}, "DENIED")
        return

    data = query.data or ""
    parts = data.split("|")
    action = parts[0]
    base_text = query.message.text if query.message and query.message.text else "City Computers Action"

    # ---------------- ORDER ACCEPT ----------------
    if action == "ord_accept" and len(parts) == 2:
        order_id = int(parts[1])
        await query.answer("Accepting order...")
        res = await asyncio.to_thread(
            process_owner_order_decision,
            order_id=order_id,
            decision="ACCEPTED",
            owner_chat_id=uid,
        )
        if res.get("ok"):
            await asyncio.to_thread(_append_order_update_to_thread, res)
            email_note = (
                "Customer emailed."
                if res.get("email_delivered")
                else f"Email failed: {res.get('email_error')}"
            )
            try:
                await query.edit_message_text(
                    base_text + f"\n\nStatus: ACCEPTED\n{email_note}"
                )
            except BadRequest:
                pass
        elif res.get("already_handled"):
            try:
                await query.edit_message_text(
                    base_text + f"\n\nStatus: Already {res.get('current_status')}"
                )
            except BadRequest:
                pass
        else:
            await query.message.reply_text(f"Cannot accept order: {res.get('error')}")
        return

    # ---------------- ORDER REJECT PROMPT ----------------
    if action == "ord_reject" and len(parts) == 2:
        order_id = int(parts[1])
        await query.answer("Select or type a rejection reason.")
        reason_kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("Insufficient Stock", callback_data=f"ord_reason|{order_id}|stock"),
                    InlineKeyboardButton("Product Unavailable", callback_data=f"ord_reason|{order_id}|unavailable"),
                ],
                [
                    InlineKeyboardButton("Verify Specs/Pricing", callback_data=f"ord_reason|{order_id}|verify"),
                    InlineKeyboardButton("Type Custom Reason", callback_data=f"ord_reason|{order_id}|custom"),
                ],
                [
                    InlineKeyboardButton("Back", callback_data=f"ord_reason|{order_id}|cancel"),
                ],
            ]
        )
        try:
            await query.edit_message_text(
                base_text + "\n\nChoose a rejection reason:",
                reply_markup=reason_kb,
            )
        except BadRequest:
            pass
        return

    # ---------------- ORDER REJECT REASON SELECTED ----------------
    if action == "ord_reason" and len(parts) == 3:
        order_id = int(parts[1])
        choice = parts[2]
        clean_base = base_text.split("\n\nChoose a rejection reason:")[0]

        if choice == "cancel":
            await query.answer("Cancelled.")
            restore_kb = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton("Accept Order", callback_data=f"ord_accept|{order_id}"),
                        InlineKeyboardButton("Reject Order", callback_data=f"ord_reject|{order_id}"),
                    ]
                ]
            )
            try:
                await query.edit_message_text(clean_base, reply_markup=restore_kb)
            except BadRequest:
                pass
            return

        if choice == "custom":
            await query.answer("Reply with your rejection reason.")
            with _awaiting_reason_lock:
                _awaiting_reason[uid] = {
                    "order_id": order_id,
                    "message_id": query.message.message_id,
                    "base_text": clean_base,
                }
            await query.message.reply_text(
                "Please type and send the rejection reason for this order:"
            )
            return

        reason_text = PRESET_REJECTION_REASONS.get(choice, "Order declined by store owner.")
        await query.answer("Rejecting order...")
        res = await asyncio.to_thread(
            process_owner_order_decision,
            order_id=order_id,
            decision="REJECTED",
            owner_chat_id=uid,
            rejection_reason=reason_text,
        )
        if res.get("ok"):
            await asyncio.to_thread(_append_order_update_to_thread, res)
            email_note = (
                "Customer emailed."
                if res.get("email_delivered")
                else f"Email note: {res.get('email_error')}"
            )
            try:
                await query.edit_message_text(
                    clean_base + f"\n\nStatus: REJECTED\nReason: {reason_text}\n{email_note}"
                )
            except BadRequest:
                pass
        else:
            await query.message.reply_text(f"Reject failed: {res.get('error')}")
        return

    # ---------------- CAMPAIGN APPROVE / SEND / CANCEL ----------------
    if action == "cmp_approve" and len(parts) == 2:
        cid = int(parts[1])
        res = await asyncio.to_thread(approve_campaign_draft, cid, uid)
        if not res.get("ok"):
            await query.answer(res.get("error", "Cannot approve."), show_alert=True)
            return
        await query.answer("Draft approved. Press Send to deliver.")
        send_kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        f"Confirm & Send ({res['recipient_count']} customers)",
                        callback_data=f"cmp_send|{cid}",
                    )
                ],
                [InlineKeyboardButton("Cancel", callback_data=f"cmp_cancel|{cid}")],
            ]
        )
        try:
            await query.edit_message_text(
                base_text + "\n\nStatus: APPROVED — Ready to Send",
                reply_markup=send_kb,
            )
        except BadRequest:
            pass
        return

    if action == "cmp_send" and len(parts) == 2:
        cid = int(parts[1])
        await query.answer("Sending campaign emails...")
        res = await asyncio.to_thread(send_approved_campaign, cid, uid)
        if res.get("ok"):
            sent_list = ", ".join(res.get("sent_emails") or []) or "None"
            failed_list = ", ".join(res.get("failed_emails") or [])
            skipped_cnt = res.get("skipped_unconsented_count", 0)
            summary = (
                f"\n\nStatus: {res['status']}\n"
                f"Recipients: {res['recipient_count']} | Sent: {res['sent_count']} | Failed: {res['failed_count']} | Skipped (no opt-in): {skipped_cnt}\n"
                f"Sent to: {sent_list}"
            )
            if failed_list:
                summary += f"\nFailed recipients: {failed_list}"
            if res.get("error_summary"):
                summary += f"\nDetails: {res['error_summary']}"
            try:
                await query.edit_message_text(base_text + summary)
            except BadRequest:
                pass
        else:
            await query.message.reply_text(f"Campaign send error: {res.get('error')}")
        return

    if action == "cmp_cancel" and len(parts) == 2:
        cid = int(parts[1])
        res = await asyncio.to_thread(cancel_campaign_draft, cid, uid)
        await query.answer("Cancelled.")
        try:
            await query.edit_message_text(
                base_text + ("\n\nStatus: CANCELLED" if res.get("ok") else f"\n\n{res.get('error')}")
            )
        except BadRequest:
            pass
        return

    await query.answer("Unknown action.")


async def _on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    log.error("Telegram bot error: %s", context.error)


def _run_polling_thread() -> None:
    global _bot_app, _bot_loop
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    async def post_init(application: Application) -> None:
        global _bot_loop
        _bot_loop = asyncio.get_running_loop()
        register_order_notifier(send_order_notification_sync)
        _bot_ready.set()
        log.info("City Computers Owner Telegram Bot connected and polling.")

    try:
        application = (
            Application.builder()
            .token(config.TELEGRAM_BOT_TOKEN)
            .post_init(post_init)
            .build()
        )
        _bot_app = application

        application.add_handler(CommandHandler("start", _start_command))
        application.add_handler(CommandHandler("pending", _pending_command))
        application.add_handler(CommandHandler("lowstock", _lowstock_command))
        application.add_handler(CommandHandler("cancelled", _cancelled_command))
        application.add_handler(CommandHandler("collect", _collect_command))
        application.add_handler(CommandHandler("complete_repair", _complete_repair_command))
        application.add_handler(CallbackQueryHandler(_on_button))
        application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, _on_owner_message))
        application.add_error_handler(_on_error)

        application.run_polling(
            allowed_updates=Update.ALL_TYPES,
            stop_signals=None,
            bootstrap_retries=-1,
            close_loop=True,
        )
    except Exception:
        log.exception("Owner Telegram bot stopped unexpectedly")
    finally:
        _bot_ready.clear()


def start_owner_bot() -> None:
    """Start the owner-only Telegram bot in a daemon thread if credentials exist."""
    global _bot_thread
    if not config.TELEGRAM_BOT_TOKEN or not config.OWNER_CHAT_ID:
        log.warning("Telegram bot credentials missing; owner Telegram bot not started.")
        return

    with _bot_start_lock:
        if _bot_thread is not None and _bot_thread.is_alive():
            return
        _bot_thread = threading.Thread(
            target=_run_polling_thread,
            name="city-computers-owner-bot",
            daemon=True,
        )
        _bot_thread.start()
