import json
import os
import sqlite3
import shutil
import sys
import tempfile
import threading
import unittest
import uuid
from werkzeug.security import generate_password_hash

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tests._bootstrap import ensure_test_database
ensure_test_database()

import config as config_module
import app.models.database as db_module
from app import app
from app.models import get_db, init_db, deduct_order_inventory


class SecurityAndValidationAuditTest(unittest.TestCase):
    """
    Isolated automated security, RBAC/IDOR, GPS privacy, stock validation,
    and concurrency test suite (zero production Supabase touches).
    """

    @classmethod
    def setUpClass(cls):
        cls._orig_db_url = os.environ.get("DATABASE_URL", "")
        cls._orig_cfg_url = config_module.Config.DATABASE_URL
        cls._orig_db_path = db_module.DB_PATH
        cls._orig_cfg_path = config_module.Config.DATABASE_PATH

        cls._tmpdir = tempfile.mkdtemp(prefix="rml_security_audit_")
        cls._tmp_db = os.path.join(cls._tmpdir, "security_audit.db")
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

    def _client_for(self, user_id=None, role=None, name="Test User", email="test@example.com"):
        client = self.app.test_client()
        if user_id is not None:
            with client.session_transaction() as sess:
                sess["user_id"] = user_id
                sess["role"] = role
                sess["user_name"] = name
                sess["user_email"] = email
                sess["_fresh"] = True
        return client

    def _create_inventory_deduction_fixture(self, stock, quantity):
        conn = get_db()
        customer = conn.execute(
            "SELECT id FROM users WHERE role = 'customer' AND is_active = 1 ORDER BY id LIMIT 1"
        ).fetchone()
        category = conn.execute("SELECT id FROM categories ORDER BY id LIMIT 1").fetchone()
        product_cur = conn.execute(
            """
            INSERT INTO products (category_id, name, unit, price, stock_quantity, low_stock_threshold, is_active)
            VALUES (?, ?, 'piece', 100.0, ?, 1, 1)
            """,
            (category["id"], f"Deduction Concurrency {uuid.uuid4().hex}"[:80], stock),
        )
        product_id = product_cur.lastrowid
        order_code = f"#DED-{uuid.uuid4().hex[:16]}"
        order_cur = conn.execute(
            """
            INSERT INTO orders (
                order_code, customer_id, recipient_name, phone, delivery_address,
                subtotal, delivery_fee, vat_amount, total_amount, order_status,
                stock_deducted, stock_restored
            ) VALUES (?, ?, 'Concurrency Buyer', '09170000000', 'Lipa City', ?, 0, 0, ?, 'pending', 0, 0)
            """,
            (order_code, customer["id"], 100.0 * quantity, 100.0 * quantity),
        )
        order_id = order_cur.lastrowid
        conn.execute(
            "INSERT INTO order_items (order_id, product_id, quantity, unit_price, subtotal) VALUES (?, ?, ?, 100.0, ?)",
            (order_id, product_id, quantity, 100.0 * quantity),
        )
        conn.commit()
        conn.close()
        return product_id, order_id

    def test_10_order_inventory_deduction_is_claimed_once_when_repeated(self):
        product_id, order_id = self._create_inventory_deduction_fixture(stock=10, quantity=3)
        conn = get_db()
        self.assertTrue(deduct_order_inventory(conn, order_id))
        conn.commit()
        self.assertFalse(deduct_order_inventory(conn, order_id))
        conn.commit()

        stock = conn.execute("SELECT stock_quantity FROM products WHERE id = ?", (product_id,)).fetchone()[0]
        logs = conn.execute(
            "SELECT COUNT(*) FROM inventory_logs WHERE product_id = ? AND movement_type = 'stock_out'",
            (product_id,),
        ).fetchone()[0]
        conn.close()
        self.assertEqual(stock, 7)
        self.assertEqual(logs, 1)

    def test_11_concurrent_attempts_claim_one_order_at_most_once(self):
        product_id, order_id = self._create_inventory_deduction_fixture(stock=10, quantity=3)
        barrier = threading.Barrier(2)
        outcomes = []
        outcomes_lock = threading.Lock()

        def attempt_deduction():
            conn = get_db()
            try:
                barrier.wait(timeout=5)
                result = deduct_order_inventory(conn, order_id)
                conn.commit()
                with outcomes_lock:
                    outcomes.append(result)
            except BaseException:
                conn.rollback()
                raise
            finally:
                conn.close()

        errors = []

        def guarded_attempt():
            try:
                attempt_deduction()
            except BaseException as exc:
                with outcomes_lock:
                    errors.append(exc)

        threads = [threading.Thread(target=guarded_attempt) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)

        self.assertTrue(all(not thread.is_alive() for thread in threads), "Inventory deduction threads did not finish.")
        self.assertEqual(errors, [])
        self.assertEqual(sorted(outcomes), [False, True])

        conn = get_db()
        stock = conn.execute("SELECT stock_quantity FROM products WHERE id = ?", (product_id,)).fetchone()[0]
        logs = conn.execute(
            "SELECT COUNT(*) FROM inventory_logs WHERE product_id = ? AND movement_type = 'stock_out'",
            (product_id,),
        ).fetchone()[0]
        conn.close()
        self.assertEqual(stock, 7)
        self.assertEqual(logs, 1)

    def test_12_inventory_log_failure_rolls_back_claim_and_stock(self):
        product_id, order_id = self._create_inventory_deduction_fixture(stock=10, quantity=3)
        conn = get_db()
        conn.execute(
            f"""
            CREATE TRIGGER fail_test_inventory_log
            BEFORE INSERT ON inventory_logs
            WHEN NEW.product_id = {int(product_id)}
            BEGIN
                SELECT RAISE(ABORT, 'intentional test inventory log failure');
            END
            """
        )
        conn.commit()
        with self.assertRaises(sqlite3.IntegrityError):
            deduct_order_inventory(conn, order_id)

        order_flag = conn.execute("SELECT stock_deducted FROM orders WHERE id = ?", (order_id,)).fetchone()[0]
        stock = conn.execute("SELECT stock_quantity FROM products WHERE id = ?", (product_id,)).fetchone()[0]
        logs = conn.execute(
            "SELECT COUNT(*) FROM inventory_logs WHERE product_id = ? AND movement_type = 'stock_out'",
            (product_id,),
        ).fetchone()[0]
        conn.execute("DROP TRIGGER fail_test_inventory_log")
        conn.commit()
        conn.close()
        self.assertEqual(order_flag, 0)
        self.assertEqual(stock, 10)
        self.assertEqual(logs, 0)

    def _seed_two_customers_and_drivers(self):
        conn = get_db()
        admin = conn.execute("SELECT * FROM users WHERE role = 'admin' AND is_active = 1 ORDER BY id LIMIT 1").fetchone()
        drivers = conn.execute("SELECT * FROM users WHERE role = 'driver' AND is_active = 1 ORDER BY id LIMIT 2").fetchall()
        customers = conn.execute("SELECT * FROM users WHERE role = 'customer' AND is_active = 1 ORDER BY id LIMIT 2").fetchall()
        staff = conn.execute("SELECT * FROM users WHERE role = 'staff' AND is_active = 1 ORDER BY id LIMIT 1").fetchone()
        if not staff:
            cur = conn.execute(
                """
                INSERT INTO users (staff_id, name, email, phone, password_hash, role, is_active, is_verified)
                VALUES ('RML-STF-01', 'Warehouse Staff', 'staff@rml.com', '09175550999', ?, 'staff', 1, 1)
                """,
                (generate_password_hash("StaffPass123!"),),
            )
            conn.commit()
            staff = conn.execute("SELECT * FROM users WHERE id = ?", (cur.lastrowid,)).fetchone()
        conn.close()
        return dict(admin), dict(drivers[0]), dict(drivers[1]), dict(customers[0]), dict(customers[1]), dict(staff)

    def test_01_customer_cannot_access_another_customers_order_or_invoice_or_gps(self):
        """Scenario 1: Customer A attempts to access Customer B's order, invoice, payment, cancellation, and GPS."""
        _, drv1, _, cust_a, cust_b, _ = self._seed_two_customers_and_drivers()

        conn = get_db()
        cur = conn.execute(
            """
            INSERT INTO orders (
                order_code, customer_id, recipient_name, phone, delivery_address,
                subtotal, delivery_fee, total_amount, order_status, schedule_status,
                assigned_date, assigned_time_slot
            ) VALUES ('#SEC-8101', ?, 'Secret Recipient B', '09189990001', 'Secret Villa B, Lipa City',
                      4000.0, 320.0, 4320.0, 'schedule_confirmed', 'accepted', '2026-12-22', 'Morning (08:00 - 12:00)')
            """,
            (cust_b["id"],),
        )
        order_b_id = cur.lastrowid
        dcur = conn.execute(
            """
            INSERT INTO deliveries (
                delivery_code, order_id, driver_id, truck_id, delivery_window,
                delivery_status, current_lat, current_lng, dest_lat, dest_lng
            ) VALUES ('DLV-SEC-8101', ?, ?, 1, 'Morning (08:00 - 12:00)', 'en_route', 13.9499, 121.1599, 13.9555, 121.1511)
            """,
            (order_b_id, drv1["id"]),
        )
        deliv_b_id = dcur.lastrowid
        conn.commit()
        conn.close()

        client_a = self._client_for(cust_a["id"], "customer", cust_a["name"], cust_a["email"])

        # Portal HTML endpoints must block Customer A and never leak Customer B's PII
        for url in (
            f"/customer/orders/{order_b_id}/confirmation",
            f"/customer/orders/{order_b_id}/tracking",
            f"/customer/payment/{order_b_id}",
            f"/order/{order_b_id}/invoice",
            f"/order/{order_b_id}/invoice/pdf",
        ):
            resp = client_a.get(url, follow_redirects=True)
            body = resp.data.decode("utf-8", errors="ignore")
            self.assertNotIn("Secret Recipient B", body)
            self.assertNotIn("Secret Villa B", body)
            self.assertIn("Unauthorized", body)

        # Customer A cannot cancel or accept schedule on Customer B's order
        client_a.post(f"/customer/order/{order_b_id}/cancel", data={"cancellation_reason": "Malicious cancel"})
        client_a.post(f"/customer/order/{order_b_id}/accept-schedule")
        conn = get_db()
        still_active = conn.execute("SELECT order_status FROM orders WHERE id = ?", (order_b_id,)).fetchone()
        conn.close()
        self.assertEqual(still_active["order_status"], "schedule_confirmed")

        # GPS JSON APIs must return 403 Forbidden to Customer A
        self.assertEqual(client_a.get(f"/api/gps/location/{order_b_id}").status_code, 403)
        self.assertEqual(client_a.get(f"/api/gps/track/{deliv_b_id}").status_code, 403)
        self.assertEqual(client_a.get(f"/api/gps/delivery/{deliv_b_id}").status_code, 403)

    def test_02_driver_cannot_access_or_mutate_unassigned_delivery_or_simulate_gps(self):
        """Scenario 2: Driver B attempts to access/update Driver A's assigned delivery, and drivers cannot spoof GPS simulation."""
        _, drv1, drv2, cust_a, _, _ = self._seed_two_customers_and_drivers()

        conn = get_db()
        cur = conn.execute(
            """
            INSERT INTO orders (
                order_code, customer_id, recipient_name, phone, delivery_address,
                subtotal, delivery_fee, total_amount, order_status, schedule_status,
                assigned_date, assigned_time_slot
            ) VALUES ('#SEC-8102', ?, 'Assigned Site A', '09178880002', 'Brgy. Tambo, Lipa City',
                      5000.0, 480.0, 5480.0, 'ready_for_dispatch', 'accepted', '2026-12-23', 'Afternoon (13:00 - 17:00)')
            """,
            (cust_a["id"],),
        )
        oid = cur.lastrowid
        dcur = conn.execute(
            """
            INSERT INTO deliveries (
                delivery_code, order_id, driver_id, truck_id, delivery_window,
                delivery_status, current_lat, current_lng
            ) VALUES ('DLV-SEC-8102', ?, ?, 1, 'Afternoon (13:00 - 17:00)', 'authorized', 13.9411, 121.1631)
            """,
            (oid, drv1["id"]),
        )
        did = dcur.lastrowid
        conn.commit()
        conn.close()

        client_drv2 = self._client_for(drv2["id"], "driver", drv2["name"], drv2["email"])
        client_drv1 = self._client_for(drv1["id"], "driver", drv1["name"], drv1["email"])

        # Unassigned driver blocked on all APIs (403)
        self.assertEqual(client_drv2.get(f"/api/gps/track/{did}").status_code, 403)
        self.assertEqual(client_drv2.get(f"/api/gps/delivery/{did}").status_code, 403)
        self.assertEqual(client_drv2.get(f"/api/gps/location/{oid}").status_code, 403)
        self.assertEqual(client_drv2.post(f"/api/gps/update/{did}", json={"lat": 13.95, "lng": 121.16}).status_code, 403)
        self.assertEqual(client_drv2.post(f"/api/gps/stop-tracking/{did}").status_code, 403)

        # Unassigned driver blocked from viewing or confirming task page
        r_view = client_drv2.get(f"/driver/delivery/{did}", follow_redirects=True)
        self.assertNotIn("Assigned Site A", r_view.data.decode("utf-8"))
        self.assertIn("Unauthorized", r_view.data.decode("utf-8"))

        client_drv2.post(
            f"/driver/delivery/{did}",
            data={"action": "confirm_delivered", "recipient_received_by": "Spoofed Receiver"},
        )
        conn = get_db()
        deliv_now = conn.execute("SELECT delivery_status FROM deliveries WHERE id = ?", (did,)).fetchone()
        conn.close()
        self.assertEqual(deliv_now["delivery_status"], "authorized")

        # Even assigned driver cannot invoke admin-only GPS simulation endpoint or view customer invoices
        self.assertEqual(client_drv1.post(f"/api/gps/simulate/{did}").status_code, 403)
        inv_resp = client_drv1.get(f"/order/{oid}/invoice", follow_redirects=False)
        self.assertEqual(inv_resp.status_code, 302)

    def test_03_unauthorized_users_blocked_from_fleet_tracking_and_fleet_payload_sanitized(self):
        """Scenario 3: Guest, Customer, and Driver blocked from /api/gps/fleet; Admin receives sanitized fleet payload."""
        admin, drv1, _, cust_a, _, _ = self._seed_two_customers_and_drivers()

        anon = self._client_for()
        cust_client = self._client_for(cust_a["id"], "customer", cust_a["name"], cust_a["email"])
        drv_client = self._client_for(drv1["id"], "driver", drv1["name"], drv1["email"])
        adm_client = self._client_for(admin["id"], "admin", admin["name"], admin["email"])

        self.assertEqual(anon.get("/api/gps/fleet").status_code, 401)
        self.assertEqual(cust_client.get("/api/gps/fleet").status_code, 403)
        self.assertEqual(drv_client.get("/api/gps/fleet").status_code, 403)

        # Customer also blocked from driver GPS write endpoints
        self.assertEqual(cust_client.post("/api/gps/update", json={"delivery_id": 1, "lat": 13.94, "lng": 121.16}).status_code, 403)
        self.assertEqual(cust_client.post("/api/gps/stop-tracking/1").status_code, 403)
        self.assertEqual(cust_client.post("/api/gps/simulate/1").status_code, 403)

        fleet_resp = adm_client.get("/api/gps/fleet")
        self.assertEqual(fleet_resp.status_code, 200)
        fleet_data = fleet_resp.get_json()
        self.assertIsInstance(fleet_data, list)
        for entry in fleet_data:
            self.assertNotIn("driver_phone", entry)
            self.assertNotIn("delivery_address", entry)
            self.assertNotEqual(entry.get("delivery_status"), "cancelled")

    def test_04_customer_driver_and_staff_blocked_from_restricted_admin_endpoints(self):
        """Scenario 4: Customer & Driver blocked from /admin/*; Staff blocked from privilege escalation on /admin/access."""
        _, drv1, _, cust_a, _, staff = self._seed_two_customers_and_drivers()

        cust_client = self._client_for(cust_a["id"], "customer", cust_a["name"], cust_a["email"])
        drv_client = self._client_for(drv1["id"], "driver", drv1["name"], drv1["email"])
        staff_client = self._client_for(staff["id"], "staff", staff["name"], staff["email"])

        admin_routes = [
            "/admin/dashboard",
            "/admin/dashboard/stock-details",
            "/admin/orders",
            "/admin/inventory",
            "/admin/deliveries",
            "/admin/delivery-availability",
            "/admin/customers",
            "/admin/payments",
            "/admin/reports",
            "/admin/reports/export",
            "/admin/access",
        ]
        for route in admin_routes:
            r_c = cust_client.get(route, follow_redirects=False)
            self.assertEqual(r_c.status_code, 302)
            self.assertIn("/customer/catalog", r_c.headers.get("Location", ""))

            r_d = drv_client.get(route, follow_redirects=False)
            self.assertEqual(r_d.status_code, 302)
            self.assertIn("/driver/dashboard", r_d.headers.get("Location", ""))

        # Staff cannot access /admin/access or self-escalate to admin
        r_staff_get = staff_client.get("/admin/access", follow_redirects=False)
        self.assertEqual(r_staff_get.status_code, 302)
        self.assertIn("/admin/dashboard", r_staff_get.headers.get("Location", ""))

        staff_client.post(
            "/admin/access",
            data={"action": "update_role", "user_id": staff["id"], "role": "admin"},
            follow_redirects=False,
        )
        conn = get_db()
        staff_after = conn.execute("SELECT role FROM users WHERE id = ?", (staff["id"],)).fetchone()
        conn.close()
        self.assertEqual(staff_after["role"], "staff")

    def test_05_06_07_stock_exceeded_zero_stock_and_inactive_product_validations(self):
        """Scenarios 5, 6, 7: Over-stock checkout rejected (no silent clamping), zero-stock & inactive products/variations blocked."""
        _, _, _, cust_a, _, _ = self._seed_two_customers_and_drivers()
        client = self._client_for(cust_a["id"], "customer", cust_a["name"], cust_a["email"])

        conn = get_db()
        cat_id = conn.execute("SELECT id FROM categories ORDER BY id LIMIT 1").fetchone()["id"]
        cur = conn.execute(
            """
            INSERT INTO products (category_id, name, description, unit, price, stock_quantity, low_stock_threshold, is_active)
            VALUES (?, 'Audit Structural Beam', 'Test beam', 'pc', 700.0, 6, 2, 1)
            """,
            (cat_id,),
        )
        beam_id = cur.lastrowid

        cur2 = conn.execute(
            """
            INSERT INTO products (category_id, name, description, unit, price, stock_quantity, low_stock_threshold, is_active)
            VALUES (?, 'Audit Primer Paint', 'Primer with variations', 'can', 500.0, 10, 2, 1)
            """,
            (cat_id,),
        )
        paint_id = cur2.lastrowid
        vcur = conn.execute(
            """
            INSERT INTO product_variations (product_id, variation_name, price, unit, stock_quantity, is_available)
            VALUES (?, '4L Tin', 500.0, 'can', 10, 1)
            """,
            (paint_id,),
        )
        var_id = vcur.lastrowid
        conn.execute("DELETE FROM cart_items WHERE user_id = ?", (cust_a["id"],))
        conn.commit()
        conn.close()

        # Invalid variation ID must be rejected (must NOT fall back to parent product)
        r_bad_var = client.post(
            "/customer/cart/add",
            data={"product_id": paint_id, "variation_id": 999999, "quantity": 2},
            follow_redirects=True,
        )
        self.assertIn("invalid or currently unavailable", r_bad_var.data.decode("utf-8"))
        conn = get_db()
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM cart_items WHERE user_id = ?", (cust_a["id"],)).fetchone()[0], 0)
        conn.close()

        # Scenario 5: Add 6 beams (₱4,200 >= ₱2,000), then stock drops to 3 before POST /customer/checkout -> MUST REJECT!
        client.post("/customer/cart/add", data={"product_id": beam_id, "quantity": 6})
        conn = get_db()
        orders_before = conn.execute("SELECT COUNT(*) FROM orders WHERE customer_id = ?", (cust_a["id"],)).fetchone()[0]
        conn.execute("UPDATE products SET stock_quantity = 3 WHERE id = ?", (beam_id,))
        conn.commit()
        conn.close()

        r_over_co = client.post(
            "/customer/checkout",
            data={
                "recipient_name": "Site Foreman",
                "phone": "09171234567",
                "delivery_address": "Brgy. Sabang, Lipa City",
            },
            follow_redirects=True,
        )
        self.assertIn("Insufficient stock", r_over_co.data.decode("utf-8"))
        conn = get_db()
        orders_after = conn.execute("SELECT COUNT(*) FROM orders WHERE customer_id = ?", (cust_a["id"],)).fetchone()[0]
        beam_stock = conn.execute("SELECT stock_quantity FROM products WHERE id = ?", (beam_id,)).fetchone()[0]
        cart_item = conn.execute("SELECT id, quantity FROM cart_items WHERE user_id = ? AND product_id = ?", (cust_a["id"], beam_id)).fetchone()
        conn.close()
        self.assertEqual(orders_after, orders_before, "Checkout placed a clamped order instead of rejecting insufficient stock!")
        self.assertEqual(beam_stock, 3)

        # Scenario 6: Zero stock blocks cart/add, cart/update, and checkout
        conn = get_db()
        conn.execute("UPDATE products SET stock_quantity = 0 WHERE id = ?", (beam_id,))
        conn.commit()
        conn.close()

        r_zero_upd = client.post(
            "/customer/cart/update",
            data={"cart_item_id": cart_item["id"], "quantity": 25},
            follow_redirects=True,
        )
        self.assertIn("out of stock", r_zero_upd.data.decode("utf-8"))
        conn = get_db()
        qty_after_zero_upd = conn.execute("SELECT quantity FROM cart_items WHERE id = ?", (cart_item["id"],)).fetchone()[0]
        conn.close()
        self.assertNotEqual(qty_after_zero_upd, 25, "Zero-stock item quantity was allowed to increase via cart/update!")

        r_zero_co = client.post(
            "/customer/checkout",
            data={
                "recipient_name": "Site Foreman",
                "phone": "09171234567",
                "delivery_address": "Brgy. Sabang, Lipa City",
            },
            follow_redirects=True,
        )
        self.assertIn("out of stock", r_zero_co.data.decode("utf-8"))

        # Scenario 7: Inactive product or unavailable variation in cart blocks cart/add, cart/update, and partial checkout
        conn = get_db()
        conn.execute("DELETE FROM cart_items WHERE user_id = ?", (cust_a["id"],))
        conn.execute("UPDATE products SET stock_quantity = 10, is_active = 1 WHERE id = ?", (beam_id,))
        conn.commit()
        conn.close()

        # Add both active beam (5 x 700 = 3500) and active paint variation (2 x 500 = 1000)
        client.post("/customer/cart/add", data={"product_id": beam_id, "quantity": 5})
        client.post("/customer/cart/add", data={"product_id": paint_id, "variation_id": var_id, "quantity": 2})

        # Deactivate paint variation right before checkout -> checkout MUST reject (not place partial order of beams only!)
        conn = get_db()
        conn.execute("UPDATE product_variations SET is_available = 0 WHERE id = ?", (var_id,))
        conn.commit()
        conn.close()

        r_inact_var_co = client.post(
            "/customer/checkout",
            data={
                "recipient_name": "Site Foreman",
                "phone": "09171234567",
                "delivery_address": "Brgy. Sabang, Lipa City",
            },
            follow_redirects=True,
        )
        self.assertIn("no longer available", r_inact_var_co.data.decode("utf-8"))

        # Deactivate beam product itself -> cart/add and checkout both reject
        conn = get_db()
        conn.execute("DELETE FROM cart_items WHERE user_id = ? AND variation_id = ?", (cust_a["id"], var_id))
        conn.execute("UPDATE products SET is_active = 0 WHERE id = ?", (beam_id,))
        conn.commit()
        conn.close()

        r_inact_add = client.post("/customer/cart/add", data={"product_id": beam_id, "quantity": 1}, follow_redirects=True)
        self.assertIn("Product not found or currently unavailable", r_inact_add.data.decode("utf-8"))

        r_inact_prod_co = client.post(
            "/customer/checkout",
            data={
                "recipient_name": "Site Foreman",
                "phone": "09171234567",
                "delivery_address": "Brgy. Sabang, Lipa City",
            },
            follow_redirects=True,
        )
        self.assertIn("no longer active", r_inact_prod_co.data.decode("utf-8"))

    def test_08_two_simultaneous_orders_cannot_oversell_remaining_stock(self):
        """Scenario 8: Two concurrent checkouts competing for the last 5 units — at most one succeeds and stock never goes negative."""
        _, _, _, cust_a, cust_b, _ = self._seed_two_customers_and_drivers()

        conn = get_db()
        cat_id = conn.execute("SELECT id FROM categories ORDER BY id LIMIT 1").fetchone()["id"]
        cur = conn.execute(
            """
            INSERT INTO products (category_id, name, description, unit, price, stock_quantity, low_stock_threshold, is_active)
            VALUES (?, 'Concurrent Rebar Bundle', 'Limited stock concurrency item', 'bundle', 600.0, 5, 2, 1)
            """,
            (cat_id,),
        )
        conc_pid = cur.lastrowid
        conn.execute("DELETE FROM cart_items WHERE user_id IN (?, ?)", (cust_a["id"], cust_b["id"]))
        conn.execute("INSERT INTO cart_items (user_id, product_id, quantity) VALUES (?, ?, 5)", (cust_a["id"], conc_pid))
        conn.execute("INSERT INTO cart_items (user_id, product_id, quantity) VALUES (?, ?, 5)", (cust_b["id"], conc_pid))
        conn.commit()
        conn.close()

        barrier = threading.Barrier(2)
        outcomes = []

        def _submit_order(cust):
            client = self._client_for(cust["id"], "customer", cust["name"], cust["email"])
            barrier.wait(timeout=5.0)
            resp = client.post(
                "/customer/checkout",
                data={
                    "recipient_name": cust["name"],
                    "phone": "09171234567",
                    "delivery_address": "Brgy. Marawoy, Lipa City",
                },
                follow_redirects=False,
            )
            loc = resp.headers.get("Location", "")
            outcomes.append((cust["id"], resp.status_code, loc))

        t1 = threading.Thread(target=_submit_order, args=(cust_a,))
        t2 = threading.Thread(target=_submit_order, args=(cust_b,))
        t1.start()
        t2.start()
        t1.join(timeout=15.0)
        t2.join(timeout=15.0)

        self.assertEqual(len(outcomes), 2)
        succeeded = [o for o in outcomes if "/confirmation" in o[2]]
        rejected = [o for o in outcomes if "/customer/cart" in o[2]]
        self.assertEqual(len(succeeded), 1, f"Expected exactly 1 winning order, got outcomes={outcomes}")
        self.assertEqual(len(rejected), 1, f"Expected 1 rejected order, got outcomes={outcomes}")

        conn = get_db()
        final_stock = conn.execute("SELECT stock_quantity FROM products WHERE id = ?", (conc_pid,)).fetchone()[0]
        deducted_orders = conn.execute(
            """
            SELECT COUNT(*) FROM order_items oi
            JOIN orders o ON oi.order_id = o.id
            WHERE oi.product_id = ? AND o.order_status != 'cancelled'
            """,
            (conc_pid,),
        ).fetchone()[0]
        stock_out_logs = conn.execute(
            "SELECT SUM(quantity) FROM inventory_logs WHERE product_id = ? AND movement_type = 'stock_out'",
            (conc_pid,),
        ).fetchone()[0]
        conn.close()

        self.assertEqual(final_stock, 0, "Stock went negative or was under-deducted!")
        self.assertEqual(deducted_orders, 1)
        self.assertEqual(stock_out_logs, 5)

    def test_09_sensitive_delivery_fields_and_auth_tokens_never_exposed(self):
        """Scenario 9: Customers never receive driver_phone, plate_number, hardcoded fallbacks, pre-dispatch GPS, or reset URLs."""
        admin, drv1, _, cust_a, _, _ = self._seed_two_customers_and_drivers()

        conn = get_db()
        # 1) Create an unassigned / pre-dispatch order for Customer A to verify NO hardcoded fallbacks or pre-dispatch GPS leak
        cur = conn.execute(
            """
            INSERT INTO orders (
                order_code, customer_id, recipient_name, phone, delivery_address,
                subtotal, delivery_fee, total_amount, order_status, schedule_status,
                assigned_date, assigned_time_slot
            ) VALUES ('#SEC-8109', ?, 'Privacy Buyer A', '09171112233', 'Brgy. Balintawak, Lipa City',
                      3500.0, 320.0, 3820.0, 'awaiting_confirmation', 'proposed', '2026-12-24', 'Morning (08:00 - 12:00)')
            """,
            (cust_a["id"],),
        )
        oid = cur.lastrowid
        dcur = conn.execute(
            """
            INSERT INTO deliveries (
                delivery_code, order_id, driver_id, truck_id, delivery_window,
                delivery_status, current_lat, current_lng, dest_lat, dest_lng
            ) VALUES ('DLV-SEC-8109', ?, NULL, NULL, 'Morning (08:00 - 12:00)', 'proposed', 13.9477, 121.1601, 13.9462, 121.1588)
            """,
            (oid,),
        )
        did = dcur.lastrowid
        conn.commit()
        conn.close()

        cust_client = self._client_for(cust_a["id"], "customer", cust_a["name"], cust_a["email"])
        adm_client = self._client_for(admin["id"], "admin", admin["name"], admin["email"])

        # Admin inspecting unassigned delivery gets None, NEVER hardcoded "0917 555 0140" / "RML-07" / "DAE 4402"
        adm_track = adm_client.get(f"/api/gps/track/{did}").get_json()
        self.assertTrue(adm_track["ok"])
        self.assertIsNone(adm_track["delivery"]["driver_phone"])
        self.assertIsNone(adm_track["delivery"]["truck_code"])
        self.assertIsNone(adm_track["delivery"]["plate_number"])

        # Assign real driver & truck while still 'proposed' -> Customer must NOT see driver_phone, plate_number, or live truck coords
        conn = get_db()
        truck = conn.execute("SELECT id, truck_code, plate_number FROM trucks ORDER BY id LIMIT 1").fetchone()
        conn.execute("UPDATE deliveries SET driver_id = ?, truck_id = ? WHERE id = ?", (drv1["id"], truck["id"], did))
        conn.commit()
        conn.close()

        cust_track_pre = cust_client.get(f"/api/gps/track/{did}").get_json()
        self.assertTrue(cust_track_pre["ok"])
        d_pre = cust_track_pre["delivery"]
        self.assertNotIn("driver_phone", d_pre)
        self.assertNotIn("plate_number", d_pre)
        self.assertNotIn("breadcrumbs", cust_track_pre)
        self.assertIsNone(d_pre["current_lat"])
        self.assertIsNone(d_pre["current_lng"])

        cust_loc_pre = cust_client.get(f"/api/gps/location/{oid}").get_json()
        self.assertNotIn("driver_phone", cust_loc_pre)
        self.assertNotIn("plate_number", cust_loc_pre)
        self.assertIsNone(cust_loc_pre["lat"])

        cust_deliv_pre = cust_client.get(f"/api/gps/delivery/{did}").get_json()
        self.assertNotIn("driver_phone", cust_deliv_pre)
        self.assertNotIn("plate_number", cust_deliv_pre)
        self.assertNotIn("customer_id", cust_deliv_pre)
        self.assertNotIn("driver_id", cust_deliv_pre)
        self.assertIsNone(cust_deliv_pre["current_lat"])

        # Once actively en_route, customer gets live truck coordinates, STILL without driver_phone or plate_number
        conn = get_db()
        conn.execute("UPDATE deliveries SET delivery_status = 'en_route' WHERE id = ?", (did,))
        conn.execute("UPDATE orders SET order_status = 'out_for_delivery' WHERE id = ?", (oid,))
        conn.commit()
        conn.close()

        cust_loc_live = cust_client.get(f"/api/gps/location/{oid}").get_json()
        self.assertAlmostEqual(cust_loc_live["lat"], 13.9477, places=4)
        self.assertNotIn("driver_phone", cust_loc_live)
        self.assertNotIn("plate_number", cust_loc_live)

        # Customer HTML tracking & invoice pages must not expose driver's personal phone or vehicle plate
        tracking_html = cust_client.get(f"/customer/orders/{oid}/tracking").data.decode("utf-8")
        self.assertNotIn(drv1["phone"], tracking_html)
        self.assertNotIn(truck["plate_number"], tracking_html)

        invoice_html = cust_client.get(f"/order/{oid}/invoice").data.decode("utf-8")
        self.assertNotIn(truck["plate_number"], invoice_html)

        # Password reset endpoint must NEVER leak /reset-password/<token> URL in HTTP response
        anon = self._client_for()
        fp_resp = anon.post("/forgot-password", data={"email": cust_a["email"]}, follow_redirects=True)
        fp_html = fp_resp.data.decode("utf-8")
        self.assertNotIn("/reset-password/", fp_html)
        self.assertNotIn("Local link:", fp_html)

        # Face login brute-force probe must increment failed_login_attempts and lock account after 5 misses
        conn = get_db()
        fake_enrolled = json.dumps([0.25] * 128)
        conn.execute(
            "UPDATE users SET face_descriptor = ?, failed_login_attempts = 0, locked_until = NULL WHERE id = ?",
            (fake_enrolled, cust_a["id"]),
        )
        conn.commit()
        conn.close()

        wrong_probe = [-0.25] * 128
        for _ in range(5):
            r_probe = anon.post("/api/auth/face-login", json={"email": cust_a["email"], "descriptor": wrong_probe})
            self.assertEqual(r_probe.status_code, 401)

        # 6th attempt (even with matching descriptor!) must be rejected with 429 Locked
        r_locked = anon.post("/api/auth/face-login", json={"email": cust_a["email"], "descriptor": [0.25] * 128})
        self.assertEqual(r_locked.status_code, 429)


if __name__ == "__main__":
    unittest.main()
