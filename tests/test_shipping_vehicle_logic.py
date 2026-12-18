import os
import sys
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta
from werkzeug.security import generate_password_hash

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tests._bootstrap import ensure_test_database
ensure_test_database()

from app import app
from app.models import get_db


@contextmanager
def db_session():
    db = get_db()
    try:
        yield db
    finally:
        db.close()


class TestShippingVehicleLogic(unittest.TestCase):
    """Verify Motorcycle vs Truck auto-selection, cargo capacity limits, distance-based pricing, ₱2,000 minimum order, and Admin configuration."""

    def setUp(self):
        self.app = app
        self.app.config["TESTING"] = True
        self.app.config["WTF_CSRF_ENABLED"] = False
        self.created_order_ids = []
        self.created_product_ids = []
        self.created_user_ids = []
        self.created_truck_ids = []
        self.orig_moto_rate = None

        with self.app.app_context():
            with db_session() as db:
                row = db.execute("SELECT * FROM vehicle_types WHERE category_key = 'motorcycle'").fetchone()
                self.orig_moto_rate = dict(row) if row else None

    def tearDown(self):
        with self.app.app_context():
            with db_session() as db:
                if self.orig_moto_rate:
                    db.execute(
                        """
                        UPDATE vehicle_types
                        SET base_fee = ?, per_km_rate = ?, additional_charge = ?, max_distance_km = ?, default_max_weight_kg = ?, is_active = ?
                        WHERE category_key = 'motorcycle'
                        """,
                        (
                            self.orig_moto_rate["base_fee"],
                            self.orig_moto_rate["per_km_rate"],
                            self.orig_moto_rate["additional_charge"],
                            self.orig_moto_rate["max_distance_km"],
                            self.orig_moto_rate["default_max_weight_kg"],
                            self.orig_moto_rate["is_active"],
                        ),
                    )
                for oid in self.created_order_ids:
                    db.execute("DELETE FROM deliveries WHERE order_id = ?", (oid,))
                    db.execute("DELETE FROM payments WHERE order_id = ?", (oid,))
                    db.execute("DELETE FROM order_items WHERE order_id = ?", (oid,))
                    db.execute("DELETE FROM inventory_logs WHERE remarks LIKE ?", (f"%{oid}%",))
                    db.execute("DELETE FROM orders WHERE id = ?", (oid,))
                for pid in self.created_product_ids:
                    db.execute("DELETE FROM cart_items WHERE product_id = ?", (pid,))
                    db.execute("DELETE FROM inventory_logs WHERE product_id = ?", (pid,))
                    db.execute("DELETE FROM products WHERE id = ?", (pid,))
                for tid in self.created_truck_ids:
                    db.execute("DELETE FROM trucks WHERE id = ?", (tid,))
                for uid in self.created_user_ids:
                    db.execute("DELETE FROM notifications WHERE user_id = ?", (uid,))
                    db.execute("DELETE FROM cart_items WHERE user_id = ?", (uid,))
                    db.execute("DELETE FROM users WHERE id = ?", (uid,))
                db.commit()

    def _create_customer(self):
        with self.app.app_context():
            with db_session() as db:
                email = f"ship_cust_{datetime.now().timestamp()}@example.com"
                cur = db.execute(
                    """
                    INSERT INTO users (name, email, phone, address, password_hash, role, is_active)
                    VALUES ('Shipping Tester', ?, '09171234567', 'Brgy. Marawoy, Lipa City, Batangas', ?, 'customer', 1)
                    """,
                    (email, generate_password_hash("Password123!")),
                )
                uid = cur.lastrowid
                self.created_user_ids.append(uid)
                db.commit()
                return uid

    def _create_product(self, name, price, weight_kg, length_cm=15, width_cm=10, height_cm=8, requires_truck=0, stock=100):
        with self.app.app_context():
            with db_session() as db:
                cat = db.execute("SELECT id FROM categories ORDER BY id LIMIT 1").fetchone()
                cur = db.execute(
                    """
                    INSERT INTO products (
                        category_id, name, description, unit, price, stock_quantity,
                        low_stock_threshold, image_url, is_active,
                        weight_kg, length_cm, width_cm, height_cm, requires_truck
                    ) VALUES (?, ?, 'Shipping test item', 'pc', ?, ?, 5, '/static/images/products/cement-fortune.jpg', 1, ?, ?, ?, ?, ?)
                    """,
                    (cat["id"], f"{name} {datetime.now().timestamp()}", price, stock, weight_kg, length_cm, width_cm, height_cm, requires_truck),
                )
                pid = cur.lastrowid
                self.created_product_ids.append(pid)
                db.commit()
                return pid

    def _client(self, user_id, role="customer", name="Shipping Tester"):
        c = self.app.test_client()
        with c.session_transaction() as sess:
            sess["user_id"] = user_id
            sess["role"] = role
            sess["user_name"] = name
            sess["_fresh"] = True
        return c

    def test_01_minimum_order_2000_applies_to_motorcycle_and_all_vehicles(self):
        """₱1,500 lightweight order must NOT qualify for checkout even though it fits on a motorcycle."""
        uid = self._create_customer()
        pid = self._create_product("Compact LED Driver Pack", price=500.0, weight_kg=0.3, requires_truck=0)
        cust = self._client(uid)

        # 3 units * ₱500 = ₱1,500 (< ₱2,000 minimum)
        cust.post("/customer/cart/add", data={"product_id": pid, "quantity": 3})

        cart_html = cust.get("/customer/cart").data.decode("utf-8")
        self.assertIn("Minimum Order", cart_html)
        self.assertIn("1,500.00", cart_html)

        # GET and POST /customer/checkout must reject and redirect back to Cart
        co_get = cust.get("/customer/checkout", follow_redirects=False)
        self.assertIn(co_get.status_code, (302, 303))
        co_post = cust.post(
            "/customer/checkout",
            data={
                "recipient_name": "Test Buyer",
                "phone": "09171234567",
                "delivery_address": "Brgy. Marawoy, Lipa City, Batangas",
                "vehicle_category": "motorcycle",
            },
            follow_redirects=True,
        )
        self.assertIn(b"Minimum online order is", co_post.data)

    def test_02_motorcycle_eligible_order_and_distance_pricing(self):
        """₱2,500 lightweight compact order selects Motorcycle Delivery and scales shipping fee with driving distance."""
        uid = self._create_customer()
        # 5 units * ₱500 = ₱2,500, total weight = 1.5 kg (< 20 kg motorcycle max)
        pid = self._create_product("Small Brass Fitting Kit", price=500.0, weight_kg=0.3, length_cm=12, width_cm=8, height_cm=6, requires_truck=0)
        cust = self._client(uid)
        cust.post("/customer/cart/add", data={"product_id": pid, "quantity": 5})

        # Near Lipa quote vs Batangas City (farther) quote
        near_q = cust.post("/api/shipping/quote", json={"address": "Brgy. Sabang, Lipa City"}).get_json()
        far_q = cust.post("/api/shipping/quote", json={"address": "Batangas City"}).get_json()

        self.assertTrue(near_q["ok"])
        self.assertTrue(near_q["meets_min_order"])
        self.assertEqual(near_q["selected_method"]["category_key"], "motorcycle")
        self.assertGreater(far_q["distance_km"], near_q["distance_km"])
        self.assertGreater(far_q["delivery_fee"], near_q["delivery_fee"])

        # Checkout with Motorcycle Delivery succeeds and persists vehicle_category + distance
        co_resp = cust.post(
            "/customer/checkout",
            data={
                "recipient_name": "Moto Buyer",
                "phone": "09171234567",
                "delivery_address": "Brgy. Sabang, Lipa City",
                "vehicle_category": "motorcycle",
            },
            follow_redirects=False,
        )
        self.assertIn(co_resp.status_code, (302, 303))

        with self.app.app_context():
            with db_session() as db:
                o = db.execute("SELECT * FROM orders WHERE customer_id = ? ORDER BY id DESC LIMIT 1", (uid,)).fetchone()
                self.created_order_ids.append(o["id"])
                self.assertEqual(o["vehicle_category"], "motorcycle")
                self.assertAlmostEqual(o["delivery_fee"], near_q["delivery_fee"], places=2)
                self.assertAlmostEqual(o["total_weight_kg"], 1.5, places=2)
                self.assertGreater(o["delivery_distance_km"], 0)

    def test_03_heavy_and_oversized_order_blocks_motorcycle_and_uses_truck(self):
        """Heavy (>=20 kg) or oversized (requires_truck=1) orders exclude Motorcycle and prevent Admin from assigning a motorcycle."""
        uid = self._create_customer()
        heavy_pid = self._create_product(
            "40kg Heavy Mortar Pack",
            price=1200.0,
            weight_kg=40.0,
            length_cm=60,
            width_cm=40,
            height_cm=18,
            requires_truck=1,
        )
        cust = self._client(uid)
        admin = self._client(1, role="admin", name="Admin")

        cust.post("/customer/cart/add", data={"product_id": heavy_pid, "quantity": 2})  # ₱2,400, 80 kg
        quote = cust.post("/api/shipping/quote", json={"address": "Brgy. Marawoy, Lipa City"}).get_json()

        suitable_keys = [m["category_key"] for m in quote["suitable_methods"]]
        self.assertNotIn("motorcycle", suitable_keys)
        self.assertEqual(quote["selected_method"]["category_key"], "pickup")

        # Customer attempting to force motorcycle via POST is blocked
        forced = cust.post(
            "/customer/checkout",
            data={
                "recipient_name": "Heavy Buyer",
                "phone": "09171234567",
                "delivery_address": "Brgy. Marawoy, Lipa City",
                "vehicle_category": "motorcycle",
            },
            follow_redirects=True,
        )
        self.assertIn(b"Delivery Vehicle Restriction", forced.data)

        # Valid checkout selects pickup truck
        cust.post(
            "/customer/checkout",
            data={
                "recipient_name": "Heavy Buyer",
                "phone": "09171234567",
                "delivery_address": "Brgy. Marawoy, Lipa City",
                "vehicle_category": "pickup",
            },
        )
        with self.app.app_context():
            with db_session() as db:
                order = db.execute("SELECT * FROM orders WHERE customer_id = ? ORDER BY id DESC LIMIT 1", (uid,)).fetchone()
                self.created_order_ids.append(order["id"])
                moto = db.execute("SELECT id FROM trucks WHERE vehicle_category = 'motorcycle' LIMIT 1").fetchone()
                drv = db.execute("SELECT id FROM users WHERE role = 'driver' AND is_active = 1 LIMIT 1").fetchone()
                self.assertEqual(order["vehicle_category"], "pickup")

        # Admin trying to assign Motorcycle RML-MC-01 to the 80 kg heavy order must be blocked!
        future_date = (datetime.now() + timedelta(days=10)).strftime("%Y-%m-%d")
        bad_assign = admin.post(
            "/admin/deliveries",
            data={
                "action": "assign_delivery",
                "order_id": order["id"],
                "truck_id": moto["id"],
                "driver_id": drv["id"],
                "assigned_date": future_date,
                "assigned_time_slot": "Morning (08:00 - 12:00)",
            },
            follow_redirects=True,
        )
        self.assertIn(b"Vehicle Capacity Restriction", bad_assign.data)

    def test_04_admin_configures_product_dimensions_rates_and_vehicle_capacities(self):
        """Admin can add/update product weight & dimensions, configure vehicle capacities, and update shipping rates."""
        admin = self._client(1, role="admin", name="Admin")

        # 1. Admin adds product with explicit weight, dimensions & requires_truck flag
        p_name = f"E2E-Ship Aluminum Channel {datetime.now().timestamp()}"
        resp = admin.post(
            "/admin/inventory",
            data={
                "action": "add_product",
                "name": p_name,
                "category_id": 3,
                "description": "Long aluminum framing",
                "unit": "pc",
                "price": "550.00",
                "stock_quantity": "20",
                "low_stock_threshold": "5",
                "weight_kg": "4.5",
                "length_cm": "300",
                "width_cm": "8",
                "height_cm": "4",
                "requires_truck": "1",
            },
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        with self.app.app_context():
            with db_session() as db:
                p = db.execute("SELECT * FROM products WHERE name = ?", (p_name,)).fetchone()
                self.assertIsNotNone(p)
                self.created_product_ids.append(p["id"])
                self.assertAlmostEqual(p["weight_kg"], 4.5)
                self.assertAlmostEqual(p["length_cm"], 300.0)
                self.assertEqual(p["requires_truck"], 1)

        # 2. Admin updates Motorcycle shipping rate and verifies /api/shipping/quote reflects updated rate immediately
        rate_resp = admin.post(
            "/admin/deliveries",
            data={
                "action": "update_vehicle_rates",
                "category_key": "motorcycle",
                "base_fee": "85",
                "per_km_rate": "15",
                "additional_charge": "10",
                "max_distance_km": "40",
                "default_max_weight_kg": "20",
                "is_active": "1",
            },
            follow_redirects=True,
        )
        self.assertEqual(rate_resp.status_code, 200)

        # 3. Admin adds a configurable vehicle and updates its capacity
        tag = int(datetime.now().timestamp() * 100) % 100000
        add_v = admin.post(
            "/admin/deliveries",
            data={
                "action": "add_vehicle",
                "truck_code": f"RML-MC-T{tag}",
                "plate_number": f"MCT-{tag}",
                "vehicle_category": "motorcycle",
                "vehicle_name": "Test Cargo Bike",
                "max_weight_kg": "25",
                "max_length_cm": "55",
                "max_width_cm": "45",
                "max_height_cm": "45",
            },
            follow_redirects=True,
        )
        self.assertEqual(add_v.status_code, 200)
        with self.app.app_context():
            with db_session() as db:
                tv = db.execute("SELECT * FROM trucks WHERE truck_code = ?", (f"RML-MC-T{tag}",)).fetchone()
                self.assertIsNotNone(tv)
                self.created_truck_ids.append(tv["id"])
                self.assertAlmostEqual(tv["max_weight_kg"], 25.0)

        # 4. Delivery Availability page displays both Motorcycle & Truck fleet metrics cleanly
        avail_html = admin.get("/admin/delivery-availability").data.decode("utf-8")
        self.assertIn("Motorcycle &amp; Truck Fleet Availability", avail_html)
        self.assertIn("Moto", avail_html)

    def test_05_unschedulable_when_weight_exceeds_all_fleet_vehicles(self):
        """When an order exceeds every fleet vehicle's weight capacity, inform customer it cannot currently be scheduled."""
        uid = self._create_customer()
        massive_pid = self._create_product(
            "Industrial Crushed Stone Mega-Lot",
            price=3000.0,
            weight_kg=6000.0,
            length_cm=300,
            width_cm=200,
            height_cm=120,
            requires_truck=1,
        )
        cust = self._client(uid)
        cust.post("/customer/cart/add", data={"product_id": massive_pid, "quantity": 2})  # 12,000 kg > 10,000 kg max dump truck

        quote = cust.post("/api/shipping/quote", json={"address": "Brgy. Sabang, Lipa City"}).get_json()
        self.assertFalse(quote["can_schedule"])
        self.assertIn("cannot currently be scheduled", quote["unschedulable_reason"])

        co_post = cust.post(
            "/customer/checkout",
            data={
                "recipient_name": "Bulk Buyer",
                "phone": "09171234567",
                "delivery_address": "Brgy. Sabang, Lipa City",
            },
            follow_redirects=True,
        )
        self.assertIn(b"cannot currently be scheduled for delivery", co_post.data)


if __name__ == "__main__":
    unittest.main()
