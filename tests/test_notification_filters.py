"""Exercise customer notification filters with a test-owned account."""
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


class TestNotificationFilters(unittest.TestCase):
    def setUp(self):
        app.config["TESTING"] = True
        app.config["WTF_CSRF_ENABLED"] = False
        self.client = app.test_client()
        self.email = f"notification-filter-{uuid.uuid4().hex}@example.com"
        conn = get_db()
        cur = conn.execute(
            """
            INSERT INTO users (name, email, phone, address, password_hash, role, is_active, is_verified)
            VALUES ('Notification Filter Test', ?, '09170000001', 'Lipa City', 'test-hash', 'customer', 1, 1)
            """,
            (self.email,),
        )
        self.user_id = cur.lastrowid
        types = ("order", "schedule", "payment", "delivery")
        self.notification_ids = []
        for kind in types:
            cur = conn.execute(
                "INSERT INTO notifications (user_id, title, message, notification_type, is_read) VALUES (?, ?, ?, ?, 0)",
                (self.user_id, f"{kind.title()} fixture", "Test notification", kind),
            )
            self.notification_ids.append(cur.lastrowid)
        conn.commit()
        conn.close()
        with self.client.session_transaction() as sess:
            sess["user_id"] = self.user_id
            sess["role"] = "customer"
            sess["user_name"] = "Notification Filter Test"
            sess["_fresh"] = True

    def tearDown(self):
        conn = get_db()
        conn.execute("DELETE FROM notifications WHERE user_id = ?", (self.user_id,))
        conn.execute("DELETE FROM users WHERE id = ?", (self.user_id,))
        conn.commit()
        conn.close()

    def test_all_supported_notification_filters_render(self):
        for filter_type in ("", "unread", "order", "schedule", "payment", "delivery"):
            url = "/customer/notifications" + (f"?type={filter_type}" if filter_type else "")
            with self.subTest(filter_type=filter_type or "all"):
                resp = self.client.get(url)
                self.assertEqual(resp.status_code, 200)
                html = resp.get_data(as_text=True)
                self.assertIn("Stay updated on your orders and deliveries.", html)
                self.assertIn("Need help with your delivery?", html)
                self.assertIn("Contact RML Support", html)
                if filter_type in ("order", "schedule", "payment", "delivery"):
                    self.assertIn(f"{filter_type.title()} fixture", html)
                    for other in set(("Order", "Schedule", "Payment", "Delivery")) - {filter_type.title()}:
                        self.assertNotIn(f"{other} fixture", html)


if __name__ == "__main__":
    unittest.main()
