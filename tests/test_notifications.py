"""Customer notification route tests with isolated database fixtures."""
import os
import sys
import unittest
import uuid

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from tests._bootstrap import ensure_test_database
ensure_test_database()

from app import app
from app.models import get_db


class TestCustomerNotificationsAndDashboard(unittest.TestCase):
    def setUp(self):
        self.app = app
        self.app.config["TESTING"] = True
        self.app.config["WTF_CSRF_ENABLED"] = False
        self.client = self.app.test_client()
        self.email = f"notification-test-{uuid.uuid4().hex}@example.com"
        conn = get_db()
        cur = conn.execute(
            """
            INSERT INTO users (name, email, phone, address, password_hash, role, is_active, is_verified)
            VALUES ('Notification Test', ?, '09170000000', 'Lipa City', 'test-hash', 'customer', 1, 1)
            """,
            (self.email,),
        )
        self.user_id = cur.lastrowid
        cur = conn.execute(
            """
            INSERT INTO orders (
                order_code, customer_id, recipient_name, phone, delivery_address,
                subtotal, delivery_fee, vat_amount, total_amount, order_status
            ) VALUES (?, ?, 'Notification Test', '09170000000', 'Lipa City', 2000, 0, 0, 2000, 'pending')
            """,
            (f"#NT-{uuid.uuid4().hex[:12]}", self.user_id),
        )
        self.order_id = cur.lastrowid
        self.notification_ids = []
        fixtures = [
            ("Order Submitted Successfully", "order"),
            ("Delivery Schedule Assigned", "schedule"),
            ("Delivery Schedule Proposed", "schedule"),
            ("Schedule Confirmed", "schedule"),
            ("Payment Submitted", "payment"),
            ("Payment Verified", "payment"),
            ("Ready for Dispatch", "delivery"),
            ("Order Delivered", "delivery"),
            ("Order Cancelled", "order"),
        ]
        for title, kind in fixtures:
            cur = conn.execute(
                """
                INSERT INTO notifications (user_id, order_id, title, message, notification_type, is_read)
                VALUES (?, ?, ?, ?, ?, 0)
                """,
                (self.user_id, self.order_id, title, "Test notification", kind),
            )
            self.notification_ids.append(cur.lastrowid)
        conn.commit()
        conn.close()
        self.set_session()

    def tearDown(self):
        conn = get_db()
        conn.execute("DELETE FROM notifications WHERE user_id = ?", (self.user_id,))
        conn.execute("DELETE FROM orders WHERE id = ?", (self.order_id,))
        conn.execute("DELETE FROM users WHERE id = ?", (self.user_id,))
        conn.commit()
        conn.close()

    def set_session(self):
        with self.client.session_transaction() as sess:
            sess["user_id"] = self.user_id
            sess["role"] = "customer"
            sess["user_name"] = "Notification Test"
            sess["user_email"] = self.email
            sess["_fresh"] = True

    def test_dashboard_clean_layout_and_navigation(self):
        resp = self.client.get("/customer/dashboard", follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/customer/catalog", resp.headers.get("Location", ""))

    def test_notifications_page_renders_with_required_elements(self):
        resp = self.client.get("/customer/notifications")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        for text in (
            "Notifications",
            "Stay updated on your orders and deliveries.",
            "All",
            "Unread",
            "Orders",
            "Schedules",
            "Payments",
            "Deliveries",
            "Order Submitted Successfully",
            "Delivery Schedule Assigned",
            "Payment Verified",
            "Order Delivered",
            "View order details",
            f"#NT-",
            "Need help with your delivery?",
            "Contact RML Support",
        ):
            self.assertIn(text, html)
        self.assertTrue(any(group in html for group in ("Earlier", "Today", "Yesterday")))

    def test_notifications_for_fixture_customer_and_order_filter(self):
        resp = self.client.get("/customer/notifications")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        for title in (
            "Order Submitted Successfully",
            "Delivery Schedule Proposed",
            "Schedule Confirmed",
            "Payment Submitted",
            "Ready for Dispatch",
            "Order Cancelled",
        ):
            self.assertIn(title, html)

        orders_resp = self.client.get("/customer/notifications?type=order")
        self.assertEqual(orders_resp.status_code, 200)
        order_html = orders_resp.get_data(as_text=True)
        self.assertIn("Order Submitted Successfully", order_html)
        self.assertNotIn("Payment Submitted", order_html)

    def test_notification_mark_read_and_mark_all_read(self):
        first_id = self.notification_ids[0]
        resp_read = self.client.post(
            f"/customer/notifications/{first_id}/read", follow_redirects=True
        )
        self.assertEqual(resp_read.status_code, 200)
        resp_all = self.client.post(
            "/customer/notifications/mark-all-read", follow_redirects=True
        )
        self.assertEqual(resp_all.status_code, 200)

        conn = get_db()
        unread_count = conn.execute(
            "SELECT COUNT(*) FROM notifications WHERE user_id = ? AND is_read = 0",
            (self.user_id,),
        ).fetchone()[0]
        conn.close()
        self.assertEqual(unread_count, 0)


if __name__ == "__main__":
    unittest.main()
