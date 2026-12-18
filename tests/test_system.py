import asyncio
import json
import os
import secrets
import sys
import threading
import unittest
from datetime import datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient
from pymysql.err import OperationalError

import app as fastapi_app
import config
import owner_bot
from database.connection import db_transaction, execute_query
from database.seed import initialize_database
from security.auth import create_access_token, decode_access_token
from security.context import AgentRuntimeContext
from services.order_lifecycle import (
    change_pickup_date_service,
    mark_order_collected_service,
    process_expired_pickup_orders,
)
from services.pdf_report_service import generate_business_report_pdf
from services.reporting_service import build_report_package
from tools.analytics_tools import (
    generate_and_email_business_report,
    get_daily_sales,
    get_frequently_ordered_products,
    get_low_stock_summary,
    get_monthly_sales,
    get_weekly_sales,
)
from tools.customer_tools import get_business_info, search_shop_faqs
from tools.email_tools import (
    approve_campaign_draft,
    create_active_offer,
    draft_promotional_campaign,
    retry_failed_notifications,
    send_approved_campaign,
)
from tools.inventory_tools import (
    check_inventory,
    get_exact_inventory_levels,
    get_low_stock_products,
)
from tools.order_tools import (
    add_quantity_to_pending_order,
    cancel_customer_order,
    change_order_pickup_date,
    create_owner_booking,
    create_pending_order,
    get_cancelled_orders,
    get_customer_orders_for_product,
    get_order_details,
    list_customer_orders,
    mark_order_collected,
    process_owner_order_decision,
)
from tools.product_tools import (
    check_product_compatibility,
    compare_products,
    filter_products_by_budget,
    get_active_offers,
    get_product_specs,
    list_product_categories,
    search_products,
)
from tools.repair_tools import (
    get_repair_status,
    poll_completed_repairs_once,
    validate_repair_id,
)


def _rt(context: AgentRuntimeContext) -> SimpleNamespace:
    return SimpleNamespace(context=context)


class CityComputersSystemTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        initialize_database()
        cls.aarav = execute_query(
            "SELECT * FROM customers WHERE email = %s",
            ("aarav@example.com",),
            fetch="one",
        )
        cls.meera = execute_query(
            "SELECT * FROM customers WHERE email = %s",
            ("meera@example.com",),
            fetch="one",
        )
        cls.tech = execute_query(
            "SELECT * FROM customers WHERE email = %s",
            ("tech@citycomputers.local",),
            fetch="one",
        )
        cls.public_ctx = AgentRuntimeContext(
            role="public",
            thread_id="pub-test",
            request_nonce="nonce-pub",
        )
        cls.aarav_ctx = AgentRuntimeContext(
            role="customer",
            thread_id="cust-aarav-test",
            customer_id=cls.aarav["customer_id"],
            customer_name=cls.aarav["name"],
            customer_email=cls.aarav["email"],
            request_nonce="nonce-aarav-1",
        )
        cls.meera_ctx = AgentRuntimeContext(
            role="customer",
            thread_id="cust-meera-test",
            customer_id=cls.meera["customer_id"],
            customer_name=cls.meera["name"],
            customer_email=cls.meera["email"],
            request_nonce="nonce-meera-1",
        )
        cls.owner_ctx = AgentRuntimeContext(
            role="owner",
            thread_id="owner-test",
            channel="telegram",
            owner_chat_id=config.OWNER_CHAT_ID or 123456,
            request_nonce="nonce-owner-1",
        )

    def setUp(self):
        rows = execute_query("SELECT product_id, stock_qty FROM inventory", fetch="all")
        self._stock_snapshot = {r["product_id"]: int(r["stock_qty"]) for r in rows}

    def tearDown(self):
        with db_transaction() as conn:
            with conn.cursor() as cur:
                for pid, qty in self._stock_snapshot.items():
                    cur.execute(
                        "UPDATE inventory SET stock_qty = %s WHERE product_id = %s",
                        (qty, pid),
                    )
                cur.execute(
                    "DELETE FROM repairs WHERE repair_code = 'REP-TEST-9901'"
                )
                cur.execute(
                    "DELETE FROM email_notifications WHERE ref_type = 'repair' AND ref_id = 'REP-TEST-9901'"
                )
                cur.execute("DELETE FROM offers WHERE code = 'TESTPRINT10'")

    # --- Customer Scope, Catalogue Tiers & Disclosure Tests (1-8) ---

    def test_01_categories_only_and_public_faqs(self):
        cat_res = json.loads(list_product_categories.func(runtime=_rt(self.public_ctx)))
        self.assertTrue(cat_res["ok"])
        names = [c["category"] for c in cat_res["categories"]]
        self.assertEqual(names, ["Laptops", "Computer accessories", "Printers", "CCTV cameras"])

        faq_res = json.loads(search_shop_faqs.func(query="shop hours", runtime=_rt(self.public_ctx)))
        self.assertTrue(faq_res["ok"])
        info_res = json.loads(get_business_info.func(runtime=_rt(self.public_ctx), topic="hours"))
        self.assertTrue(info_res["ok"])

        with (
            patch("app.run_supervisor_turn", return_value={"reply": "We are open 10 AM - 8:30 PM Mon-Sat.", "pending_orders": []}),
            patch("owner_bot.start_owner_bot"),
            patch("app.poll_completed_repairs_once", return_value={"processed": 0}),
        ):
            with TestClient(fastapi_app.app) as client:
                r = client.post("/api/chat", json={"message": "What products do you sell?"})
                self.assertEqual(r.status_code, 200)
                self.assertEqual(r.json()["role"], "public")

    def test_02_03_category_summary_vs_single_product_and_no_id_stock_leak(self):
        # Category summary: names & prices only, no specs dump, no product_id, no stock_qty
        cat_list = json.loads(
            search_products.func(runtime=_rt(self.aarav_ctx), query="", category="laptops", detail_level="summary")
        )
        self.assertTrue(cat_list["ok"])
        self.assertEqual(len(cat_list["products"]), 4)
        for p in cat_list["products"]:
            self.assertNotIn("product_id", p)
            self.assertNotIn("sku", p)
            self.assertNotIn("available_stock", p)
            self.assertNotIn("stock_qty", p)
            self.assertNotIn("specifications", p)
            self.assertIn("price_inr", p)

        # Single product detail: full specs, still no product_id or stock_qty
        single = json.loads(get_product_specs.func(product_name="NovaPC ProWork 14", runtime=_rt(self.aarav_ctx)))
        self.assertTrue(single["ok"])
        prod = single["product"]
        self.assertEqual(prod["model"], "ProWork 14 (Demo)")
        self.assertIn("specifications", prod)
        self.assertNotIn("product_id", prod)
        self.assertNotIn("stock_qty", prod)
        self.assertNotIn("available_stock", prod)

    def test_04_budget_recommendations_and_active_offers(self):
        bud = json.loads(
            filter_products_by_budget.func(
                category="laptops", max_price=60000, runtime=_rt(self.aarav_ctx), detail_level="summary"
            )
        )
        self.assertTrue(bud["ok"])
        models = [p["model"] for p in bud["products"]]
        self.assertEqual(models, ["ProWork 14 (Demo)", "BookLite 15 (Demo)"])
        for p in bud["products"]:
            self.assertNotIn("product_id", p)
            self.assertNotIn("stock_qty", p)

        # No active offer initially -> clean message
        no_disc = json.loads(get_active_offers.func(runtime=_rt(self.aarav_ctx), product_name="NovaPC ProWork 14"))
        self.assertFalse(no_disc["has_offers"])
        self.assertIn("No applicable discount", no_disc["message"])

        # Owner creates active offer -> customer sees it for matching category only
        offer_res = json.loads(
            create_active_offer.func(
                code="TESTPRINT10",
                title="10% Off Printers",
                description="10% discount on all printers",
                runtime=_rt(self.owner_ctx),
                discount_percent=10.0,
                applicable_category="printers",
            )
        )
        self.assertTrue(offer_res["ok"])
        yes_disc = json.loads(get_active_offers.func(runtime=_rt(self.aarav_ctx), product_name="MonoLaser M110w"))
        self.assertTrue(yes_disc["has_offers"])
        self.assertEqual(yes_disc["offers"][0]["code"], "TESTPRINT10")

    def test_05_06_07_availability_boolean_only_and_quantity_refusal(self):
        # Unauthenticated blocked
        pub_inv = json.loads(check_inventory.func(product_name="SafeVision HomeDome Wi-Fi 2MP", runtime=_rt(self.public_ctx)))
        self.assertFalse(pub_inv["ok"])
        self.assertTrue(pub_inv["auth_required"])

        # Authenticated customer gets ONLY product_name + available boolean
        cust_inv = json.loads(check_inventory.func(product_name="SafeVision HomeDome Wi-Fi 2MP", runtime=_rt(self.aarav_ctx)))
        self.assertTrue(cust_inv["ok"])
        match = cust_inv["matches"][0]
        self.assertEqual(set(match.keys()), {"product_name", "available"})
        self.assertIsInstance(match["available"], bool)

        # Customer attempting exact inventory tool is explicitly refused
        exact_refused = json.loads(get_exact_inventory_levels.func(runtime=_rt(self.aarav_ctx)))
        self.assertFalse(exact_refused["ok"])
        self.assertIn("cannot disclose exact stock quantities", exact_refused["error"])

    def test_05b_comparisons_and_compatibility_without_id_leak(self):
        cmp_res = json.loads(
            compare_products.func(
                product_names=["PrintJet MonoLaser M110w", "OptiPage InkTank Smart 420"],
                runtime=_rt(self.aarav_ctx),
            )
        )
        self.assertTrue(cmp_res["ok"])
        self.assertEqual(len(cmp_res["products"]), 2)
        for p in cmp_res["products"]:
            self.assertNotIn("product_id", p)

        compat = json.loads(
            check_product_compatibility.func(
                primary_product="NovaPC ProWork 14",
                accessory_or_peripheral="PortLink OmniDock 7-in-1",
                runtime=_rt(self.aarav_ctx),
            )
        )
        self.assertTrue(compat["ok"])
        self.assertTrue(compat["compatible"])

    def test_08_09_10_auth_persistence_and_conversation_isolation(self):
        tok_a = create_access_token(self.aarav["customer_id"], "customer", self.aarav["name"])
        tok_b = create_access_token(self.meera["customer_id"], "customer", self.meera["name"])
        decoded = decode_access_token(tok_a)
        self.assertIsNotNone(decoded)
        self.assertEqual(decoded["customer_id"], self.aarav["customer_id"])

        with (
            patch("app.run_supervisor_turn", return_value={"reply": "Verified.", "pending_orders": []}),
            patch("owner_bot.start_owner_bot"),
            patch("app.poll_completed_repairs_once", return_value={"processed": 0}),
        ):
            with TestClient(fastapi_app.app) as client:
                c_a = client.post("/api/conversations", headers={"Authorization": f"Bearer {tok_a}"})
                tid_a = c_a.json()["thread_id"]
                client.post("/api/chat", json={"message": "Check stock", "thread_id": tid_a}, headers={"Authorization": f"Bearer {tok_a}"})

                # Customer B and public cannot read Customer A's thread
                self.assertEqual(
                    client.get(f"/api/conversations/{tid_a}", headers={"Authorization": f"Bearer {tok_b}"}).status_code,
                    404,
                )
                self.assertEqual(client.get(f"/api/conversations/{tid_a}").status_code, 404)

    # --- Order Lifecycle Scenarios (11-15) ---

    def test_11_12_13_14_accepted_reorder_pending_add_qty_accept_reject_and_truthful_email(self):
        # Cleanup any leftover pending orders for test isolation on Aarav + CAM-001
        with db_transaction() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE orders SET status = 'CANCELLED' WHERE customer_id = %s AND status = 'PENDING'",
                    (self.aarav["customer_id"],),
                )

        # 1) Create first camera order with valid pickup date
        valid_pickup = (config.get_local_today() + timedelta(days=2)).isoformat()
        ctx1 = self.aarav_ctx.model_copy(update={"request_nonce": secrets.token_hex(8)})
        with patch("tools.order_tools.send_order_approval_notification", return_value={"ok": True, "telegram_message_id": 101}):
            r1 = json.loads(
                create_pending_order.func(
                    items=[{"product_name": "SafeVision HomeDome Wi-Fi 2MP", "quantity": 1}],
                    pickup_date=valid_pickup,
                    runtime=_rt(ctx1),
                )
            )
            self.assertTrue(r1["ok"])
            self.assertEqual(r1["status"], "PENDING")
            self.assertEqual(r1["pickup_date"], valid_pickup)
            self.assertNotIn("product_id", json.dumps(r1))
            oid1 = r1["order_id"]

        # Owner ACCEPTS order 1
        with patch("tools.email_tools.send_email_smtp", return_value={"ok": True, "delivered": True, "error": None}):
            acc = process_owner_order_decision(
                order_id=oid1,
                decision="ACCEPTED",
                owner_chat_id=config.OWNER_CHAT_ID or 1,
            )
            self.assertTrue(acc["ok"])
            self.assertTrue(acc["email_delivered"])
            self.assertEqual(acc["pickup_date"], valid_pickup)

        # 2) Scenario A (test 11): Customer orders ANOTHER unit of the SAME camera after ACCEPTED!
        ctx2 = self.aarav_ctx.model_copy(update={"request_nonce": secrets.token_hex(8)})
        hist = json.loads(
            get_customer_orders_for_product.func(
                product_name="SafeVision HomeDome Wi-Fi 2MP",
                runtime=_rt(ctx2),
            )
        )
        self.assertFalse(hist["has_pending_order"])

        with patch("tools.order_tools.send_order_approval_notification", return_value={"ok": True, "telegram_message_id": 102}):
            r2 = json.loads(
                create_pending_order.func(
                    items=[{"product_name": "SafeVision HomeDome Wi-Fi 2MP", "quantity": 1}],
                    pickup_date=valid_pickup,
                    runtime=_rt(ctx2),
                )
            )
            self.assertTrue(r2["ok"])
            self.assertEqual(r2["status"], "PENDING")
            self.assertNotEqual(r2["order_id"], oid1)
            onum2 = r2["order_number"]
            oid2 = r2["order_id"]

        # 3) Scenario B (test 12): Customer tries to order same camera again while order 2 is STILL PENDING
        ctx3 = self.aarav_ctx.model_copy(update={"request_nonce": secrets.token_hex(8)})
        blocked_dup = json.loads(
            create_pending_order.func(
                items=[{"product_name": "SafeVision HomeDome Wi-Fi 2MP", "quantity": 1}],
                pickup_date=valid_pickup,
                runtime=_rt(ctx3),
            )
        )
        self.assertFalse(blocked_dup["ok"])
        self.assertEqual(blocked_dup["existing_pending_order"]["order_number"], onum2)

        # Customer chooses to add quantity to existing PENDING order
        with patch("tools.order_tools.send_order_approval_notification", return_value={"ok": True, "telegram_message_id": 103}):
            added = json.loads(
                add_quantity_to_pending_order.func(
                    order_number=onum2,
                    product_name="SafeVision HomeDome Wi-Fi 2MP",
                    additional_quantity=1,
                    runtime=_rt(ctx3),
                )
            )
            self.assertTrue(added["ok"])
            self.assertEqual(added["new_quantity"], 2)

        # 4) Owner REJECTS order 2 with reason + truthful SMTP failure handling
        with patch("tools.email_tools.send_email_smtp", return_value={"ok": False, "delivered": False, "error": "SMTP timeout"}):
            rej = process_owner_order_decision(
                order_id=oid2,
                decision="REJECTED",
                owner_chat_id=config.OWNER_CHAT_ID or 1,
                rejection_reason="Temporarily out of stock for bulk order.",
            )
            self.assertTrue(rej["ok"])
            self.assertFalse(rej["email_delivered"])
            self.assertEqual(rej["rejection_reason"], "Temporarily out of stock for bulk order.")

        # Verify _append_order_update_to_thread does NOT falsely say email was sent when email_delivered=False
        with patch("owner_bot.append_conversation_message") as mock_append, patch(
            "owner_bot.execute_query", return_value={"conversation_id": 1}
        ):
            owner_bot._append_order_update_to_thread({**rej, "thread_id": "dummy-tid"})
            msg_text = mock_append.call_args.args[2]
            self.assertNotIn("has been submitted", msg_text)
            self.assertIn("pending retry", msg_text)

    def test_15_concurrent_orders_prevent_overselling(self):
        with db_transaction() as conn:
            with conn.cursor() as cur:
                cur.execute("UPDATE inventory SET stock_qty = 1 WHERE product_id = 'LAP-004'")
                cur.execute(
                    "UPDATE orders SET status = 'CANCELLED' WHERE customer_id IN (%s, %s) AND status = 'PENDING'",
                    (self.aarav["customer_id"], self.meera["customer_id"]),
                )

        c_a = self.aarav_ctx.model_copy(update={"request_nonce": secrets.token_hex(8)})
        c_m = self.meera_ctx.model_copy(update={"request_nonce": secrets.token_hex(8)})
        pickup_day = (config.get_local_today() + timedelta(days=1)).isoformat()
        with patch("tools.order_tools.send_order_approval_notification", return_value={"ok": True, "telegram_message_id": 1}):
            o1 = json.loads(create_pending_order.func(items=[{"product_name": "VortexBook StudioX 16", "quantity": 1}], pickup_date=pickup_day, runtime=_rt(c_a)))
            o2 = json.loads(create_pending_order.func(items=[{"product_name": "VortexBook StudioX 16", "quantity": 1}], pickup_date=pickup_day, runtime=_rt(c_m)))

        results = []

        def _accept(oid):
            with patch("tools.email_tools.send_email_smtp", return_value={"ok": True, "delivered": True, "error": None}):
                results.append(process_owner_order_decision(order_id=oid, decision="ACCEPTED", owner_chat_id=config.OWNER_CHAT_ID or 1))

        t1 = threading.Thread(target=_accept, args=(o1["order_id"],))
        t2 = threading.Thread(target=_accept, args=(o2["order_id"],))
        t1.start(); t2.start(); t1.join(); t2.join()

        self.assertEqual(sum(1 for r in results if r.get("ok")), 1)
        self.assertEqual(execute_query("SELECT stock_qty FROM inventory WHERE product_id = 'LAP-004'", fetch="one")["stock_qty"], 0)

    # --- Owner Assistant & Telegram Security Tests (16-19) ---

    def test_16_17_18_19_owner_booking_exact_stock_analytics_and_telegram_auth(self):
        # Customer cannot call create_owner_booking
        cust_try = json.loads(create_owner_booking.func(product_name="NovaPC ProWork 14", runtime=_rt(self.aarav_ctx)))
        self.assertFalse(cust_try["ok"])

        # Owner CAN book directly
        own_book = json.loads(create_owner_booking.func(product_name="NovaPC ProWork 14", quantity=1, runtime=_rt(self.owner_ctx)))
        self.assertTrue(own_book["ok"])
        self.assertEqual(own_book["status"], "ACCEPTED")

        # Owner CAN inspect exact inventory quantities
        exact = json.loads(get_exact_inventory_levels.func(runtime=_rt(self.owner_ctx), product_or_category="laptops"))
        self.assertTrue(exact["ok"])
        self.assertTrue(any("stock_qty" in i and "product_id" in i for i in exact["items"]))

        # Owner analytics work against MySQL
        self.assertTrue(json.loads(get_daily_sales.func(runtime=_rt(self.owner_ctx)))["ok"])
        self.assertTrue(json.loads(get_weekly_sales.func(runtime=_rt(self.owner_ctx)))["ok"])
        self.assertTrue(json.loads(get_monthly_sales.func(runtime=_rt(self.owner_ctx)))["ok"])
        self.assertTrue(json.loads(get_frequently_ordered_products.func(runtime=_rt(self.owner_ctx)))["ok"])
        self.assertTrue(json.loads(get_low_stock_summary.func(runtime=_rt(self.owner_ctx)))["ok"])
        self.assertTrue(json.loads(get_low_stock_products.func(runtime=_rt(self.owner_ctx)))["ok"])

        # Unauthorized Telegram user denied
        fake_uid = (config.OWNER_CHAT_ID or 123456) + 99999
        self.assertFalse(owner_bot._is_authorized_owner(fake_uid))
        q = MagicMock()
        q.from_user = SimpleNamespace(id=fake_uid)
        q.data = "ord_accept|1"
        q.answer = AsyncMock()
        asyncio.run(owner_bot._on_button(SimpleNamespace(callback_query=q), None))
        q.answer.assert_awaited_once_with("Unauthorized.", show_alert=True)

    # --- Direct MySQL Repair Completion Watcher & Email Retry Tests (20-23) ---

    def test_20_21_22_23_direct_mysql_repair_completion_restart_dedupe_and_smtp_failure_retry(self):
        # 20. Simulate direct SQL update in MySQL Workbench on a dedicated test repair ticket
        with db_transaction() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM repairs WHERE repair_code = 'REP-TEST-9901'")
                cur.execute("DELETE FROM email_notifications WHERE ref_type='repair' AND ref_id='REP-TEST-9901'")
                cur.execute(
                    """
                    INSERT INTO repairs
                        (repair_code, customer_id, device_name, issue_description, status, notification_status)
                    VALUES ('REP-TEST-9901', %s, 'NovaPC ProWork 14', 'Screen hinge', 'IN_REPAIR', 'NONE')
                    """,
                    (self.aarav["customer_id"],),
                )
                cur.execute(
                    "UPDATE repairs SET status = 'COMPLETED' WHERE repair_code = 'REP-TEST-9901'"
                )

        # 22. Simulate Gmail SMTP failure first -> error logged & retry state preserved!
        with patch("tools.email_tools.send_email_smtp", return_value={"ok": False, "delivered": False, "error": "Simulated SMTP auth failure"}):
            res_fail = poll_completed_repairs_once()
            self.assertEqual(res_fail["processed"], 1)
            self.assertEqual(res_fail["failed"], 1)

        rep_row = execute_query(
            "SELECT notification_status, completion_notified_at FROM repairs WHERE repair_code = 'REP-TEST-9901'",
            fetch="one",
        )
        self.assertEqual(rep_row["notification_status"], "FAILED")
        self.assertIsNone(rep_row["completion_notified_at"])

        notif_row = execute_query(
            "SELECT status, attempts, last_error FROM email_notifications WHERE ref_type='repair' AND ref_id='REP-TEST-9901'",
            fetch="one",
        )
        self.assertEqual(notif_row["status"], "FAILED")
        self.assertEqual(notif_row["attempts"], 1)
        self.assertIn("Simulated SMTP auth failure", notif_row["last_error"])

        # Now SMTP recovers -> polling picks up FAILED repair & sends email
        with patch("tools.email_tools.send_email_smtp", return_value={"ok": True, "delivered": True, "error": None}) as mock_ok:
            res_ok = poll_completed_repairs_once()
            self.assertEqual(res_ok["sent"], 1)
            mock_ok.assert_called_once()

            # 21. Simulate restart & subsequent poll -> NO duplicate email!
            res_restart = poll_completed_repairs_once()
            self.assertEqual(res_restart["processed"], 0)
            self.assertEqual(res_restart["sent"], 0)
            mock_ok.assert_called_once()

        rep_done = execute_query(
            "SELECT notification_status, completion_notified_at FROM repairs WHERE repair_code = 'REP-TEST-9901'",
            fetch="one",
        )
        self.assertEqual(rep_done["notification_status"], "SENT")
        self.assertIsNotNone(rep_done["completion_notified_at"])

    def test_23_campaign_consent_and_db_error_handling(self):
        # Campaign draft -> approve -> send only to marketing_consent=1 (and real domains before placeholders)
        with db_transaction() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO customers (name, email, password_hash, role, marketing_consent, is_active)
                    VALUES (%s, %s, %s, 'customer', 1, 1)
                    ON DUPLICATE KEY UPDATE marketing_consent = 1, is_active = 1
                    """,
                    ("Batch Test Customer", "testbatch@citycomputers-test.com", self.aarav["password_hash"]),
                )

        try:
            draft = json.loads(
                draft_promotional_campaign.func(
                    title="Holiday Offer",
                    subject="Holiday Deals at City Computers",
                    body="Check out our holiday deals.",
                    runtime=_rt(self.owner_ctx),
                )
            )
            self.assertTrue(draft["ok"])
            self.assertIn("testbatch@citycomputers-test.com", draft["recipient_emails"])
            self.assertIn("aarav@example.com", draft["recipient_emails"])
            self.assertNotIn("meera@example.com", draft["recipient_emails"])
            self.assertGreaterEqual(draft["skipped_unconsented_count"], 1)
            self.assertLess(
                draft["recipient_emails"].index("testbatch@citycomputers-test.com"),
                draft["recipient_emails"].index("aarav@example.com"),
            )

            cid = draft["campaign_id"]
            self.assertFalse(send_approved_campaign(cid, config.OWNER_CHAT_ID or 1)["ok"])
            self.assertTrue(approve_campaign_draft(cid, config.OWNER_CHAT_ID or 1)["ok"])

            sent_to = []
            with patch(
                "tools.email_tools.send_email_smtp",
                side_effect=lambda to_email, *a, **kw: sent_to.append(to_email) or {"ok": True, "delivered": True, "error": None},
            ):
                out = send_approved_campaign(cid, config.OWNER_CHAT_ID or 1)
                self.assertTrue(out["ok"])
                self.assertIn("testbatch@citycomputers-test.com", sent_to)
                self.assertIn("aarav@example.com", sent_to)
                self.assertNotIn("meera@example.com", sent_to)
                self.assertLess(
                    sent_to.index("testbatch@citycomputers-test.com"),
                    sent_to.index("aarav@example.com"),
                )
                self.assertEqual(out["sent_emails"], sent_to)
                self.assertEqual(out["failed_count"], 0)
                self.assertGreaterEqual(out["skipped_unconsented_count"], 1)
        finally:
            with db_transaction() as conn:
                with conn.cursor() as cur:
                    cur.execute("DELETE FROM email_notifications WHERE recipient_email = %s", ("testbatch@citycomputers-test.com",))
                    cur.execute("DELETE FROM customers WHERE email = %s", ("testbatch@citycomputers-test.com",))

        # DB failure handling never leaks stack traces or credentials
        with patch("tools.product_tools.execute_query", side_effect=OperationalError("DB down")):
            err = json.loads(search_products.func(runtime=_rt(self.public_ctx), query="laptop"))
            self.assertFalse(err["ok"])
            self.assertNotIn("OperationalError", err["error"])

    def test_24_dual_supervisors_and_subagent_wiring(self):
        from agents.customer_support import get_customer_support_agent
        from agents.inventory import get_customer_inventory_agent, get_owner_inventory_agent
        from agents.order_management import get_order_management_agent, get_owner_booking_agent
        from agents.product_discovery import get_product_discovery_agent
        from agents.repair_assistance import get_repair_assistance_agent
        from agents.supervisor import get_supervisor_agent

        sup_pub = get_supervisor_agent("public")
        sup_cust = get_supervisor_agent("customer")
        sup_own = get_supervisor_agent("owner")
        self.assertNotEqual(sup_pub.name, sup_own.name)
        self.assertNotEqual(sup_cust.name, sup_own.name)

        # Ensure all specialized agents compile cleanly with updated tools and middleware
        self.assertIsNotNone(get_customer_support_agent())
        self.assertIsNotNone(get_product_discovery_agent())
        self.assertIsNotNone(get_customer_inventory_agent())
        self.assertIsNotNone(get_owner_inventory_agent())
        self.assertIsNotNone(get_order_management_agent())
        from agents.business_analytics import get_business_analytics_agent

        self.assertIsNotNone(get_business_analytics_agent())
        self.assertIsNotNone(get_owner_booking_agent())
        self.assertIsNotNone(get_repair_assistance_agent())

    def test_25_marketing_consent_endpoint_updates_db(self):
        client = TestClient(fastapi_app.app)
        unauth = client.patch("/api/auth/marketing-consent", json={"marketing_consent": True})
        self.assertEqual(unauth.status_code, 401)

        meera_token = create_access_token(self.meera["customer_id"], self.meera["role"], self.meera["name"])
        cookies = {config.SESSION_COOKIE_NAME: meera_token}
        try:
            r_on = client.patch(
                "/api/auth/marketing-consent",
                json={"marketing_consent": True},
                cookies=cookies,
            )
            self.assertEqual(r_on.status_code, 200)
            self.assertTrue(r_on.json()["user"]["marketing_consent"])
            row_on = execute_query(
                "SELECT marketing_consent FROM customers WHERE customer_id = %s",
                (self.meera["customer_id"],),
                fetch="one",
            )
            self.assertEqual(int(row_on["marketing_consent"]), 1)
        finally:
            r_off = client.patch(
                "/api/auth/marketing-consent",
                json={"marketing_consent": bool(self.meera["marketing_consent"])},
                cookies=cookies,
            )
            self.assertEqual(r_off.status_code, 200)

    def test_26_pickup_date_validation_confirmation_and_modification(self):
        today = config.get_local_today()
        with db_transaction() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE orders SET status = 'CANCELLED' WHERE customer_id = %s AND status = 'PENDING'",
                    (self.aarav["customer_id"],),
                )

        # Missing pickup date must be rejected deterministically
        ctx_miss = self.aarav_ctx.model_copy(update={"request_nonce": secrets.token_hex(8)})
        miss = json.loads(
            create_pending_order.func(
                items=[{"product_name": "KeyCraft GlideWireless M240", "quantity": 1}],
                runtime=_rt(ctx_miss),
            )
        )
        self.assertFalse(miss["ok"])
        self.assertTrue(miss["pickup_date_required"])

        # Date beyond 4 days from booking date must be rejected
        too_far = (today + timedelta(days=5)).isoformat()
        ctx_far = self.aarav_ctx.model_copy(update={"request_nonce": secrets.token_hex(8)})
        bad_dt = json.loads(
            create_pending_order.func(
                items=[{"product_name": "KeyCraft GlideWireless M240", "quantity": 1}],
                pickup_date=too_far,
                runtime=_rt(ctx_far),
            )
        )
        self.assertFalse(bad_dt["ok"])
        self.assertTrue(bad_dt["invalid_pickup_date"])

        # Valid date within 4 days creates PENDING order with original_booking_date = today
        pick1 = (today + timedelta(days=2)).isoformat()
        ctx_ok = self.aarav_ctx.model_copy(update={"request_nonce": secrets.token_hex(8)})
        with patch("tools.order_tools.send_order_approval_notification", return_value={"ok": True, "telegram_message_id": 201}):
            created = json.loads(
                create_pending_order.func(
                    items=[{"product_name": "KeyCraft GlideWireless M240", "quantity": 1}],
                    pickup_date=pick1,
                    runtime=_rt(ctx_ok),
                )
            )
        self.assertTrue(created["ok"])
        self.assertEqual(created["original_booking_date"], today.isoformat())
        self.assertEqual(created["pickup_date"], pick1)
        oid = created["order_id"]
        onum = created["order_number"]

        # Owner approval sends complete confirmation message with required instruction
        with patch("tools.email_tools.send_email_smtp", return_value={"ok": True, "delivered": True, "error": None}):
            acc = process_owner_order_decision(order_id=oid, decision="ACCEPTED", owner_chat_id=config.OWNER_CHAT_ID or 1)
        self.assertTrue(acc["ok"])

        with patch("owner_bot.append_conversation_message") as mock_append, patch(
            "owner_bot.execute_query", return_value={"conversation_id": 1}
        ):
            owner_bot._append_order_update_to_thread({**acc, "thread_id": "dummy-tid"})
            chat_msg = mock_append.call_args.args[2]
            self.assertIn(onum, chat_msg)
            self.assertIn("GlideWireless M240", chat_msg)
            self.assertIn(pick1, chat_msg)
            self.assertIn("ACCEPTED", chat_msg)
            self.assertIn("automatically cancelled 24 hours after the scheduled pickup date", chat_msg)

        # Customer changes pickup date twice within original 4-day window; original_booking_date stays fixed
        pick2 = (today + timedelta(days=3)).isoformat()
        pick3 = (today + timedelta(days=4)).isoformat()
        ch1 = json.loads(change_order_pickup_date.func(order_number=onum, new_pickup_date=pick2, runtime=_rt(self.aarav_ctx)))
        self.assertTrue(ch1["ok"])
        self.assertEqual(ch1["new_pickup_date"], pick2)
        self.assertEqual(ch1["original_booking_date"], today.isoformat())

        ch2 = json.loads(change_order_pickup_date.func(order_number=onum, new_pickup_date=pick3, runtime=_rt(self.aarav_ctx)))
        self.assertTrue(ch2["ok"])
        self.assertEqual(ch2["new_pickup_date"], pick3)
        self.assertEqual(ch2["original_booking_date"], today.isoformat())

        # Cannot extend beyond original_booking_date + 4 days even after moving pickup date to day +4
        ch_fail = json.loads(
            change_order_pickup_date.func(
                order_number=onum,
                new_pickup_date=(today + timedelta(days=5)).isoformat(),
                runtime=_rt(self.aarav_ctx),
            )
        )
        self.assertFalse(ch_fail["ok"])

        # Cannot modify pickup date after the scheduled pickup date has passed
        past_res = change_pickup_date_service(
            customer_id=self.aarav["customer_id"],
            order_number=onum,
            new_pickup_date_str=(today + timedelta(days=6)).isoformat(),
            today=today + timedelta(days=5),
        )
        self.assertFalse(past_res["ok"])
        self.assertIn("already passed", past_res["error"])

    def test_27_customer_cancellation_and_owner_cancelled_view(self):
        with db_transaction() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE orders SET status = 'CANCELLED' WHERE customer_id = %s AND status = 'PENDING'",
                    (self.aarav["customer_id"],),
                )
                cur.execute("UPDATE inventory SET stock_qty = 10 WHERE product_id = 'ACC-001'")

        today = config.get_local_today()
        pick = (today + timedelta(days=2)).isoformat()
        ctx = self.aarav_ctx.model_copy(update={"request_nonce": secrets.token_hex(8), "channel": "web"})
        with patch("tools.order_tools.send_order_approval_notification", return_value={"ok": True, "telegram_message_id": 301}):
            ord_res = json.loads(
                create_pending_order.func(
                    items=[{"product_name": "KeyCraft GlideWireless M240", "quantity": 2}],
                    pickup_date=pick,
                    runtime=_rt(ctx),
                )
            )
        oid = ord_res["order_id"]
        onum = ord_res["order_number"]

        # Owner approves -> stock goes 10 -> 8
        with patch("tools.email_tools.send_email_smtp", return_value={"ok": True, "delivered": True, "error": None}):
            self.assertTrue(process_owner_order_decision(order_id=oid, decision="ACCEPTED", owner_chat_id=config.OWNER_CHAT_ID or 1)["ok"])
        self.assertEqual(execute_query("SELECT stock_qty FROM inventory WHERE product_id = 'ACC-001'", fetch="one")["stock_qty"], 8)

        # Missing reason rejected
        no_reason = json.loads(cancel_customer_order.func(order_number=onum, cancellation_reason=" ", runtime=_rt(ctx)))
        self.assertFalse(no_reason["ok"])
        self.assertTrue(no_reason["reason_required"])

        # Cross-customer cancellation denied
        other_ctx = self.meera_ctx.model_copy(update={"channel": "web"})
        denied_other = json.loads(
            cancel_customer_order.func(
                order_number=onum,
                cancellation_reason="Wrong account attempt",
                runtime=_rt(other_ctx),
            )
        )
        self.assertFalse(denied_other["ok"])

        # Customer cancels approved order with reason -> stock restored 8 -> 10, no owner approval needed
        with patch("tools.email_tools.send_email_smtp", return_value={"ok": True, "delivered": True, "error": None}):
            cancelled = json.loads(
                cancel_customer_order.func(
                    order_number=onum,
                    cancellation_reason="Found an earlier local option.",
                    runtime=_rt(ctx),
                )
            )
        self.assertTrue(cancelled["ok"])
        self.assertEqual(cancelled["status"], "CANCELLED")
        self.assertEqual(cancelled["cancellation_type"], "CUSTOMER")
        self.assertTrue(cancelled["stock_restored"])
        self.assertEqual(execute_query("SELECT stock_qty FROM inventory WHERE product_id = 'ACC-001'", fetch="one")["stock_qty"], 10)

        # Sales row deleted for cancelled order
        self.assertIsNone(execute_query("SELECT sale_id FROM sales WHERE order_id = %s", (oid,), fetch="one"))

        # Duplicate cancellation blocked without extra stock restoration
        dup = json.loads(
            cancel_customer_order.func(
                order_number=onum,
                cancellation_reason="Cancel again",
                runtime=_rt(ctx),
            )
        )
        self.assertFalse(dup["ok"])
        self.assertEqual(execute_query("SELECT stock_qty FROM inventory WHERE product_id = 'ACC-001'", fetch="one")["stock_qty"], 10)

        # Owner Telegram tool queries cancelled orders (all, today, order_number); customer denied
        cust_try = json.loads(get_cancelled_orders.func(runtime=_rt(ctx), filter_mode="all"))
        self.assertFalse(cust_try["ok"])
        own_lookup = json.loads(get_cancelled_orders.func(runtime=_rt(self.owner_ctx), order_number=onum))
        self.assertTrue(own_lookup["ok"])
        self.assertEqual(own_lookup["count"], 1)
        self.assertEqual(own_lookup["cancelled_orders"][0]["cancellation_reason"], "Found an earlier local option.")
        self.assertEqual(own_lookup["cancelled_orders"][0]["cancellation_type"], "CUSTOMER")

    def test_28_automatic_missed_pickup_cancellation_and_collected_protection(self):
        with db_transaction() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE orders SET status = 'CANCELLED' WHERE customer_id = %s AND status = 'PENDING'",
                    (self.meera["customer_id"],),
                )
                cur.execute("UPDATE inventory SET stock_qty = 10 WHERE product_id = 'ACC-002'")

        today = config.get_local_today()
        pick = (today + timedelta(days=1)).isoformat()
        pick_dt = today + timedelta(days=1)

        # Order A: remains ACCEPTED and uncollected
        c1 = self.meera_ctx.model_copy(update={"request_nonce": secrets.token_hex(8)})
        # Order B: approved then marked COLLECTED
        c2 = self.meera_ctx.model_copy(update={"request_nonce": secrets.token_hex(8)})

        with patch("tools.order_tools.send_order_approval_notification", return_value={"ok": True, "telegram_message_id": 401}):
            o_miss = json.loads(
                create_pending_order.func(
                    items=[{"product_name": "KeyCraft TactilePro 84", "quantity": 1}],
                    pickup_date=pick,
                    runtime=_rt(c1),
                )
            )
            o_coll = json.loads(
                create_pending_order.func(
                    items=[{"product_name": "KeyCraft TactilePro 84", "quantity": 1}],
                    pickup_date=pick,
                    allow_separate_order=True,
                    runtime=_rt(c2),
                )
            )

        with patch("tools.email_tools.send_email_smtp", return_value={"ok": True, "delivered": True, "error": None}):
            self.assertTrue(process_owner_order_decision(order_id=o_miss["order_id"], decision="ACCEPTED", owner_chat_id=config.OWNER_CHAT_ID or 1)["ok"])
            self.assertTrue(process_owner_order_decision(order_id=o_coll["order_id"], decision="ACCEPTED", owner_chat_id=config.OWNER_CHAT_ID or 1)["ok"])

        self.assertEqual(execute_query("SELECT stock_qty FROM inventory WHERE product_id = 'ACC-002'", fetch="one")["stock_qty"], 8)
        self.assertTrue(mark_order_collected_service(order_number=o_coll["order_number"], actor_type="owner", actor_id="1")["ok"])

        # Collected order cannot be cancelled by customer
        coll_cancel = json.loads(
            cancel_customer_order.func(
                order_number=o_coll["order_number"],
                cancellation_reason="Try cancelling collected",
                runtime=_rt(self.meera_ctx.model_copy(update={"channel": "web"})),
            )
        )
        self.assertFalse(coll_cancel["ok"])

        # Before 24h grace deadline (end of pickup_date + 1 day): neither cancelled
        before_deadline = datetime.combine(pick_dt + timedelta(days=1), time(23, 50, 0))
        with patch("tools.email_tools.send_email_smtp", return_value={"ok": True, "delivered": True, "error": None}):
            res_early = process_expired_pickup_orders(now_dt=before_deadline)
        self.assertNotIn(o_miss["order_number"], res_early["cancelled_orders"])

        # After 24h deadline: ONLY uncollected order auto-cancels; collected order remains COLLECTED; stock restores 8 -> 9
        after_deadline = datetime.combine(pick_dt + timedelta(days=2), time(0, 5, 0))
        with patch("tools.email_tools.send_email_smtp", return_value={"ok": True, "delivered": True, "error": None}):
            res_exp = process_expired_pickup_orders(now_dt=after_deadline)
        self.assertIn(o_miss["order_number"], res_exp["cancelled_orders"])
        self.assertNotIn(o_coll["order_number"], res_exp["cancelled_orders"])
        self.assertEqual(execute_query("SELECT stock_qty FROM inventory WHERE product_id = 'ACC-002'", fetch="one")["stock_qty"], 9)

        miss_row = execute_query("SELECT status, cancellation_type, stock_restored FROM orders WHERE order_id = %s", (o_miss["order_id"],), fetch="one")
        self.assertEqual(miss_row["status"], "CANCELLED")
        self.assertEqual(miss_row["cancellation_type"], "AUTOMATIC")
        self.assertEqual(int(miss_row["stock_restored"]), 1)

        # Simulate restart / second run -> NO duplicate stock restoration or duplicate cancellation
        with patch("tools.email_tools.send_email_smtp", return_value={"ok": True, "delivered": True, "error": None}):
            res_again = process_expired_pickup_orders(now_dt=after_deadline)
        self.assertNotIn(o_miss["order_number"], res_again["cancelled_orders"])
        self.assertEqual(execute_query("SELECT stock_qty FROM inventory WHERE product_id = 'ACC-002'", fetch="one")["stock_qty"], 9)

    def test_29_pdf_and_email_business_reports(self):
        # 1. Combined report builds and renders valid multi-section PDF
        pkg_all = build_report_package(report_type="all", period="monthly")
        self.assertEqual(set(pkg_all["sections"]), {"business_summary", "sales", "low_stock", "frequently_ordered"})
        pdf_path = generate_business_report_pdf(pkg_all)
        try:
            self.assertTrue(pdf_path.exists())
            raw = pdf_path.read_bytes()
            self.assertTrue(raw.startswith(b"%PDF-1."))
            self.assertGreater(len(raw), 1500)
        finally:
            if pdf_path.exists():
                pdf_path.unlink(missing_ok=True)

        # 2. Empty custom date range report handles empty datasets gracefully
        pkg_empty = build_report_package(report_type="sales", period="custom", start_date="2000-01-01", end_date="2000-01-02")
        self.assertEqual(pkg_empty["data"]["sales"]["completed_orders"], 0)
        self.assertEqual(pkg_empty["data"]["sales"]["total_revenue_inr"], 0.0)
        empty_pdf = generate_business_report_pdf(pkg_empty)
        try:
            self.assertTrue(empty_pdf.exists())
            self.assertTrue(empty_pdf.read_bytes().startswith(b"%PDF-1."))
        finally:
            if empty_pdf.exists():
                empty_pdf.unlink(missing_ok=True)

        # 3. Email tool sends PDF attachment to configured OWNER_EMAIL & handles SMTP failure honestly
        attached_files = []

        def _fake_smtp(to_email, subject, body, **kwargs):
            attached_files.append((to_email, kwargs.get("attachments")))
            return {"ok": True, "delivered": True, "error": None}

        with (
            patch.object(config, "OWNER_EMAIL", "owner-test@citycomputers.local"),
            patch("tools.email_tools.send_email_smtp", side_effect=_fake_smtp),
        ):
            sent = json.loads(
                generate_and_email_business_report.func(
                    runtime=_rt(self.owner_ctx),
                    report_type="all",
                    period="weekly",
                )
            )
            self.assertTrue(sent["ok"])
            self.assertTrue(sent["email_delivered"])
            self.assertEqual(sent["recipient_email"], "owner-test@citycomputers.local")
            self.assertEqual(len(attached_files), 1)
            self.assertEqual(attached_files[0][0], "owner-test@citycomputers.local")
            self.assertTrue(str(attached_files[0][1][0]).endswith(".pdf"))

        if attached_files and attached_files[0][1]:
            Path(attached_files[0][1][0]).unlink(missing_ok=True)

        with (
            patch.object(config, "OWNER_EMAIL", "owner-test@citycomputers.local"),
            patch("tools.email_tools.send_email_smtp", return_value={"ok": False, "delivered": False, "error": "SMTP connection refused"}),
        ):
            failed = json.loads(
                generate_and_email_business_report.func(
                    runtime=_rt(self.owner_ctx),
                    report_type="sales",
                    period="daily",
                )
            )
            self.assertFalse(failed["ok"])
            self.assertFalse(failed["email_delivered"])
            self.assertIn("SMTP connection refused", failed["error"])

        # Customer denied report generation
        cust_denied = json.loads(
            generate_and_email_business_report.func(
                runtime=_rt(self.aarav_ctx),
                report_type="sales",
                period="daily",
            )
        )
        self.assertFalse(cust_denied["ok"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
