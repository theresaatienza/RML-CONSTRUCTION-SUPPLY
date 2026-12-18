import sys
import os
import shutil
import tempfile
import unittest
import sqlite3
import re

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tests._bootstrap import ensure_test_database
ensure_test_database()

import config as config_module
import app.models.database as db_module
from app import app
from app.models import get_db, init_db
from werkzeug.security import generate_password_hash, check_password_hash


class CustomerPortalComprehensiveTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_db_url = os.environ.get("DATABASE_URL", "")
        cls._orig_cfg_url = config_module.Config.DATABASE_URL
        cls._orig_db_path = db_module.DB_PATH
        cls._orig_cfg_path = config_module.Config.DATABASE_PATH

        cls._tmpdir = tempfile.mkdtemp(prefix="rml_cust_portal_test_")
        cls._tmp_db = os.path.join(cls._tmpdir, "test_rml.db")
        os.environ["DATABASE_URL"] = ""
        config_module.Config.DATABASE_URL = ""
        config_module.Config.DATABASE_PATH = cls._tmp_db
        db_module.DB_PATH = cls._tmp_db
        db_module._PG_POOL = None
        init_db(seed_demo=True)

    @classmethod
    def tearDownClass(cls):
        os.environ["DATABASE_URL"] = cls._orig_db_url
        config_module.Config.DATABASE_URL = cls._orig_cfg_url
        config_module.Config.DATABASE_PATH = cls._orig_cfg_path
        db_module.DB_PATH = cls._orig_db_path
        shutil.rmtree(cls._tmpdir, ignore_errors=True)

    def setUp(self):
        self.app = app
        self.app.config["TESTING"] = True
        self.app.config["WTF_CSRF_ENABLED"] = False
        self.client = self.app.test_client()

    def login_as(self, identifier, password):
        return self.client.post("/login", data={"identifier": identifier, "password": password}, follow_redirects=True)

    def set_session(self, user_id=None, role="customer", user_name=None, user_email=None):
        if user_id is None and role == "customer":
            row = self._get_active_customer()
            if row:
                user_id = row["id"]
                user_name = user_name or row["name"]
                user_email = user_email or row["email"]
        with self.client.session_transaction() as sess:
            sess["user_id"] = user_id or 4
            sess["role"] = role
            sess["user_name"] = user_name or "Customer"
            sess["user_email"] = user_email or "customer@rml.com"
            sess["_fresh"] = True

    def _get_active_customer(self, preferred_email="customer@rml.com"):
        conn = get_db()
        row = conn.execute(
            "SELECT id, name, email FROM users WHERE role = 'customer' AND is_active = 1 AND LOWER(email) = ?",
            (preferred_email.lower(),),
        ).fetchone()
        if not row:
            row = conn.execute(
                "SELECT id, name, email FROM users WHERE role = 'customer' AND is_active = 1 ORDER BY id LIMIT 1"
            ).fetchone()
        conn.close()
        return row

    def test_01_customer_login_and_logout(self):
        """1. Customer login and logout with proper session handling."""
        # Valid login with registered customer (Santos Residence)
        resp = self.login_as("santos@example.com", "customer123")
        self.assertEqual(resp.status_code, 200)
        html = resp.data.decode("utf-8")
        self.assertIn("Product Catalog - RML Construction Supply", html)
        self.assertIn("Santos Residence", html)
        self.assertNotIn("Lipa City Distribution Hub", html)
        self.assertNotIn("Monitor your orders, check admin delivery schedules", html)

        conn = get_db()
        santos = conn.execute("SELECT id FROM users WHERE LOWER(email) = 'santos@example.com'").fetchone()
        conn.close()

        # Session verification
        with self.client.session_transaction() as sess:
            self.assertEqual(sess.get("role"), "customer")
            self.assertEqual(sess.get("user_id"), santos["id"])

        # Logout
        resp_logout = self.client.get("/logout", follow_redirects=True)
        self.assertEqual(resp_logout.status_code, 200)
        with self.client.session_transaction() as sess:
            self.assertNotIn("user_id", sess)

    def test_02_dashboard_overview_and_statistics(self):
        """2. Legacy customer dashboard redirects to the product catalog."""
        self.set_session(role="customer")
        resp = self.client.get("/customer/dashboard", follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/customer/catalog", resp.headers.get("Location", ""))
        catalog = self.client.get("/customer/catalog")
        self.assertEqual(catalog.status_code, 200)
        self.assertIn("Construction Materials", catalog.data.decode("utf-8"))

        catalog_html = catalog.data.decode("utf-8")
        self.assertIn("Construction Materials", catalog_html)
        self.assertIn("/customer/cart", catalog_html)
        self.assertNotIn("CUSTOMER PORTAL", catalog_html)

    def test_03_product_browsing_and_searching(self):
        """3. Product browsing and searching."""
        self.set_session(role="customer")
        resp = self.client.get("/customer/catalog")
        self.assertEqual(resp.status_code, 200)
        html = resp.data.decode("utf-8")
        self.assertIn("Construction Materials", html)

        # Search for thinner
        resp_search = self.client.get("/customer/catalog?q=Thinner")
        self.assertEqual(resp_search.status_code, 200)
        self.assertIn(b"Thinner", resp_search.data)

    def test_04_cart_management(self):
        """4. Adding, changing quantities, and removing cart items with database-backed isolation."""
        cust = self._get_active_customer()
        cid = cust["id"]
        self.set_session(user_id=cid, role="customer", user_name=cust["name"], user_email=cust["email"])

        conn = get_db()
        conn.execute("DELETE FROM cart_items WHERE user_id = ?", (cid,))
        conn.commit()
        prod = conn.execute(
            """
            SELECT p.id, p.name, p.price, p.stock_quantity
            FROM products p
            WHERE p.is_active = 1 AND p.stock_quantity >= 10
            ORDER BY p.id LIMIT 1
            """
        ).fetchone()
        prod2 = conn.execute(
            """
            SELECT p.id, p.name, p.price, p.stock_quantity
            FROM products p
            WHERE p.is_active = 1 AND p.stock_quantity >= 10 AND p.id != ?
            ORDER BY p.id LIMIT 1
            """,
            (prod["id"],),
        ).fetchone()
        conn.close()
        self.assertIsNotNone(prod, "Expected at least one active in-stock product.")
        self.assertIsNotNone(prod2, "Expected at least two active in-stock products.")
        pid = prod["id"]
        pid2 = prod2["id"]

        # Step 1: Empty cart view verification
        resp_empty = self.client.get("/customer/cart")
        self.assertEqual(resp_empty.status_code, 200)
        html_empty = resp_empty.data.decode("utf-8")
        self.assertIn("Your shopping cart is empty.", html_empty)
        self.assertIn("Browse our catalog and add construction materials to get started.", html_empty)
        self.assertIn("Browse Materials Catalog", html_empty)

        # Step 2: Add item (active stock)
        resp_add = self.client.post("/customer/cart/add", data={"product_id": pid, "quantity": 2}, follow_redirects=True)
        self.assertEqual(resp_add.status_code, 200)

        # Verify database record in cart_items
        conn = get_db()
        db_items = conn.execute("SELECT * FROM cart_items WHERE user_id = ?", (cid,)).fetchall()
        self.assertEqual(len(db_items), 1)
        self.assertEqual(db_items[0]["product_id"], pid)
        self.assertEqual(db_items[0]["quantity"], 2)
        cart_item_id = db_items[0]["id"]
        conn.close()

        # Step 3: Add the same item again (quantity +3) -> Should update existing row without duplicates
        resp_add_again = self.client.post("/customer/cart/add", data={"product_id": pid, "quantity": 3}, follow_redirects=True)
        self.assertEqual(resp_add_again.status_code, 200)

        conn = get_db()
        db_items = conn.execute("SELECT * FROM cart_items WHERE user_id = ?", (cid,)).fetchall()
        self.assertEqual(len(db_items), 1, "Duplicate row created instead of updating quantity")
        self.assertEqual(db_items[0]["quantity"], 5)
        conn.close()

        # Step 4: Verify Cart page displays the item, price, subtotals, shipping fee, and ₱2,000 minimum notice
        resp_cart = self.client.get("/customer/cart")
        self.assertEqual(resp_cart.status_code, 200)
        html_cart = resp_cart.data.decode("utf-8")
        self.assertIn(prod["name"], html_cart)
        self.assertIn("Selected Materials", html_cart)
        self.assertIn("Estimated Shipping Fee", html_cart)
        self.assertIn("Minimum Order", html_cart)

        # Step 5: Update quantity via cart_update
        resp_update = self.client.post("/customer/cart/update", data={"cart_item_id": cart_item_id, "quantity": 3}, follow_redirects=True)
        self.assertEqual(resp_update.status_code, 200)
        conn = get_db()
        db_item = conn.execute("SELECT quantity FROM cart_items WHERE id = ?", (cart_item_id,)).fetchone()
        self.assertEqual(db_item["quantity"], 3)
        conn.close()

        # Step 6: Customer Isolation check
        # Switch session to another customer - Cart must be empty and unable to see or modify first customer's cart
        other = self._get_active_customer("santos@example.com")
        if other and other["id"] == cid:
            other = self._get_active_customer("mendoza@example.com")
        self.set_session(user_id=other["id"], role="customer", user_name=other["name"], user_email=other["email"])
        resp_user5_cart = self.client.get("/customer/cart")
        self.assertEqual(resp_user5_cart.status_code, 200)
        self.assertIn("Your shopping cart is empty.", resp_user5_cart.data.decode("utf-8"))

        # User 5 cannot update or delete User 7's cart item
        self.client.post("/customer/cart/update", data={"cart_item_id": cart_item_id, "quantity": 99}, follow_redirects=True)
        self.client.post(f"/customer/cart/remove/{cart_item_id}", follow_redirects=True)
        conn = get_db()
        user7_item = conn.execute("SELECT quantity FROM cart_items WHERE id = ?", (cart_item_id,)).fetchone()
        self.assertIsNotNone(user7_item, "Cross-customer deletion occurred!")
        self.assertEqual(user7_item["quantity"], 3, "Cross-customer modification occurred!")
        conn.close()

        # Switch back to primary customer
        self.set_session(user_id=cid, role="customer", user_name=cust["name"], user_email=cust["email"])

        # Step 7: Remove item via /customer/cart/remove/<id>
        resp_remove = self.client.post(f"/customer/cart/remove/{cart_item_id}", follow_redirects=True)
        self.assertEqual(resp_remove.status_code, 200)
        conn = get_db()
        remaining = conn.execute("SELECT COUNT(*) FROM cart_items WHERE user_id = ?", (cid,)).fetchone()[0]
        self.assertEqual(remaining, 0)
        conn.close()

        # Step 8: Clear Cart test
        # Add two items
        self.client.post("/customer/cart/add", data={"product_id": pid, "quantity": 1}, follow_redirects=True)
        self.client.post("/customer/cart/add", data={"product_id": pid2, "quantity": 2}, follow_redirects=True)
        conn = get_db()
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM cart_items WHERE user_id = ?", (cid,)).fetchone()[0], 2)
        conn.close()

        # Post to clear cart
        resp_clear = self.client.post("/customer/cart/clear", follow_redirects=True)
        self.assertEqual(resp_clear.status_code, 200)
        conn = get_db()
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM cart_items WHERE user_id = ?", (cid,)).fetchone()[0], 0)
        conn.close()

    def test_05_checkout_and_order_submission(self):
        """5. Checkout and order submission with empty cart guard and post-submission cart clearing."""
        cust = self._get_active_customer()
        cid = cust["id"]
        self.set_session(user_id=cid, role="customer", user_name=cust["name"], user_email=cust["email"])

        conn = get_db()
        conn.execute("DELETE FROM cart_items WHERE user_id = ?", (cid,))
        conn.commit()
        prod = conn.execute(
            """
            SELECT p.id, p.name, p.price, p.stock_quantity
            FROM products p
            WHERE p.is_active = 1 AND p.price >= 100 AND p.stock_quantity >= 25
            ORDER BY p.price DESC LIMIT 1
            """
        ).fetchone()
        conn.close()
        self.assertIsNotNone(prod)
        pid = prod["id"]
        orig_stock = prod["stock_quantity"]
        qty_needed = max(1, int(2000 // float(prod["price"])) + 1)

        # Step 1: Empty cart access to checkout should redirect to cart
        resp_empty_checkout = self.client.get("/customer/checkout", follow_redirects=True)
        self.assertEqual(resp_empty_checkout.status_code, 200)
        self.assertIn("Your shopping cart is empty", resp_empty_checkout.data.decode("utf-8"))

        # Step 2: Add product meeting >= ₱2,000 minimum subtotal
        self.client.post("/customer/cart/add", data={"product_id": pid, "quantity": qty_needed}, follow_redirects=True)

        # Step 3: Checkout page should now render properly with order review
        resp_checkout_get = self.client.get("/customer/checkout")
        self.assertEqual(resp_checkout_get.status_code, 200)
        html_checkout = resp_checkout_get.data.decode("utf-8")
        self.assertIn("Delivery &amp; Site Details", html_checkout)
        self.assertIn("Order Review", html_checkout)
        self.assertIn(prod["name"], html_checkout)
        self.assertIn("Submit Order for Scheduling", html_checkout)

        test_order_id = None
        try:
            # Step 4: Submit checkout
            resp = self.client.post("/customer/checkout", data={
                "recipient_name": "Test Suite Recipient",
                "phone": "09171234567",
                "delivery_address": "Brgy. Marawoy, Lipa City, Batangas",
                "special_instructions": "Gate 2 test delivery"
            }, follow_redirects=True)
            self.assertEqual(resp.status_code, 200)

            # Step 5: Verify cart in DB was emptied after order placement
            conn = get_db()
            cart_after = conn.execute("SELECT COUNT(*) FROM cart_items WHERE user_id = ?", (cid,)).fetchone()[0]
            self.assertEqual(cart_after, 0, "Cart was not cleared after successful checkout!")

            # Find created test order
            row = conn.execute("SELECT id, order_code, customer_id FROM orders WHERE recipient_name = 'Test Suite Recipient' ORDER BY id DESC LIMIT 1").fetchone()
            self.assertIsNotNone(row)
            test_order_id = row["id"]
            self.assertEqual(row["customer_id"], cid)

            # Check that an order notification was generated
            notif = conn.execute("SELECT * FROM notifications WHERE order_id = ?", (test_order_id,)).fetchone()
            self.assertIsNotNone(notif)
            self.assertEqual(notif["user_id"], cid)
            conn.close()

        finally:
            # Clean up test order and restore exact product stock to keep database pristine
            conn = get_db()
            if test_order_id:
                conn.execute("DELETE FROM order_items WHERE order_id = ?", (test_order_id,))
                conn.execute("DELETE FROM deliveries WHERE order_id = ?", (test_order_id,))
                conn.execute("DELETE FROM payments WHERE order_id = ?", (test_order_id,))
                conn.execute("DELETE FROM notifications WHERE order_id = ?", (test_order_id,))
                conn.execute("DELETE FROM inventory_logs WHERE remarks LIKE ?", (f"%{test_order_id}%",))
                conn.execute("DELETE FROM orders WHERE id = ?", (test_order_id,))
            conn.execute("UPDATE products SET stock_quantity = ? WHERE id = ?", (orig_stock, pid))
            conn.commit()
            conn.close()

    def test_06_and_07_viewing_order_history_and_details(self):
        """6 & 7. Viewing personal order history, details, and statuses."""
        conn = get_db()
        order = conn.execute(
            """
            SELECT o.id, o.order_code, o.customer_id, u.name, u.email
            FROM orders o
            JOIN users u ON o.customer_id = u.id
            WHERE u.role = 'customer' AND u.is_active = 1
            ORDER BY o.id DESC LIMIT 1
            """
        ).fetchone()
        conn.close()
        self.assertIsNotNone(order, "Expected seeded customer order history.")
        self.set_session(user_id=order["customer_id"], role="customer", user_name=order["name"], user_email=order["email"])

        # My Orders page
        resp = self.client.get("/customer/orders")
        self.assertEqual(resp.status_code, 200)
        html = resp.data.decode("utf-8")
        self.assertIn("My Orders", html)
        self.assertIn("Payment Method", html)
        self.assertIn("Payment Status", html)
        self.assertIn("Delivery Schedule", html)
        self.assertIn("Details", html)

        # Order tracking / details view is associated with the selected customer order.
        resp_details = self.client.get(f"/customer/orders/{order['id']}/tracking")
        self.assertEqual(resp_details.status_code, 200)
        self.assertIn(b"Order Details &amp; Tracking", resp_details.data)
        self.assertIn(b"Payment Information", resp_details.data)
        self.assertIn(b"Delivery Information", resp_details.data)

    def test_08_delivery_tracking_overview(self):
        """8. Legacy delivery tracking entry redirects into the My Orders module."""
        self.set_session(role="customer")
        resp = self.client.get("/customer/tracking", follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/customer/orders", resp.headers.get("Location", ""))
        orders = self.client.get("/customer/orders")
        self.assertEqual(orders.status_code, 200)
        self.assertIn("Payment Method", orders.data.decode("utf-8"))

    def test_09_notifications_and_mark_as_read(self):
        """9. Receiving notifications and marking as read."""
        cust = self._get_active_customer()
        cid = cust["id"]
        self.set_session(user_id=cid, role="customer", user_name=cust["name"], user_email=cust["email"])
        # Notifications page loads
        resp = self.client.get("/customer/notifications")
        self.assertEqual(resp.status_code, 200)
        html = resp.data.decode("utf-8")
        self.assertIn("Notifications", html)
        self.assertIn("Stay updated on your orders and deliveries.", html)

        conn = get_db()
        created_temp_id = None
        notifs = conn.execute("SELECT id, is_read FROM notifications WHERE user_id = ?", (cid,)).fetchall()
        if not notifs:
            cur = conn.execute(
                "INSERT INTO notifications (user_id, title, message, notification_type, is_read) VALUES (?, ?, ?, 'general', 0)",
                (cid, "Test Notification", "Audit check notification"),
            )
            conn.commit()
            created_temp_id = cur.lastrowid
            notifs = conn.execute("SELECT id, is_read FROM notifications WHERE user_id = ?", (cid,)).fetchall()
        try:
            self.assertTrue(len(notifs) > 0)
            target_notif = notifs[0]

            # Mark single notification as read
            resp_read = self.client.post(f"/customer/notifications/{target_notif['id']}/read", follow_redirects=True)
            self.assertEqual(resp_read.status_code, 200)

            # Mark all as read
            resp_all = self.client.post("/customer/notifications/mark-all-read", follow_redirects=True)
            self.assertEqual(resp_all.status_code, 200)
            unread = conn.execute("SELECT COUNT(*) FROM notifications WHERE user_id = ? AND is_read = 0", (cid,)).fetchone()[0]
            self.assertEqual(unread, 0)
        finally:
            if created_temp_id:
                conn.execute("DELETE FROM notifications WHERE id = ?", (created_temp_id,))
                conn.commit()
            conn.close()

    def test_10_settings_profile_update(self):
        """10. Editing profile information through Settings only."""
        # Test on Santos Residence (user_id=5)
        self.set_session(user_id=5, role="customer", user_name="Santos Residence", user_email="santos@example.com")

        # Access Settings page
        resp = self.client.get("/customer/settings")
        self.assertEqual(resp.status_code, 200)
        self.assertIn(b"Account Settings &amp; Security", resp.data)

        # Also verify /customer/profile works as an alias
        resp_profile = self.client.get("/customer/profile")
        self.assertEqual(resp_profile.status_code, 200)
        self.assertIn(b"Account Settings &amp; Security", resp_profile.data)

        # Update profile with valid data
        resp_update = self.client.post("/customer/settings", data={
            "action": "update_settings",
            "name": "Santos Residence Updated",
            "email": "santos@example.com",
            "phone": "09175550128",
            "address": "Lot 12, Purok 3, Brgy. Tambo, Lipa City, Batangas"
        }, follow_redirects=True)
        self.assertEqual(resp_update.status_code, 200)
        self.assertIn(b"updated successfully", resp_update.data)

        conn = get_db()
        user = conn.execute("SELECT name FROM users WHERE id = 5").fetchone()
        self.assertEqual(user["name"], "Santos Residence Updated")

        # Restore original name
        conn.execute("UPDATE users SET name = 'Santos Residence' WHERE id = 5")
        conn.commit()
        conn.close()

    def test_11_settings_password_change(self):
        """11. Changing passwords through Settings with strict validation."""
        # Test password changes on Santos Residence (user_id=5) whose initial password is customer123
        self.set_session(user_id=5, role="customer", user_name="Santos Residence", user_email="santos@example.com")

        # Wrong current password
        resp_wrong = self.client.post("/customer/settings", data={
            "action": "change_password",
            "current_password": "WrongPassword123!",
            "new_password": "NewSecurePassword123!",
            "confirm_password": "NewSecurePassword123!"
        }, follow_redirects=True)
        self.assertIn(b"Current password is incorrect", resp_wrong.data)

        # Short password (< 8 chars)
        resp_short = self.client.post("/customer/settings", data={
            "action": "change_password",
            "current_password": "customer123",
            "new_password": "Short!",
            "confirm_password": "Short!"
        }, follow_redirects=True)
        self.assertIn(b"Password must be at least 8 characters", resp_short.data)

        # Successful password update
        resp_ok = self.client.post("/customer/settings", data={
            "action": "change_password",
            "current_password": "customer123",
            "new_password": "RmlCustomer2026!",
            "confirm_password": "RmlCustomer2026!"
        }, follow_redirects=True)
        self.assertIn(b"Password updated successfully", resp_ok.data)

        # Verify new password is valid in DB
        conn = get_db()
        user = conn.execute("SELECT password_hash FROM users WHERE id = 5").fetchone()
        self.assertTrue(check_password_hash(user["password_hash"], "RmlCustomer2026!"))

        # Restore password back to customer123
        conn.execute("UPDATE users SET password_hash = ? WHERE id = 5", (generate_password_hash("customer123"),))
        conn.commit()
        conn.close()

    def test_12_prevent_cross_customer_access(self):
        """12. Preventing customers from accessing other customers' information."""
        cust_a = self._get_active_customer("customer@rml.com")
        conn = get_db()
        other_order = conn.execute(
            "SELECT id FROM orders WHERE customer_id != ? ORDER BY id LIMIT 1",
            (cust_a["id"],),
        ).fetchone()
        conn.close()
        self.assertIsNotNone(other_order)
        self.set_session(user_id=cust_a["id"], role="customer", user_name=cust_a["name"], user_email=cust_a["email"])

        # Attempt to access another customer's order tracking
        resp = self.client.get(f"/customer/orders/{other_order['id']}/tracking", follow_redirects=True)
        html = resp.data.decode("utf-8")
        self.assertIn("Unauthorized access", html)

        # Attempt to access another customer's payment
        resp_pay = self.client.get(f"/customer/payment/{other_order['id']}", follow_redirects=True)
        html_pay = resp_pay.data.decode("utf-8")
        self.assertIn("Unauthorized access", html_pay)

    def test_13_prevent_customer_access_to_admin_and_driver(self):
        """13. Preventing customers from accessing Admin and Driver pages."""
        self.set_session(role="customer")

        # Attempt Admin Dashboard
        resp_admin = self.client.get("/admin/dashboard", follow_redirects=True)
        html_admin = resp_admin.data.decode("utf-8")
        self.assertIn("Access denied", html_admin)

        # Attempt Driver Dashboard
        resp_driver = self.client.get("/driver/dashboard", follow_redirects=True)
        html_driver = resp_driver.data.decode("utf-8")
        self.assertIn("Access denied", html_driver)

    def test_14_cart_distinct_product_counting(self):
        """14. Cart badge and Selected Materials count distinct products, not total unit quantity."""
        from app.services.cart_service import get_customer_cart_details

        cust = self._get_active_customer()
        cid = cust["id"]
        self.set_session(user_id=cid, role="customer", user_name=cust["name"], user_email=cust["email"])

        conn = get_db()
        conn.execute("DELETE FROM cart_items WHERE user_id = ?", (cid,))
        conn.commit()
        prods = conn.execute(
            """
            SELECT p.id, p.name, p.price, p.stock_quantity
            FROM products p
            WHERE p.is_active = 1 AND p.stock_quantity >= 60
            ORDER BY p.id LIMIT 3
            """
        ).fetchall()
        # Fetch effective unit price (first available variation price if product has variations, else base price)
        def _eff_price(p_row):
            v = conn.execute(
                "SELECT price FROM product_variations WHERE product_id = ? AND is_available = 1 ORDER BY id LIMIT 1",
                (p_row["id"],),
            ).fetchone()
            return float(v["price"] if v else p_row["price"])
        p1, p2, p3 = prods[0], prods[1], prods[2]
        pr1, pr2, pr3 = _eff_price(p1), _eff_price(p2), _eff_price(p3)
        conn.close()
        self.assertEqual(len(prods), 3, "Expected at least 3 active products with >= 60 stock.")
        sub1 = f"{50 * pr1:,.2f}"
        sub3 = f"{50 * pr1 + 10 * pr2 + 5 * pr3:,.2f}"

        try:
            # Scenario 1: 1 product with quantity 50 -> cart badge = 1
            self.client.post("/customer/cart/add", data={"product_id": p1["id"], "quantity": 50}, follow_redirects=True)

            resp_cart = self.client.get("/customer/cart")
            html_cart = resp_cart.data.decode("utf-8")
            self.assertEqual(resp_cart.status_code, 200)
            self.assertIn("Selected Materials (1)", html_cart)
            self.assertIn("1 item (50 total units", html_cart)
            self.assertIn(sub1, html_cart)

            resp_catalog = self.client.get("/customer/catalog")
            self.assertIn("Cart (1)", resp_catalog.data.decode("utf-8"))

            resp_landing = self.client.get("/", follow_redirects=True)
            self.assertEqual(resp_landing.status_code, 200)
            self.assertIn("Cart (1)", resp_landing.data.decode("utf-8"))

            # Scenario 2: 3 distinct products (qty 50, 10, 5) -> cart badge = 3 (not 65)
            self.client.post("/customer/cart/add", data={"product_id": p2["id"], "quantity": 10}, follow_redirects=True)
            self.client.post("/customer/cart/add", data={"product_id": p3["id"], "quantity": 5}, follow_redirects=True)

            resp_cart = self.client.get("/customer/cart")
            html_cart = resp_cart.data.decode("utf-8")
            self.assertIn("Selected Materials (3)", html_cart)
            self.assertIn("3 items (65 total units", html_cart)
            self.assertIn(sub3, html_cart)

            resp_catalog = self.client.get("/customer/catalog")
            self.assertIn("Cart (3)", resp_catalog.data.decode("utf-8"))

            # Scenario 3: Adding an existing product again merges quantity without creating duplicate DB row
            self.client.post("/customer/cart/add", data={"product_id": p1["id"], "quantity": 5}, follow_redirects=True)
            conn = get_db()
            rows_p1 = conn.execute(
                "SELECT id, quantity FROM cart_items WHERE user_id = ? AND product_id = ?", (cid, p1["id"])
            ).fetchall()
            rows_p2 = conn.execute(
                "SELECT id, quantity FROM cart_items WHERE user_id = ? AND product_id = ?", (cid, p2["id"])
            ).fetchone()
            self.assertEqual(len(rows_p1), 1)
            self.assertEqual(rows_p1[0]["quantity"], 55)

            with self.app.test_request_context():
                details_before = get_customer_cart_details(conn, cid)
            conn.close()
            self.assertEqual(details_before["distinct_items_count"], 3)
            self.assertEqual(details_before["total_items_count"], 70)

            # Scenario 4: Increasing/decreasing quantity keeps badge = 3 while updating financials
            self.client.post(
                "/customer/cart/update",
                data={"cart_item_id": rows_p2["id"], "quantity": 20},
                follow_redirects=True,
            )
            conn = get_db()
            with self.app.test_request_context():
                details_after_qty = get_customer_cart_details(conn, cid)
            conn.close()
            self.assertEqual(details_after_qty["distinct_items_count"], 3)
            self.assertEqual(details_after_qty["total_items_count"], 80)
            self.assertGreater(details_after_qty["subtotal"], details_before["subtotal"])
            self.assertGreater(details_after_qty["total_amount"], details_before["total_amount"])

            resp_catalog = self.client.get("/customer/catalog")
            self.assertIn("Cart (3)", resp_catalog.data.decode("utf-8"))

            # Scenario 5: Removing 1 product decreases cart count from 3 -> 2
            self.client.post(f"/customer/cart/remove/{rows_p2['id']}", follow_redirects=True)
            resp_cart_after = self.client.get("/customer/cart")
            html_after = resp_cart_after.data.decode("utf-8")
            self.assertIn("Selected Materials (2)", html_after)

            resp_catalog_after = self.client.get("/customer/catalog")
            self.assertIn("Cart (2)", resp_catalog_after.data.decode("utf-8"))
        finally:
            conn = get_db()
            conn.execute("DELETE FROM cart_items WHERE user_id = ?", (cid,))
            conn.commit()
            conn.close()


if __name__ == "__main__":
    unittest.main()
