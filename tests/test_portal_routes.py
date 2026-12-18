import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tests._bootstrap import ensure_test_database
ensure_test_database()

from app import app
from app.models import get_db


class TestPortalRoutes(unittest.TestCase):
    def setUp(self):
        self.app = app
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()

    def test_admin_and_driver_portal_routes(self):
        conn = get_db()
        try:
            admin_user = conn.execute("SELECT id, name FROM users WHERE role = 'admin' AND is_active = 1 ORDER BY id LIMIT 1").fetchone()
            driver_user = conn.execute("SELECT id, name FROM users WHERE role = 'driver' AND is_active = 1 ORDER BY id LIMIT 1").fetchone()
        finally:
            conn.close()

        self.assertIsNotNone(admin_user)
        self.assertIsNotNone(driver_user)

        with self.client.session_transaction() as sess:
            sess["user_id"] = admin_user["id"]
            sess["role"] = "admin"
            sess["user_name"] = admin_user["name"]
            sess["_fresh"] = True

        admin_routes = [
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
        for r in admin_routes:
            resp = self.client.get(r)
            self.assertEqual(resp.status_code, 200, f"Failed: {r} -> {resp.status_code}")

        with self.client.session_transaction() as sess:
            sess["user_id"] = driver_user["id"]
            sess["role"] = "driver"
            sess["user_name"] = driver_user["name"]
            sess["_fresh"] = True

        driver_routes = [
            "/driver/dashboard",
            "/driver/schedule",
        ]
        for r in driver_routes:
            resp = self.client.get(r)
            self.assertEqual(resp.status_code, 200, f"Failed: {r} -> {resp.status_code}")


if __name__ == "__main__":
    unittest.main()
