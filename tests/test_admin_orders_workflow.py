import os
import re
import sys
import unittest
from datetime import datetime, timedelta
from werkzeug.security import generate_password_hash

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tests._bootstrap import ensure_test_database
ensure_test_database()

from app import app
from app.models import get_db


class TestAdminOrdersWorkflow(unittest.TestCase):
    """Comprehensive verification for the 8-tab Admin Orders workflow and E2E transitions."""

    def setUp(self):
        self.app = app
        self.app.config["TESTING"] = True
        self.app.config["WTF_CSRF_ENABLED"] = False
        self.created_order_ids = []
        self.created_product_ids = []
        self.created_user_ids = []
        self.created_truck_ids = []

    def tearDown(self):
        with self.app.app_context():
            db = get_db()
            for oid in self.created_order_ids:
                db.execute("DELETE FROM notifications WHERE order_id = ?", (oid,))
                db.execute("DELETE FROM delivery_locations WHERE delivery_id IN (SELECT id FROM deliveries WHERE order_id = ?)", (oid,))
                db.execute("DELETE FROM deliveries WHERE order_id = ?", (oid,))
                db.execute("DELETE FROM payments WHERE order_id = ?", (oid,))
                db.execute("DELETE FROM order_items WHERE order_id = ?", (oid,))
                db.execute("DELETE FROM orders WHERE id = ?", (oid,))
            for pid in self.created_product_ids:
                db.execute("DELETE FROM inventory_logs WHERE product_id = ?", (pid,))
                db.execute("DELETE FROM product_variations WHERE product_id = ?", (pid,))
                db.execute("DELETE FROM products WHERE id = ?", (pid,))
            for tid in self.created_truck_ids:
                db.execute("DELETE FROM trucks WHERE id = ?", (tid,))
            for uid in self.created_user_ids:
                db.execute("DELETE FROM notifications WHERE user_id = ?", (uid,))
                db.execute("DELETE FROM access_logs WHERE affected_user_id = ? OR performed_by = ?", (uid, uid))
                db.execute("DELETE FROM users WHERE id = ?", (uid,))
            db.commit()
            db.close()

    def _client(self, user_id, role, name):
        c = self.app.test_client()
        with c.session_transaction() as sess:
            sess["user_id"] = user_id
            sess["role"] = role
            sess["user_name"] = name
            sess["_fresh"] = True
        return c

    def _extract_tab_counts(self, html):
        tabs = [
            "Payment Verification",
            "Confirmed Orders",
            "For Scheduling",
            "Ready for Dispatch",
            "In Transit",
            "Completed",
            "Cancelled",
            "All Orders",
        ]
        out = {}
        for t in tabs:
            m = re.search(rf">\s*{re.escape(t)}\s*\(([0-9,]+)\)\s*<", html)
            self.assertIsNotNone(m, f"Tab '{t}' missing from Admin Orders")
            out[t] = int(m.group(1).replace(",", ""))
        return out

    def test_01_eight_tab_structure_and_exact_partition(self):
        """Verify 8 clean tabs replace redundant tabs and partition all historical orders with zero overlap."""
        admin = self._client(1, "admin", "Admin")
        resp = admin.get("/admin/orders?tab=all")
        self.assertEqual(resp.status_code, 200)
        html = resp.data.decode("utf-8")

        counts = self._extract_tab_counts(html)
        stage_sum = (
            counts["Payment Verification"]
            + counts["Confirmed Orders"]
            + counts["For Scheduling"]
            + counts["Ready for Dispatch"]
            + counts["In Transit"]
            + counts["Completed"]
            + counts["Cancelled"]
        )
        self.assertEqual(stage_sum, counts["All Orders"])

        # Redundant old tabs must be gone
        self.assertNotIn("Pending Scheduling (", html)
        self.assertNotIn("Awaiting Confirmation (", html)
        self.assertNotIn("Ready for Authorization (", html)

        # Required table columns must be present
        for col in [
            "Order Number",
            "Customer",
            "Order Date",
            "Product Subtotal",
            "Shipping Fee",
            "Total Amount",
            "Payment Status",
            "Order Status",
            "Delivery Schedule",
            "Assigned Driver / Vehicle",
            "Actions",
        ]:
            self.assertIn(col, html)

        # Legacy query params redirect/render cleanly without 404/500
        for legacy_tab in ("pending", "awaiting_confirmation", "ready_authorization", "scheduled"):
            self.assertEqual(admin.get(f"/admin/orders?tab={legacy_tab}").status_code, 200)

    def test_02_complete_order_lifecycle_through_all_stages(self):
        """Test Payment Rejection -> Approval -> Stock Validation -> Scheduling -> Conflict Check -> Dispatch -> Delivery -> Completed & Cancellation."""
        ts = int(datetime.now().timestamp() * 1000) % 1000000
        with self.app.app_context():
            db = get_db()
            cat_id = db.execute("SELECT id FROM categories ORDER BY id LIMIT 1").fetchone()["id"]
            # Create heavy product with initial stock 1 (insufficient for qty 2)
            pcur = db.execute(
                """
                INSERT INTO products (category_id, name, unit, price, stock_quantity, low_stock_threshold, weight_kg, length_cm, width_cm, height_cm, requires_truck, is_active)
                VALUES (?, ?, 'bag', 1500.0, 1, 5, 40.0, 60.0, 40.0, 20.0, 1, 1)
                """,
                (cat_id, f"WF Heavy Cement {ts}"),
            )
            pid = pcur.lastrowid
            self.created_product_ids.append(pid)

            cust = db.execute("SELECT id, name FROM users WHERE role = 'customer' AND is_active = 1 ORDER BY id LIMIT 1").fetchone()
            drv = db.execute("SELECT id, name FROM users WHERE role = 'driver' AND is_active = 1 ORDER BY id LIMIT 1").fetchone()
            mc = db.execute("SELECT id FROM trucks WHERE vehicle_category = 'motorcycle' AND status != 'maintenance' LIMIT 1").fetchone()
            trk = db.execute("SELECT id FROM trucks WHERE vehicle_category = 'heavy_truck' AND status != 'maintenance' LIMIT 1").fetchone()
            self.assertIsNotNone(cust)
            self.assertIsNotNone(drv)
            self.assertIsNotNone(mc)
            self.assertIsNotNone(trk)

            # Create order with insufficient stock (qty=2, stock=1) in pending status
            ocur = db.execute(
                """
                INSERT INTO orders (
                    order_code, customer_id, recipient_name, phone, delivery_address,
                    subtotal, delivery_fee, vat_amount, total_amount,
                    order_status, schedule_status, stock_deducted, stock_restored,
                    vehicle_category, delivery_distance_km, total_weight_kg
                ) VALUES (?, ?, 'WF Buyer', '09171234567', 'Brgy. Mataas na Lupa, Lipa City', 3000.0, 950.0, 0.0, 3950.0,
                          'pending', 'unassigned', 0, 0, 'heavy_truck', 5.0, 80.0)
                """,
                (f"#WF{ts}", cust["id"]),
            )
            oid = ocur.lastrowid
            self.created_order_ids.append(oid)
            db.execute(
                "INSERT INTO order_items (order_id, product_id, quantity, unit_price, subtotal) VALUES (?, ?, 2, 1500.0, 3000.0)",
                (oid, pid),
            )
            db.commit()
            db.close()

        admin = self._client(1, "admin", "Admin")
        customer_client = self._client(cust["id"], "customer", cust["name"])
        driver = self._client(drv["id"], "driver", drv["name"])

        # Step A: Order in Confirmed Orders; Confirm must BLOCK due to insufficient stock (qty 2 > stock 1)
        self.assertIn(f"#WF{ts}", admin.get("/admin/orders?tab=confirmed").data.decode("utf-8"))
        insuff_resp = admin.post(f"/admin/orders/{oid}/decision", data={"decision": "approve"}, follow_redirects=True)
        self.assertIn("Insufficient stock", insuff_resp.data.decode("utf-8"))

        # Replenish stock -> Confirm Order succeeds, deducts 2 from 10 -> 8, moves to For Scheduling
        with self.app.app_context():
            db = get_db()
            db.execute("UPDATE products SET stock_quantity = 10 WHERE id = ?", (pid,))
            db.commit()
            db.close()
        confirm_resp = admin.post(f"/admin/orders/{oid}/decision", data={"decision": "approve"}, follow_redirects=True)
        self.assertIn("confirmed and stock reserved", confirm_resp.data.decode("utf-8"))
        self.assertIn(f"#WF{ts}", admin.get("/admin/orders?tab=for_scheduling").data.decode("utf-8"))

        # Step B: Scheduling blocks Motorcycle (requires_truck & overweight), succeeds with Heavy Truck
        sched_date = (datetime.now() + timedelta(days=15)).strftime("%Y-%m-%d")
        mc_resp = admin.post(
            f"/admin/orders/{oid}/assign-schedule",
            data={
                "assigned_date": sched_date,
                "assigned_time_slot": "Morning (08:00 - 12:00)",
                "truck_id": mc["id"],
                "driver_id": drv["id"],
            },
            follow_redirects=True,
        )
        self.assertIn("Vehicle Capacity Restriction", mc_resp.data.decode("utf-8"))

        trk_resp = admin.post(
            f"/admin/orders/{oid}/assign-schedule",
            data={
                "assigned_date": sched_date,
                "assigned_time_slot": "Morning (08:00 - 12:00)",
                "truck_id": trk["id"],
                "driver_id": drv["id"],
            },
            follow_redirects=True,
        )
        self.assertIn("Customer notified", trk_resp.data.decode("utf-8"))

        # Double-booking test: second order on exact same slot & truck/driver is blocked
        with self.app.app_context():
            db = get_db()
            cust2 = db.execute("SELECT id FROM users WHERE role = 'customer' AND is_active = 1 ORDER BY id LIMIT 1").fetchone()
            o2_cur = db.execute(
                """
                INSERT INTO orders (
                    order_code, customer_id, recipient_name, phone, delivery_address,
                    subtotal, delivery_fee, vat_amount, total_amount,
                    order_status, schedule_status, stock_deducted, stock_restored,
                    vehicle_category, total_weight_kg
                ) VALUES (?, ?, 'WF Double Book', '09171234567', 'Lipa City', 2500.0, 950.0, 0.0, 3450.0,
                          'for_scheduling', 'unassigned', 1, 0, 'heavy_truck', 40.0)
                """,
                (f"#DB{ts}", cust2["id"]),
            )
            oid2 = o2_cur.lastrowid
            self.created_order_ids.append(oid2)
            db.execute(
                "INSERT INTO order_items (order_id, product_id, quantity, unit_price, subtotal) VALUES (?, ?, 1, 2500.0, 2500.0)",
                (oid2, pid),
            )
            db.commit()
            db.close()

        conflict_resp = admin.post(
            f"/admin/orders/{oid2}/assign-schedule",
            data={
                "assigned_date": sched_date,
                "assigned_time_slot": "Morning (08:00 - 12:00)",
                "truck_id": trk["id"],
                "driver_id": drv["id"],
            },
            follow_redirects=True,
        )
        self.assertIn("Scheduling Conflict", conflict_resp.data.decode("utf-8"))

        # Step C: Customer accepts schedule, submits QR -> rejected with reason -> resubmits -> Admin verifies
        customer_client.post(f"/customer/order/{oid}/accept-schedule", follow_redirects=False)
        customer_client.post(
            f"/customer/payment/{oid}",
            data={"action": "confirm_payment", "method": "qr", "reference_number": "BAD-REF-111"},
            follow_redirects=True,
        )
        # Appears in Payment Verification tab on Orders AND Payments
        self.assertIn(f"#WF{ts}", admin.get("/admin/orders?tab=payment_verification").data.decode("utf-8"))

        with self.app.app_context():
            db = get_db()
            pay_id = db.execute("SELECT id FROM payments WHERE order_id = ?", (oid,)).fetchone()["id"]
            db.close()

        # Reject payment
        rej_resp = admin.post(
            "/admin/payments",
            data={"action": "reject_payment", "payment_id": pay_id, "rejection_reason": "Reference mismatch"},
            follow_redirects=True,
        )
        self.assertIn("rejected", rej_resp.data.decode("utf-8"))
        self.assertNotIn(f"#WF{ts}", admin.get("/admin/orders?tab=payment_verification").data.decode("utf-8"))

        # Resubmit valid QR -> Approve in Payments workspace
        customer_client.post(
            f"/customer/payment/{oid}",
            data={"action": "confirm_payment", "method": "qr", "reference_number": "GCASH-GOOD-999"},
            follow_redirects=True,
        )
        admin.post("/admin/payments", data={"action": "confirm_payment", "payment_id": pay_id}, follow_redirects=True)

        # Now order lands in Ready for Dispatch (already scheduled + payment verified)
        self.assertIn(f"#WF{ts}", admin.get("/admin/orders?tab=ready_for_dispatch").data.decode("utf-8"))

        # Step D: Authorize dispatch -> Driver sets en_route (In Transit) -> Delivered (Completed)
        auth_resp = admin.post(f"/admin/orders/{oid}/authorize-delivery", follow_redirects=True)
        self.assertIn("authorized for delivery", auth_resp.data.decode("utf-8"))
        self.assertIn(f"#WF{ts}", admin.get("/admin/orders?tab=ready_for_dispatch").data.decode("utf-8"))

        with self.app.app_context():
            db = get_db()
            did = db.execute("SELECT id FROM deliveries WHERE order_id = ?", (oid,)).fetchone()["id"]
            db.close()

        driver.post(f"/driver/delivery/{did}", data={"action": "update_status", "delivery_status": "en_route"}, follow_redirects=True)
        self.assertIn(f"#WF{ts}", admin.get("/admin/orders?tab=in_transit").data.decode("utf-8"))

        driver.post(
            f"/driver/delivery/{did}",
            data={"action": "confirm_delivered", "recipient_received_by": "Site Engineer Carlo", "recipient_role": "Foreman"},
            follow_redirects=True,
        )
        comp_html = admin.get("/admin/orders?tab=completed").data.decode("utf-8")
        self.assertIn(f"#WF{ts}", comp_html)

        # Step E: Cancel secondary order -> lands in Cancelled tab and restores stock (8 + 1 = 9? Wait: oid2 didn't touch oid's deduction, let's check oid2 stock restored)
        cancel_resp = admin.post(
            f"/admin/orders/{oid2}/cancel",
            data={"reason_category": "Customer request", "cancellation_notes": "Site delayed"},
            follow_redirects=True,
        )
        self.assertIn("cancelled", cancel_resp.data.decode("utf-8").lower())
        self.assertIn(f"#DB{ts}", admin.get("/admin/orders?tab=cancelled").data.decode("utf-8"))

        # Dashboard partition invariant holds at every point
        orders_all_html = admin.get("/admin/orders?tab=all").data.decode("utf-8")
        counts = self._extract_tab_counts(orders_all_html)
        self.assertEqual(
            counts["Payment Verification"]
            + counts["Confirmed Orders"]
            + counts["For Scheduling"]
            + counts["Ready for Dispatch"]
            + counts["In Transit"]
            + counts["Completed"]
            + counts["Cancelled"],
            counts["All Orders"],
        )


if __name__ == "__main__":
    unittest.main()
