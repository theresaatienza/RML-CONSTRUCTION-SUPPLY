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
from app.models import get_db, init_db


@contextmanager
def db_session():
    db = get_db()
    try:
        yield db
    finally:
        db.close()


class TestFullSystemWorkflows(unittest.TestCase):
    """Comprehensive end-to-end verification covering all 25 audit & workflow scenarios."""

    def setUp(self):
        self.app = app
        self.app.config["TESTING"] = True
        self.app.config["WTF_CSRF_ENABLED"] = False
        self.created_order_ids = []
        self.created_product_ids = []
        self.created_category_ids = []
        self.created_user_ids = []
        self.created_truck_ids = []

    def tearDown(self):
        with self.app.app_context():
            with db_session() as db:
                for oid in self.created_order_ids:
                    db.execute("DELETE FROM delivery_locations WHERE delivery_id IN (SELECT id FROM deliveries WHERE order_id = ?)", (oid,))
                    db.execute("DELETE FROM deliveries WHERE order_id = ?", (oid,))
                    db.execute("DELETE FROM payments WHERE order_id = ?", (oid,))
                    db.execute("DELETE FROM order_items WHERE order_id = ?", (oid,))
                    db.execute("DELETE FROM inventory_logs WHERE remarks LIKE ?", (f"%{oid}%",))
                    db.execute("DELETE FROM orders WHERE id = ?", (oid,))
                for pid in self.created_product_ids:
                    db.execute("DELETE FROM cart_items WHERE product_id = ?", (pid,))
                    db.execute("DELETE FROM inventory_logs WHERE product_id = ?", (pid,))
                    db.execute("DELETE FROM product_variations WHERE product_id = ?", (pid,))
                    db.execute("DELETE FROM products WHERE id = ?", (pid,))
                for cid in self.created_category_ids:
                    db.execute("DELETE FROM categories WHERE id = ?", (cid,))
                for tid in self.created_truck_ids:
                    db.execute("DELETE FROM trucks WHERE id = ?", (tid,))
                for uid in self.created_user_ids:
                    db.execute("DELETE FROM notifications WHERE user_id = ?", (uid,))
                    db.execute("DELETE FROM cart_items WHERE user_id = ?", (uid,))
                    db.execute("DELETE FROM access_logs WHERE affected_user_id = ? OR performed_by = ?", (uid, uid))
                    db.execute("DELETE FROM users WHERE id = ?", (uid,))
                db.execute("DELETE FROM notifications WHERE message LIKE '%[E2E-TEST]%'")
                db.commit()

    def _make_client(self, user_id=None, role=None, name="Test User"):
        c = self.app.test_client()
        if user_id is not None:
            with c.session_transaction() as sess:
                sess["user_id"] = user_id
                sess["role"] = role
                sess["user_name"] = name
                sess["_fresh"] = True
        return c

    def _create_isolated_customer(self):
        with self.app.app_context():
            with db_session() as db:
                ts = datetime.now().timestamp()
                email = f"e2e_buyer_{ts}@example.com"
                cur = db.execute(
                    """
                    INSERT INTO users (name, email, phone, address, password_hash, role, is_active)
                    VALUES (?, ?, '09171234567', 'Lipa City Test Site', ?, 'customer', 1)
                    """,
                    ("E2E Buyer", email, generate_password_hash("Password123!")),
                )
                uid = cur.lastrowid
                self.created_user_ids.append(uid)
                db.commit()
                return {"id": uid, "name": "E2E Buyer", "email": email}

    def _create_test_product_with_variation(self, stock=40, price=350.0):
        with self.app.app_context():
            with db_session() as db:
                cat = db.execute("SELECT id FROM categories ORDER BY id LIMIT 1").fetchone()
                cur = db.execute(
                    """
                    INSERT INTO products (category_id, name, description, unit, price, stock_quantity, low_stock_threshold, image_url, is_active)
                    VALUES (?, ?, 'E2E Structural Test Material', 'pc', ?, ?, 10, '/static/images/products/cement-fortune.jpg', 1)
                    """,
                    (cat["id"], f"E2E Test Rebar {datetime.now().timestamp()}", price, stock),
                )
                pid = cur.lastrowid
                self.created_product_ids.append(pid)
                vcur = db.execute(
                    """
                    INSERT INTO product_variations (product_id, variation_name, price, stock_quantity, unit, is_available)
                    VALUES (?, '12mm Standard', ?, ?, 'pc', 1)
                    """,
                    (pid, price, stock),
                )
                vid = vcur.lastrowid
                db.commit()
                return pid, vid

    def test_01_registration_login_rbac_and_suspended_session_revocation(self):
        """Scenarios 1, 2, 20, 21 & User Management: Registration, login, RBAC, user edit, and live suspension logout."""
        anon = self._make_client()
        unique_email = f"e2e_reg_{datetime.now().timestamp()}@example.com"

        # 1. Customer Registration
        reg_resp = anon.post(
            "/register",
            data={
                "name": "E2E Builder",
                "email": unique_email,
                "phone": "09171234567",
                "address": "Brgy. Ayala, Lipa City, Batangas",
                "password": "Password123!",
                "confirm_password": "Password123!",
            },
            follow_redirects=True,
        )
        self.assertEqual(reg_resp.status_code, 200)

        with self.app.app_context():
            with db_session() as db:
                u = db.execute("SELECT * FROM users WHERE email = ?", (unique_email,)).fetchone()
                self.assertIsNotNone(u)
                self.created_user_ids.append(u["id"])
                uid = u["id"]

        # Duplicate registration rejected
        dup_resp = anon.post(
            "/register",
            data={
                "name": "Duplicate Builder",
                "email": unique_email,
                "phone": "09171234567",
                "address": "Lipa City",
                "password": "Password123!",
                "confirm_password": "Password123!",
            },
            follow_redirects=True,
        )
        self.assertIn(b"already exists", dup_resp.data)

        # 21. Invalid login credentials rejected
        bad_login = anon.post(
            "/login",
            data={"identifier": unique_email, "password": "WrongPassword999", "login_context": "customer"},
            follow_redirects=True,
        )
        self.assertIn(b"Invalid", bad_login.data)

        # 2. Valid customer login
        cust_client = self._make_client()
        ok_login = cust_client.post(
            "/login",
            data={"identifier": unique_email, "password": "Password123!", "login_context": "customer"},
            follow_redirects=False,
        )
        self.assertIn(ok_login.status_code, (302, 303))
        self.assertIn("/customer/catalog", ok_login.headers.get("Location", ""))

        # 20. Unauthorized RBAC blocked (customer cannot access admin or driver routes)
        self.assertIn(cust_client.get("/admin/orders").status_code, (302, 303, 403))
        self.assertIn(cust_client.get("/driver/dashboard").status_code, (302, 303, 403))

        # Admin edits user account & suspends customer while customer session is active
        admin_client = self._make_client(user_id=1, role="admin", name="Admin")
        edit_resp = admin_client.post(
            "/admin/access",
            data={
                "action": "edit_user",
                "user_id": uid,
                "name": "E2E Builder Updated",
                "email": unique_email,
                "phone": "09189998888",
                "address": "Updated Lipa Site",
                "new_password": "",
            },
            follow_redirects=True,
        )
        self.assertEqual(edit_resp.status_code, 200)
        self.assertIn(b"E2E Builder Updated", edit_resp.data)

        suspend_resp = admin_client.post(
            "/admin/access",
            data={"action": "toggle_active", "user_id": uid, "status": "suspended"},
            follow_redirects=True,
        )
        self.assertEqual(suspend_resp.status_code, 200)

        # Active session of suspended customer is immediately invalidated on next request!
        revoked_resp = cust_client.get("/customer/orders", follow_redirects=False)
        self.assertIn(revoked_resp.status_code, (302, 303))
        self.assertIn("/login", revoked_resp.headers.get("Location", ""))

    def test_02_category_product_inventory_and_init_db_persistence(self):
        """Scenarios 19, 22, 23: Category CRUD + FK guard, Product add/edit/archive/restore, init_db persistence, stock movements."""
        admin = self._make_client(user_id=1, role="admin", name="Admin")
        buyer = self._create_isolated_customer()
        cust_client = self._make_client(user_id=buyer["id"], role="customer", name=buyer["name"])

        # 23. Create Category
        cat_name = f"E2E Specialty Roofing {datetime.now().timestamp()}"
        resp = admin.post(
            "/admin/inventory",
            data={"action": "add_category", "category_name": cat_name, "category_description": "Test roofing line"},
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        with self.app.app_context():
            with db_session() as db:
                cat = db.execute("SELECT * FROM categories WHERE name = ?", (cat_name,)).fetchone()
                self.assertIsNotNone(cat)
                cid = cat["id"]
                self.created_category_ids.append(cid)

        # Edit Category
        updated_cat_name = cat_name + " Pro"
        admin.post(
            "/admin/inventory",
            data={
                "action": "update_category",
                "category_id": cid,
                "category_name": updated_cat_name,
                "category_description": "Updated desc",
            },
            follow_redirects=True,
        )

        # 22. Add Product inside new category
        prod_name = f"E2E Rib-Type Sheet {datetime.now().timestamp()}"
        admin.post(
            "/admin/inventory",
            data={
                "action": "add_product",
                "name": prod_name,
                "category_id": cid,
                "description": "Pre-painted longspan",
                "unit": "sheet",
                "price": "420.00",
                "stock_quantity": "30",
                "low_stock_threshold": "10",
                "image_url": "/static/images/products/cement-fortune.jpg",
            },
            follow_redirects=True,
        )
        with self.app.app_context():
            with db_session() as db:
                prod = db.execute("SELECT * FROM products WHERE name = ?", (prod_name,)).fetchone()
                self.assertIsNotNone(prod)
                pid = prod["id"]
                self.created_product_ids.append(pid)

        # Category delete MUST fail while product references it
        del_blocked = admin.post(
            "/admin/inventory",
            data={"action": "delete_category", "category_id": cid},
            follow_redirects=True,
        )
        self.assertIn(b"Cannot delete category", del_blocked.data)

        # Edit Product price & stock, then run init_db() to prove catalog seed does NOT overwrite admin changes!
        admin.post(
            "/admin/inventory",
            data={
                "action": "update_product",
                "product_id": pid,
                "name": prod_name,
                "category_id": cid,
                "description": "Pre-painted longspan updated",
                "unit": "sheet",
                "price": "465.50",
                "stock_quantity": "25",
                "low_stock_threshold": "8",
                "image_url": "/static/images/products/cement-fortune.jpg",
            },
            follow_redirects=True,
        )
        init_db()
        with self.app.app_context():
            with db_session() as db:
                after_init = db.execute("SELECT price, stock_quantity, is_active FROM products WHERE id = ?", (pid,)).fetchone()
                self.assertAlmostEqual(after_init["price"], 465.50)
                self.assertEqual(after_init["stock_quantity"], 25)
                self.assertEqual(after_init["is_active"], 1)

        # Customer storefront shows active product under category filter
        cat_page = cust_client.get(f"/customer/catalog?category={cid}")
        self.assertIn(prod_name.encode(), cat_page.data)

        # 19. Stock Movements: stock_in, excessive stock_out blocked, adjustment
        admin.post(
            "/admin/inventory",
            data={
                "action": "stock_movement",
                "product_id": pid,
                "movement_type": "stock_in",
                "quantity": "15",
                "reference": "SUP-100",
                "remarks": "Restock test",
            },
            follow_redirects=True,
        )
        over_out = admin.post(
            "/admin/inventory",
            data={
                "action": "stock_movement",
                "product_id": pid,
                "movement_type": "stock_out",
                "quantity": "999",
                "reference": "ERR",
                "remarks": "Should block",
            },
            follow_redirects=True,
        )
        self.assertIn(b"Insufficient stock", over_out.data)

        admin.post(
            "/admin/inventory",
            data={
                "action": "stock_movement",
                "product_id": pid,
                "movement_type": "adjustment",
                "quantity": "33",
                "reference": "AUDIT-1",
                "remarks": "Physical count",
            },
            follow_redirects=True,
        )
        with self.app.app_context():
            with db_session() as db:
                p_now = db.execute("SELECT stock_quantity FROM products WHERE id = ?", (pid,)).fetchone()
                self.assertEqual(p_now["stock_quantity"], 33)

        # Archive product -> hidden from customer storefront, visible in admin archived filter -> Restore product
        admin.post("/admin/inventory", data={"action": "archive_product", "product_id": pid}, follow_redirects=True)
        self.assertNotIn(prod_name.encode(), cust_client.get(f"/customer/catalog?category={cid}").data)
        self.assertIn(prod_name.encode(), admin.get("/admin/inventory?status=archived").data)

        admin.post("/admin/inventory", data={"action": "restore_product", "product_id": pid}, follow_redirects=True)
        self.assertIn(prod_name.encode(), cust_client.get(f"/customer/catalog?category={cid}").data)

        # Remove test product so category becomes empty, then verify empty category deletes cleanly
        with self.app.app_context():
            with db_session() as db:
                db.execute("DELETE FROM inventory_logs WHERE product_id = ?", (pid,))
                db.execute("DELETE FROM products WHERE id = ?", (pid,))
                db.commit()
                self.created_product_ids.remove(pid)

        del_ok = admin.post("/admin/inventory", data={"action": "delete_category", "category_id": cid}, follow_redirects=True)
        self.assertEqual(del_ok.status_code, 200)
        with self.app.app_context():
            with db_session() as db:
                self.assertIsNone(db.execute("SELECT id FROM categories WHERE id = ?", (cid,)).fetchone())
                self.created_category_ids.remove(cid)

    def test_03_full_qr_order_schedule_payment_dispatch_driver_lifecycle(self):
        """Scenarios 3-16 & 24: Browse -> Cart -> Checkout (single stock deduct) -> Schedule & Conflict guard -> QR Payment reject/verify -> Authorize -> Driver RBAC, GPS & Delivery."""
        pid, vid = self._create_test_product_with_variation(stock=50, price=250.0)
        cust = self._create_isolated_customer()

        with self.app.app_context():
            with db_session() as db:
                drivers = db.execute("SELECT * FROM users WHERE role = 'driver' AND is_active = 1 ORDER BY id LIMIT 2").fetchall()
                self.assertGreaterEqual(len(drivers), 1)
                drv1 = dict(drivers[0])
                drv2 = dict(drivers[1]) if len(drivers) > 1 else None

                # Create a second active test driver if only 1 active driver exists in DB so cross-driver RBAC is always tested!
                if not drv2:
                    d2_cur = db.execute(
                        """
                        INSERT INTO users (staff_id, name, email, phone, password_hash, role, is_active)
                        VALUES ('RML-DRV-E2E', 'E2E Other Driver', ?, '09170009999', ?, 'driver', 1)
                        """,
                        (f"e2e_drv2_{datetime.now().timestamp()}@rml.com", generate_password_hash("Password123!")),
                    )
                    d2_id = d2_cur.lastrowid
                    self.created_user_ids.append(d2_id)
                    drv2 = {"id": d2_id, "name": "E2E Other Driver"}

                u_tag = int(datetime.now().timestamp() * 1000) % 1000000
                t_cur = db.execute(
                    "INSERT INTO trucks (truck_code, plate_number, capacity, status) VALUES (?, ?, '5 Tons', 'available')",
                    (f"TRK-E2E-{u_tag}", f"E2E-{u_tag}"),
                )
                tid = t_cur.lastrowid
                self.created_truck_ids.append(tid)
                m_cur = db.execute(
                    "INSERT INTO trucks (truck_code, plate_number, capacity, status) VALUES (?, ?, '5 Tons', 'maintenance')",
                    (f"TRK-MNT-{u_tag}", f"MNT-{u_tag}"),
                )
                maint_tid = m_cur.lastrowid
                self.created_truck_ids.append(maint_tid)
                db.commit()

        cust_client = self._make_client(user_id=cust["id"], role="customer", name=cust["name"])
        admin_client = self._make_client(user_id=1, role="admin", name="Admin")
        drv1_client = self._make_client(user_id=drv1["id"], role="driver", name=drv1["name"])
        drv2_client = self._make_client(user_id=drv2["id"], role="driver", name=drv2["name"])

        # 3 & 4. Browse catalog & add to cart (verify stock cap at 50, then update to 10)
        self.assertEqual(cust_client.get("/customer/catalog?q=E2E+Test+Rebar").status_code, 200)
        over_cart = cust_client.post(
            "/customer/cart/add",
            data={"product_id": pid, "variation_id": vid, "quantity": 999},
            follow_redirects=True,
        )
        self.assertIn(b"adjusted to available stock", over_cart.data)

        cust_client.post(
            "/customer/cart/update",
            data={"cart_key": f"{pid}:{vid}", "quantity": 10},
            follow_redirects=True,
        )

        # Invalid phone rejected on checkout
        bad_phone_co = cust_client.post(
            "/customer/checkout",
            data={
                "recipient_name": cust["name"],
                "phone": "12345",
                "delivery_address": "Brgy. Sabang, Lipa City",
                "special_instructions": "[E2E-TEST] Gate 2",
            },
            follow_redirects=True,
        )
        self.assertIn(b"valid Philippine mobile number", bad_phone_co.data)

        # 5. Valid Checkout -> places order and deducts stock ONCE (50 -> 40)
        co_resp = cust_client.post(
            "/customer/checkout",
            data={
                "recipient_name": cust["name"],
                "phone": "09171234567",
                "delivery_address": "Brgy. Sabang, Lipa City",
                "special_instructions": "[E2E-TEST] Gate 2",
            },
            follow_redirects=False,
        )
        self.assertIn(co_resp.status_code, (302, 303))

        with self.app.app_context():
            with db_session() as db:
                order = dict(
                    db.execute(
                        "SELECT * FROM orders WHERE customer_id = ? ORDER BY id DESC LIMIT 1", (cust["id"],)
                    ).fetchone()
                )
                oid = order["id"]
                self.created_order_ids.append(oid)
                self.assertEqual(order["stock_deducted"], 1)
                v_after_co = db.execute("SELECT stock_quantity FROM product_variations WHERE id = ?", (vid,)).fetchone()
                p_after_co = db.execute("SELECT stock_quantity FROM products WHERE id = ?", (pid,)).fetchone()
                self.assertEqual(v_after_co["stock_quantity"], 40)
                self.assertEqual(p_after_co["stock_quantity"], 40)

        # 6 & 7. Order visible in Admin Orders; test Maintenance Truck block; Assign Schedule (NO double deduction!)
        self.assertIn(order["order_code"].encode(), admin_client.get("/admin/orders?tab=all").data)
        future_date = (datetime.now() + timedelta(days=12)).strftime("%Y-%m-%d")

        maint_resp = admin_client.post(
            f"/admin/orders/{oid}/assign-schedule",
            data={
                "assigned_date": future_date,
                "assigned_time_slot": "Morning (08:00 - 12:00)",
                "truck_id": maint_tid,
                "driver_id": drv1["id"],
                "approval_notes": "Maintenance test",
            },
            follow_redirects=True,
        )
        self.assertIn(b"maintenance", maint_resp.data)

        sched_resp = admin_client.post(
            f"/admin/orders/{oid}/assign-schedule",
            data={
                "assigned_date": future_date,
                "assigned_time_slot": "Morning (08:00 - 12:00)",
                "truck_id": tid,
                "driver_id": drv1["id"],
                "approval_notes": "Assigned E2E fleet",
            },
            follow_redirects=True,
        )
        self.assertEqual(sched_resp.status_code, 200)

        # Verify stock is STILL 40 (no double deduction on schedule assignment!)
        with self.app.app_context():
            with db_session() as db:
                self.assertEqual(
                    db.execute("SELECT stock_quantity FROM product_variations WHERE id = ?", (vid,)).fetchone()["stock_quantity"],
                    40,
                )
                deliv = dict(db.execute("SELECT * FROM deliveries WHERE order_id = ?", (oid,)).fetchone())
                did = deliv["id"]

        # Customer accepts proposed schedule
        accept_resp = cust_client.post(
            f"/customer/order/{oid}/accept-schedule",
            follow_redirects=False,
        )
        self.assertIn(accept_resp.status_code, (302, 303))

        # 8 & 24. Customer QR payment: short ref rejected -> valid ref submitted -> Admin rejects -> Customer resubmits -> Admin confirms
        bad_qr = cust_client.post(
            f"/customer/payment/{oid}",
            data={"action": "confirm_payment", "method": "qr", "reference_number": "12", "payer_name": cust["name"]},
            follow_redirects=True,
        )
        self.assertIn(b"valid QR transaction reference number", bad_qr.data)

        ok_qr = cust_client.post(
            f"/customer/payment/{oid}",
            data={"action": "confirm_payment", "method": "qr", "reference_number": "GCASH-99887766", "payer_name": cust["name"]},
            follow_redirects=True,
        )
        self.assertEqual(ok_qr.status_code, 200)

        with self.app.app_context():
            with db_session() as db:
                pay_row = db.execute("SELECT * FROM payments WHERE order_id = ?", (oid,)).fetchone()
                self.assertIsNotNone(pay_row)
                pay_id = pay_row["id"]

        # Admin rejects payment first
        admin_client.post(
            "/admin/payments",
            data={"action": "reject_payment", "payment_id": pay_id, "rejection_reason": "Typo in reference"},
            follow_redirects=True,
        )
        with self.app.app_context():
            with db_session() as db:
                self.assertEqual(
                    db.execute("SELECT order_status FROM orders WHERE id = ?", (oid,)).fetchone()["order_status"],
                    "payment_rejected",
                )

        # Customer resubmits corrected QR reference
        cust_client.post(
            f"/customer/payment/{oid}",
            data={"action": "confirm_payment", "method": "qr", "reference_number": "GCASH-99887766-OK", "payer_name": cust["name"]},
            follow_redirects=True,
        )

        # Admin verifies QR payment -> status becomes payment_verified
        admin_client.post(
            "/admin/payments",
            data={"action": "confirm_payment", "payment_id": pay_id},
            follow_redirects=True,
        )
        with self.app.app_context():
            with db_session() as db:
                self.assertEqual(
                    db.execute("SELECT order_status FROM orders WHERE id = ?", (oid,)).fetchone()["order_status"],
                    "payment_verified",
                )

        # 9. Admin authorizes delivery -> status becomes ready_for_dispatch
        auth_resp = admin_client.post(f"/admin/orders/{oid}/authorize-delivery", follow_redirects=True)
        self.assertEqual(auth_resp.status_code, 200)
        with self.app.app_context():
            with db_session() as db:
                self.assertEqual(
                    db.execute("SELECT order_status FROM orders WHERE id = ?", (oid,)).fetchone()["order_status"],
                    "ready_for_dispatch",
                )

        # 10 & 11. Assigned driver sees task on dashboard & schedule; unauthorized driver blocked!
        self.assertIn(order["order_code"].encode(), drv1_client.get("/driver/dashboard").data)
        sched_html = drv1_client.get("/driver/schedule").data
        self.assertIn(order["order_code"].encode(), sched_html)
        self.assertNotIn(b"Engr. Marco Reyes", sched_html)

        self.assertIn(drv2_client.get(f"/driver/delivery/{did}").status_code, (302, 303))
        self.assertEqual(drv2_client.get(f"/api/gps/delivery/{did}").status_code, 403)
        self.assertEqual(drv2_client.get(f"/api/gps/track/{did}").status_code, 403)
        self.assertEqual(
            drv2_client.post(f"/api/gps/update/{did}", json={"lat": 13.94, "lng": 121.16}).status_code,
            403,
        )

        # 12 & 13. Driver updates status loading -> en_route (truck becomes in_transit) & sends GPS
        drv1_client.post(
            f"/driver/delivery/{did}",
            data={"action": "update_status", "delivery_status": "loading"},
            follow_redirects=True,
        )
        drv1_client.post(
            f"/driver/delivery/{did}",
            data={"action": "update_status", "delivery_status": "en_route"},
            follow_redirects=True,
        )
        gps_resp = drv1_client.post(f"/api/gps/update/{did}", json={"lat": 13.9412, "lng": 121.1625})
        self.assertEqual(gps_resp.status_code, 200)

        with self.app.app_context():
            with db_session() as db:
                self.assertEqual(
                    db.execute("SELECT order_status FROM orders WHERE id = ?", (oid,)).fetchone()["order_status"],
                    "out_for_delivery",
                )
                self.assertEqual(
                    db.execute("SELECT status FROM trucks WHERE id = ?", (tid,)).fetchone()["status"],
                    "in_transit",
                )

        # Customer tracking & Admin deliveries reflect live out_for_delivery state
        customer_orders = cust_client.get("/customer/tracking", follow_redirects=True)
        self.assertEqual(customer_orders.status_code, 200)
        self.assertIn(order["order_code"].encode(), customer_orders.data)
        self.assertIn(order["order_code"].encode(), admin_client.get("/admin/deliveries").data)

        # Verify driver is blocked from confirming cash payment on a QR order
        qr_cash_block = drv1_client.post(
            f"/driver/delivery/{did}",
            data={"action": "confirm_cash_payment"},
            follow_redirects=True,
        )
        self.assertIn(b"Permission Denied", qr_cash_block.data)

        # 14 & 16. Blank recipient blocked; valid delivery completion marks delivered & frees truck
        blank_rec = drv1_client.post(
            f"/driver/delivery/{did}",
            data={"action": "confirm_delivered", "recipient_received_by": "   ", "delivery_notes": "Left at gate"},
            follow_redirects=True,
        )
        self.assertIn(b"recipient", blank_rec.data)

        done_resp = drv1_client.post(
            f"/driver/delivery/{did}",
            data={"action": "confirm_delivered", "recipient_received_by": "Foreman Dizon", "delivery_notes": "Signed DR"},
            follow_redirects=True,
        )
        self.assertEqual(done_resp.status_code, 200)

        with self.app.app_context():
            with db_session() as db:
                self.assertEqual(
                    db.execute("SELECT order_status FROM orders WHERE id = ?", (oid,)).fetchone()["order_status"],
                    "delivered",
                )
                self.assertEqual(
                    db.execute("SELECT status FROM trucks WHERE id = ?", (tid,)).fetchone()["status"],
                    "available",
                )

        # Completed order appears in Admin Completed tab, Customer Order History, and Driver Schedule History
        self.assertIn(order["order_code"].encode(), admin_client.get("/admin/orders?tab=completed").data)
        self.assertIn(order["order_code"].encode(), cust_client.get("/customer/orders").data)
        self.assertIn(order["order_code"].encode(), drv1_client.get("/driver/schedule").data)

    def test_04_cod_collection_and_cancellation_stock_restoration_and_refund(self):
        """Scenarios 17, 18, 24 & 25: Customer & Admin cancellation stock restoration, Payment Refund, Support & Reports CSV."""
        pid, vid = self._create_test_product_with_variation(stock=30, price=500.0)
        cust = self._create_isolated_customer()

        cust_client = self._make_client(user_id=cust["id"], role="customer", name=cust["name"])
        admin_client = self._make_client(user_id=1, role="admin", name="Admin")

        # --- Part A: Customer Places Order & Cancels -> Stock Restored Exactly Once ---
        cust_client.post("/customer/cart/add", data={"product_id": pid, "variation_id": vid, "quantity": 8})
        cust_client.post(
            "/customer/checkout",
            data={
                "recipient_name": cust["name"],
                "phone": "09171234567",
                "delivery_address": "Lipa Site A",
                "special_instructions": "[E2E-TEST] Cancel check",
            },
        )
        with self.app.app_context():
            with db_session() as db:
                o1 = dict(db.execute("SELECT * FROM orders WHERE customer_id = ? ORDER BY id DESC LIMIT 1", (cust["id"],)).fetchone())
                oid1 = o1["id"]
                self.created_order_ids.append(oid1)
                self.assertEqual(
                    db.execute("SELECT stock_quantity FROM product_variations WHERE id = ?", (vid,)).fetchone()["stock_quantity"],
                    22,
                )

        cust_client.post(
            f"/customer/order/{oid1}/cancel",
            data={"cancellation_reason": "Changed project specs"},
            follow_redirects=True,
        )
        with self.app.app_context():
            with db_session() as db:
                o1_after = db.execute("SELECT order_status, stock_restored FROM orders WHERE id = ?", (oid1,)).fetchone()
                self.assertEqual(o1_after["order_status"], "cancelled")
                self.assertEqual(o1_after["stock_restored"], 1)
                self.assertEqual(
                    db.execute("SELECT stock_quantity FROM product_variations WHERE id = ?", (vid,)).fetchone()["stock_quantity"],
                    30,
                )

        # --- Part B: Paid Order Cancelled by Admin -> Stock Restored + Payment Refunded ---
        cust_client.post("/customer/cart/add", data={"product_id": pid, "variation_id": vid, "quantity": 5})
        cust_client.post(
            "/customer/checkout",
            data={
                "recipient_name": cust["name"],
                "phone": "09171234567",
                "delivery_address": "Lipa Site B",
                "special_instructions": "[E2E-TEST] Admin cancel & refund",
            },
        )
        with self.app.app_context():
            with db_session() as db:
                o2 = dict(db.execute("SELECT * FROM orders WHERE customer_id = ? ORDER BY id DESC LIMIT 1", (cust["id"],)).fetchone())
                oid2 = o2["id"]
                self.created_order_ids.append(oid2)
                db.execute("UPDATE orders SET order_status = 'schedule_confirmed', schedule_status = 'accepted' WHERE id = ?", (oid2,))
                db.commit()

        cust_client.post(
            f"/customer/payment/{oid2}",
            data={"action": "confirm_payment", "method": "qr", "reference_number": "MAYA-55443322", "payer_name": cust["name"]},
        )
        with self.app.app_context():
            with db_session() as db:
                pay2 = dict(db.execute("SELECT * FROM payments WHERE order_id = ?", (oid2,)).fetchone())
        admin_client.post("/admin/payments", data={"action": "confirm_payment", "payment_id": pay2["id"]})

        # Admin cancels paid order -> stock goes back to 30
        admin_client.post(
            f"/admin/orders/{oid2}/cancel",
            data={"reason_category": "Customer request", "cancellation_notes": "Refund requested"},
            follow_redirects=True,
        )
        with self.app.app_context():
            with db_session() as db:
                self.assertEqual(
                    db.execute("SELECT stock_quantity FROM product_variations WHERE id = ?", (vid,)).fetchone()["stock_quantity"],
                    30,
                )

        # Admin marks payment as Refunded
        ref_resp = admin_client.post(
            "/admin/payments",
            data={"action": "refund_payment", "payment_id": pay2["id"]},
            follow_redirects=True,
        )
        self.assertEqual(ref_resp.status_code, 200)
        with self.app.app_context():
            with db_session() as db:
                self.assertEqual(
                    db.execute("SELECT payment_status FROM payments WHERE id = ?", (pay2["id"],)).fetchone()["payment_status"],
                    "refunded",
                )

        # --- Part C: Customer Support Ticket & Reports + CSV Export ---
        sup_resp = cust_client.post(
            "/customer/support",
            data={
                "topic": "order",
                "subject": "[E2E-TEST] Bulk Quote Inquiry",
                "order_code": o2["order_code"],
                "message": "Please confirm bulk cement lead time for next week.",
            },
            follow_redirects=True,
        )
        self.assertIn(b"inquiry has been submitted", sup_resp.data)

        rep_resp = admin_client.get("/admin/reports")
        self.assertEqual(rep_resp.status_code, 200)
        csv_resp = admin_client.get("/admin/reports/export")
        self.assertEqual(csv_resp.status_code, 200)
        self.assertIn("text/csv", csv_resp.headers.get("Content-Type", ""))
        self.assertIn(b"Order Code,Customer,Recipient", csv_resp.data)

    def test_05_cod_delivery_cash_collection_and_financial_sync(self):
        """Scenario 15: COD order submitted as pending, approved as payment_due, and marked paid upon driver cash collection."""
        pid, vid = self._create_test_product_with_variation(stock=25, price=1000.0)
        cust = self._create_isolated_customer()

        with self.app.app_context():
            with db_session() as db:
                drv = dict(db.execute("SELECT * FROM users WHERE role = 'driver' AND is_active = 1 ORDER BY id LIMIT 1").fetchone())
                c_tag = int(datetime.now().timestamp() * 1000) % 1000000
                t_cur = db.execute(
                    "INSERT INTO trucks (truck_code, plate_number, capacity, status) VALUES (?, ?, '5 Tons', 'available')",
                    (f"TRK-COD-{c_tag}", f"COD-{c_tag}"),
                )
                tid = t_cur.lastrowid
                self.created_truck_ids.append(tid)
                db.commit()

        cust_client = self._make_client(user_id=cust["id"], role="customer", name=cust["name"])
        admin_client = self._make_client(user_id=1, role="admin", name="Admin")
        drv_client = self._make_client(user_id=drv["id"], role="driver", name=drv["name"])

        cust_client.post("/customer/cart/add", data={"product_id": pid, "variation_id": vid, "quantity": 2})
        cust_client.post(
            "/customer/checkout",
            data={
                "recipient_name": cust["name"],
                "phone": "09171234567",
                "delivery_address": "Lipa COD Site",
                "special_instructions": "[E2E-TEST] COD test",
            },
        )
        with self.app.app_context():
            with db_session() as db:
                order = dict(db.execute("SELECT * FROM orders WHERE customer_id = ? ORDER BY id DESC LIMIT 1", (cust["id"],)).fetchone())
                oid = order["id"]
                self.created_order_ids.append(oid)

        future_date = (datetime.now() + timedelta(days=14)).strftime("%Y-%m-%d")
        admin_client.post(
            f"/admin/orders/{oid}/assign-schedule",
            data={
                "assigned_date": future_date,
                "assigned_time_slot": "Afternoon (13:00 - 17:00)",
                "truck_id": tid,
                "driver_id": drv["id"],
                "approval_notes": "COD run",
            },
        )
        cust_client.post(f"/customer/order/{oid}/accept-schedule")
        cust_client.post(
            f"/customer/payment/{oid}",
            data={"action": "confirm_payment", "method": "cash", "payer_name": cust["name"]},
        )

        with self.app.app_context():
            with db_session() as db:
                pay = dict(db.execute("SELECT * FROM payments WHERE order_id = ?", (oid,)).fetchone())
                deliv = dict(db.execute("SELECT * FROM deliveries WHERE order_id = ?", (oid,)).fetchone())
                self.assertEqual(pay["payment_status"], "pending")

        # Admin approves COD arrangement -> payment_status is payment_due, order_status is payment_verified
        admin_client.post("/admin/payments", data={"action": "confirm_payment", "payment_id": pay["id"]})
        with self.app.app_context():
            with db_session() as db:
                p_mid = db.execute("SELECT payment_status FROM payments WHERE id = ?", (pay["id"],)).fetchone()
                self.assertEqual(p_mid["payment_status"], "payment_due")

        admin_client.post(f"/admin/orders/{oid}/authorize-delivery")
        drv_client.post(f"/driver/delivery/{deliv['id']}", data={"action": "update_status", "delivery_status": "en_route"})

        # Delivery completion keeps COD payment_due until driver explicitly confirms cash collection
        drv_client.post(
            f"/driver/delivery/{deliv['id']}",
            data={"action": "confirm_delivered", "recipient_received_by": "Site Cashier", "delivery_notes": "Unloaded"},
            follow_redirects=True,
        )
        with self.app.app_context():
            with db_session() as db:
                self.assertEqual(
                    db.execute("SELECT payment_status FROM payments WHERE id = ?", (pay["id"],)).fetchone()["payment_status"],
                    "payment_due",
                )

        # Confirming COD cash collection marks payment 'paid' with collected_by
        ok_cod = drv_client.post(
            f"/driver/delivery/{deliv['id']}",
            data={
                "action": "confirm_cash_payment",
                "payment_notes": "Exact cash counted on site",
            },
            follow_redirects=True,
        )
        self.assertEqual(ok_cod.status_code, 200)
        with self.app.app_context():
            with db_session() as db:
                p_final = db.execute("SELECT payment_status, collected_by FROM payments WHERE id = ?", (pay["id"],)).fetchone()
                o_final = db.execute("SELECT order_status FROM orders WHERE id = ?", (oid,)).fetchone()
                self.assertEqual(p_final["payment_status"], "paid")
                self.assertEqual(p_final["collected_by"], drv["id"])
                self.assertEqual(o_final["order_status"], "delivered")


if __name__ == "__main__":
    unittest.main()
