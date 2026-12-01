import os
import re
import sys
import unittest
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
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

    def set_customer_session(self):
        with self.client.session_transaction() as sess:
            sess["user_id"] = 7
            sess["role"] = "customer"
            sess["user_name"] = "Monica"
            sess["_fresh"] = True

    def _insert_order_with_optional_payment(self, tag, order_status="pending_payment_verification", amount=2500.0, pay_method=None, pay_status=None, verified_by=None):
        with self.app.app_context():
            db = get_db()
            code = f"#TD{int(datetime.now().timestamp() * 1000) % 1000000}{tag}"
            cur = db.execute(
                """
                INSERT INTO orders (
                    order_code, customer_id, recipient_name, phone, delivery_address,
                    subtotal, delivery_fee, vat_amount, total_amount, order_status, schedule_status
                ) VALUES (?, 7, 'Monica Test', '09171234567', 'Lipa City', ?, 120.0, 0.0, ?, ?, ?)
                """,
                (code, amount - 120.0, amount, order_status, "accepted" if order_status in ("schedule_confirmed", "pending_payment_verification", "payment_verified", "payment_rejected") else "unassigned"),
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

    def _extract_kpi_int(self, html, card_title):
        pattern = rf">{re.escape(card_title)}</span>.*?<div class=\"fs-3 fw-bold[^\"]*\"[^>]*>\s*([0-9,]+)\s*</div>"
        m = re.search(pattern, html, re.S)
        self.assertIsNotNone(m, f"Could not find numeric KPI value for '{card_title}'")
        return int(m.group(1).replace(",", ""))

    def _extract_revenue_float(self, html):
        pattern = r"Total Revenue.*?&#8369;([0-9,]+\.[0-9]{2})"
        m = re.search(pattern, html, re.S)
        self.assertIsNotNone(m, "Could not find Total Revenue amount")
        return float(m.group(1).replace(",", ""))

    def test_admin_dashboard_structure_and_kpis(self):
        """Verify the 4 primary KPIs, table, and simplified fleet overview on Admin Dashboard."""
        self.set_admin_session()
        resp = self.client.get("/admin/dashboard")
        self.assertEqual(resp.status_code, 200)
        html = resp.data.decode("utf-8")

        # 1. Header
        self.assertIn("Executive Operations Dashboard", html)
        self.assertIn("Operations Console", html)
        self.assertNotIn("Orders Queue (", html)

        # 2. Four Main KPI Cards and distinct links
        self.assertIn("Total Orders", html)
        self.assertIn("Payment Verification", html)
        self.assertIn("Active Deliveries", html)
        self.assertIn("Total Revenue", html)
        self.assertNotIn(">Pending Orders<", html)
        self.assertIn("/admin/orders?tab=all", html)
        self.assertIn("/admin/payments?tab=awaiting", html)
        self.assertIn("/admin/deliveries", html)
        self.assertIn("/admin/reports", html)

        # 3. Redundant Recent Customer Orders table must be removed
        self.assertNotIn("Recent Customer Orders", html)
        self.assertNotIn("View All Orders", html)
        self.assertNotIn("Review &rarr;", html)

        # 4. Operational insights replacing Recent Orders
        self.assertIn("Order Status Distribution", html)
        self.assertIn("Open Orders Management", html)
        self.assertIn("Low-Stock Inventory Alerts", html)
        self.assertIn("/admin/inventory", html)
        self.assertIn("KB Denatured Alcohol", html)

        # 5. Fleet Overview + Delivery Activity Overview & Recent Delivery Activities
        self.assertIn("Fleet Overview", html)
        self.assertIn("Scheduled / Ready", html)
        self.assertIn("En Route", html)
        self.assertIn("Delivered", html)
        self.assertIn("Fleet Readiness", html)
        self.assertIn("Recent Delivery Activities", html)
        self.assertIn("Live Map", html)
        self.assertIn("Open Fleet &amp; GPS Tracking", html)

        # 6. Secondary Operational Snapshot
        self.assertIn("Operational Snapshot:", html)
        self.assertIn("Verified Customers", html)
        self.assertIn("Low-Stock Items", html)
        self.assertIn("Units Restocked", html)
        self.assertIn("Orders Awaiting Scheduling", html)
        self.assertNotIn("Pending QR Verifications", html)

        # 7. Verify redundant clutter from previous design is removed
        self.assertNotIn("Manage Delivery Availability Rules", html)
        self.assertNotIn("Payment Verification Queue (", html)
        self.assertNotIn("View Reports &amp; Analytics", html)

    def test_payment_verification_kpi_accuracy_and_transitions(self):
        """Verify Payment Verification counts only submitted unverified payments and updates on approve/reject."""
        self.set_admin_session()

        before_html = self.client.get("/admin/dashboard").data.decode("utf-8")
        base_total_orders = self._extract_kpi_int(before_html, "Total Orders")
        base_pv = self._extract_kpi_int(before_html, "Payment Verification")
        base_rev = self._extract_revenue_float(before_html)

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
        # 7. Already approved COD (payment_due) -> must NOT count in Payment Verification
        self._insert_order_with_optional_payment("G", "payment_verified", 2700.0, "cash", "payment_due", verified_by=1)

        mid_html = self.client.get("/admin/dashboard").data.decode("utf-8")
        self.assertEqual(self._extract_kpi_int(mid_html, "Total Orders"), base_total_orders + 7)
        self.assertEqual(self._extract_kpi_int(mid_html, "Payment Verification"), base_pv + 2)
        self.assertAlmostEqual(self._extract_revenue_float(mid_html), base_rev, places=2)

        # Payments workspace awaiting tab must show exact same count as dashboard KPI
        pay_html = self.client.get("/admin/payments?tab=awaiting").data.decode("utf-8")
        self.assertIn(f"Awaiting Verification ({base_pv + 2})", pay_html)

        # Approve QR submission -> KPI drops by 1, Total Revenue increases by 2600.00, order enters payment_verified
        self.client.post("/admin/payments", data={"action": "confirm_payment", "payment_id": pid_qr}, follow_redirects=True)
        after_qr_html = self.client.get("/admin/dashboard").data.decode("utf-8")
        self.assertEqual(self._extract_kpi_int(after_qr_html, "Payment Verification"), base_pv + 1)
        self.assertEqual(self._extract_kpi_int(after_qr_html, "Total Orders"), base_total_orders + 7)
        self.assertAlmostEqual(self._extract_revenue_float(after_qr_html), base_rev + 2600.0, places=2)

        # Reject COD submission -> KPI drops back to baseline, Total Revenue unchanged, order becomes payment_rejected
        self.client.post(
            "/admin/payments",
            data={"action": "reject_payment", "payment_id": pid_cod, "rejection_reason": "Unreachable number"},
            follow_redirects=True,
        )
        after_rej_html = self.client.get("/admin/dashboard").data.decode("utf-8")
        self.assertEqual(self._extract_kpi_int(after_rej_html, "Payment Verification"), base_pv)
        self.assertAlmostEqual(self._extract_revenue_float(after_rej_html), base_rev + 2600.0, places=2)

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

        # Cleanup verifies baseline Total Orders restored automatically by tearDown
        self.assertEqual(self._extract_kpi_int(self.client.get("/admin/dashboard").data.decode("utf-8"), "Total Orders"), base_total_orders + 8)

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
