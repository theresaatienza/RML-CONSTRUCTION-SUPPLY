import os
import re
import sys
import unittest
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tests._bootstrap import ensure_test_database
ensure_test_database()

from app import app
from app.models import get_db

class TestAdminDashboardRedesign(unittest.TestCase):
    def setUp(self):
        self.app = app
        self.app.config["TESTING"] = True
        self.app.config["WTF_CSRF_ENABLED"] = False
        self.client = self.app.test_client()
        self.created_order_ids = []

    def tearDown(self):
        if self.created_order_ids:
            with self.app.app_context():
                db = get_db()
                for oid in self.created_order_ids:
                    db.execute("DELETE FROM notifications WHERE order_id = ?", (oid,))
                    db.execute("DELETE FROM payments WHERE order_id = ?", (oid,))
                    db.execute("DELETE FROM order_items WHERE order_id = ?", (oid,))
                    db.execute("DELETE FROM deliveries WHERE order_id = ?", (oid,))
                    db.execute("DELETE FROM orders WHERE id = ?", (oid,))
                db.commit()
                db.close()

    def set_admin_session(self):
        with self.client.session_transaction() as sess:
            sess["user_id"] = 1
            sess["role"] = "admin"
            sess["user_name"] = "Admin"
            sess["_fresh"] = True

    def _get_active_customer_id(self):
        with self.app.app_context():
            db = get_db()
            row = db.execute(
                "SELECT id, name FROM users WHERE role = 'customer' AND is_active = 1 ORDER BY id LIMIT 1"
            ).fetchone()
            db.close()
            self.assertIsNotNone(row, "Missing active customer user in DB")
            return row["id"], row["name"]

    def set_customer_session(self):
        cid, cname = self._get_active_customer_id()
        with self.client.session_transaction() as sess:
            sess["user_id"] = cid
            sess["role"] = "customer"
            sess["user_name"] = cname
            sess["_fresh"] = True

    def _insert_order_with_optional_payment(self, tag, order_status="pending_payment_verification", amount=2500.0, pay_method=None, pay_status=None, verified_by=None):
        cid, _ = self._get_active_customer_id()
        with self.app.app_context():
            db = get_db()
            code = f"#TD{int(datetime.now().timestamp() * 1000) % 1000000}{tag}"
            cur = db.execute(
                """
                INSERT INTO orders (
                    order_code, customer_id, recipient_name, phone, delivery_address,
                    subtotal, delivery_fee, vat_amount, total_amount, order_status, schedule_status
                ) VALUES (?, ?, 'Monica Test', '09171234567', 'Lipa City', ?, 120.0, 0.0, ?, ?, ?)
                """,
                (code, cid, amount - 120.0, amount, order_status, "accepted" if order_status in ("schedule_confirmed", "pending_payment_verification", "payment_verified", "payment_rejected") else "unassigned"),
            )
            oid = cur.lastrowid
            self.created_order_ids.append(oid)
            pid = None
            if pay_method and pay_status:
                pcur = db.execute(
                    """
                    INSERT INTO payments (order_id, method, reference_number, amount, payment_status, verified_by)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (oid, pay_method, f"REF-{code.strip('#')}", amount, pay_status, verified_by),
                )
                pid = pcur.lastrowid
            db.commit()
            db.close()
            return oid, pid

    def _extract_awaiting_payment_count(self, pay_html):
        m = re.search(r"Awaiting Verification\s*\((\d+)\)", pay_html)
        self.assertIsNotNone(m, "Could not find Awaiting Verification count on Payments page")
        return int(m.group(1))

    def test_admin_dashboard_structure_and_kpis(self):
        """Verify the Admin Dashboard opens directly as the visual Forecast Dashboard."""
        self.set_admin_session()
        resp = self.client.get("/admin/dashboard")
        self.assertEqual(resp.status_code, 200)
        html = resp.data.decode("utf-8")

        # 1. Header & Top Filter Controls
        self.assertIn("Admin Dashboard", html)
        self.assertIn("7 Days", html)
        self.assertIn("30 Days", html)
        self.assertIn("90 Days", html)
        self.assertIn("All Categories", html)
        self.assertIn('name="start_date"', html)
        self.assertIn('name="end_date"', html)

        # 2. Forecast Classification KPI Strip (3 cards) + Canonical Physical Stock Overview
        self.assertIn("Total Active Products", html)
        self.assertIn("Products Needing Restock", html)
        self.assertIn("Overstock Risk", html)
        self.assertNotIn("Out-of-Stock Products", html)
        self.assertNotIn("Products with Sufficient Stock", html)
        self.assertNotIn("Demand Exceeding Stock", html)
        self.assertNotIn("Total Projected Demand", html)

        # 3. Visual Charts, Table & Minimal Insights/Confidence
        self.assertIn("Sales &amp; Orders Trend", html)
        self.assertNotIn("Orders Per Day", html)
        self.assertNotIn("Sales Per Day", html)
        self.assertIn("Demand Forecast", html)
        self.assertIn("Past Demand", html)
        self.assertIn("Expected (30d)", html)
        self.assertIn("Inventory Overview", html)
        self.assertIn("Active Products", html)
        self.assertIn("Out of Stock", html)
        self.assertNotIn("ACTIVE SKUS", html)
        self.assertIn("Inventory Movement", html)
        self.assertNotIn("Product Stock Needs", html)
        self.assertIn("Product Stock Details", html)
        self.assertIn("Available Stock", html)
        self.assertNotIn("Expected Need", html)
        self.assertNotIn("Stock Difference", html)
        self.assertIn("Stock Status", html)
        self.assertIn("All Statuses", html)
        self.assertIn("Attention Required", html)
        self.assertIn("Page 1 of", html)
        self.assertIn("Business Insights", html)
        self.assertIn("History Span", html)
        self.assertNotIn("30-Day Coverage", html)
        self.assertNotIn("Business overview, performance, and analytics.", html)
        self.assertTrue(
            any(lbl in html for lbl in ("Limited data", "Moderate data", "Standard window", "No sales data")),
            "Expected data-confidence badge in dashboard HTML",
        )
        self.assertNotIn("<th>Recommended Action</th>", html)
        self.assertNotIn("Active Deliveries", html)

        # 4. No separate /admin/forecast sidebar item or route
        self.assertNotIn("/admin/forecast", html)

    def test_payment_verification_kpi_accuracy_and_transitions(self):
        """Verify Payments Awaiting Verification counts only submitted unverified payments and updates on approve/reject."""
        self.set_admin_session()

        before_pay_html = self.client.get("/admin/payments?tab=awaiting").data.decode("utf-8")
        base_pv = self._extract_awaiting_payment_count(before_pay_html)

        # Insert 6 edge cases:
        # 1. Submitted QR awaiting verification -> SHOULD count (+1)
        oid_qr, pid_qr = self._insert_order_with_optional_payment("A", "pending_payment_verification", 2600.0, "qr", "pending_verification")
        # 2. Submitted COD awaiting approval -> SHOULD count (+1)
        oid_cod, pid_cod = self._insert_order_with_optional_payment("B", "pending_payment_verification", 2400.0, "cash", "pending")
        # 3. Unsubmitted order awaiting scheduling -> must NOT count
        self._insert_order_with_optional_payment("C", "pending_scheduling", 2200.0)
        # 4. Confirmed schedule without submitted payment -> must NOT count
        self._insert_order_with_optional_payment("D", "schedule_confirmed", 2300.0)
        # 5. Rejected payment -> must NOT count
        self._insert_order_with_optional_payment("E", "payment_rejected", 2100.0, "qr", "rejected", verified_by=1)
        # 6. Cancelled order even with pending payment row -> must NOT count
        self._insert_order_with_optional_payment("F", "cancelled", 2500.0, "qr", "pending_verification")
        # 7. Already approved COD (payment_due) -> must NOT count in Awaiting Verification
        self._insert_order_with_optional_payment("G", "payment_verified", 2700.0, "cash", "payment_due", verified_by=1)

        mid_pay_html = self.client.get("/admin/payments?tab=awaiting").data.decode("utf-8")
        self.assertEqual(self._extract_awaiting_payment_count(mid_pay_html), base_pv + 2)

        # Approve QR submission -> count drops by 1
        self.client.post("/admin/payments", data={"action": "confirm_payment", "payment_id": pid_qr}, follow_redirects=True)
        after_qr_html = self.client.get("/admin/payments?tab=awaiting").data.decode("utf-8")
        self.assertEqual(self._extract_awaiting_payment_count(after_qr_html), base_pv + 1)

        # Reject COD submission -> count returns to baseline
        self.client.post(
            "/admin/payments",
            data={"action": "reject_payment", "payment_id": pid_cod, "rejection_reason": "Unreachable number"},
            follow_redirects=True,
        )
        after_rej_html = self.client.get("/admin/payments?tab=awaiting").data.decode("utf-8")
        self.assertEqual(self._extract_awaiting_payment_count(after_rej_html), base_pv)

        # Unscheduled order with manually verified payment must NOT skip delivery scheduling
        oid_unsched, _ = self._insert_order_with_optional_payment("H", "pending_scheduling", 3000.0)
        self.client.post(
            "/admin/payments",
            data={
                "action": "record_payment",
                "order_id": oid_unsched,
                "method": "qr",
                "reference_number": "MAN-UNSCHED-1",
                "status": "verified",
                "amount": "3000.00",
            },
            follow_redirects=True,
        )
        with self.app.app_context():
            db = get_db()
            unsched_ord = db.execute("SELECT order_status FROM orders WHERE id = ?", (oid_unsched,)).fetchone()
            unsched_pay = db.execute("SELECT payment_status FROM payments WHERE order_id = ?", (oid_unsched,)).fetchone()
            db.close()
            self.assertEqual(unsched_ord["order_status"], "pending_scheduling")
            self.assertEqual(unsched_pay["payment_status"], "verified")

    def test_customer_cannot_access_admin_dashboard(self):
        """Security: Customers must be blocked from accessing admin dashboard."""
        self.set_customer_session()
        resp = self.client.get("/admin/dashboard", follow_redirects=False)
        self.assertIn(resp.status_code, [302, 303, 403])

    def test_all_sidebar_admin_routes_accessible(self):
        """Verify all 9 admin management sections remain fully accessible."""
        self.set_admin_session()
        routes = [
            "/admin/dashboard",
            "/admin/orders",
            "/admin/inventory",
            "/admin/deliveries",
            "/admin/delivery-availability",
            "/admin/customers",
            "/admin/payments",
            "/admin/reports",
            "/admin/access",
        ]
        for r in routes:
            resp = self.client.get(r)
            self.assertEqual(resp.status_code, 200, f"Route {r} failed with {resp.status_code}")

if __name__ == "__main__":
    unittest.main()
