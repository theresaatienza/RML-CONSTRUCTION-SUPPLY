"""Comprehensive UI, authentication, redirect, and RBAC tests for Customer, Admin, and Driver login pages."""
import os
import sys
import unittest
from werkzeug.security import generate_password_hash

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from tests._bootstrap import ensure_test_database
ensure_test_database()

from app import app
from app.models import get_db


class TestRoleLoginPages(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        conn = get_db()
        cls.test_Accounts = [
            ("Test Customer Login", "qa_cust_login@rml.test", "CUST-QA", "customer", "TestPass2026!"),
            ("Test Admin Login", "qa_admin_login@rml.test", "ADM-QA99", "admin", "AdminPass2026!"),
            ("Test Driver Login", "qa_driver_login@rml.test", "DRV-QA99", "driver", "DriverPass2026!"),
        ]
        for name, email, staff_id, role, raw_pwd in cls.test_Accounts:
            conn.execute("DELETE FROM users WHERE LOWER(email) = ?", (email,))
            conn.execute(
                """
                INSERT INTO users (name, email, phone, address, staff_id, password_hash, role, is_active, is_verified)
                VALUES (?, ?, '09170000000', 'Lipa City, Batangas', ?, ?, ?, 1, 1)
                """,
                (name, email, staff_id, generate_password_hash(raw_pwd), role),
            )
        conn.commit()
        conn.close()

    @classmethod
    def tearDownClass(cls):
        conn = get_db()
        for _, email, _, _, _ in cls.test_Accounts:
            conn.execute("DELETE FROM users WHERE LOWER(email) = ?", (email,))
        conn.commit()
        conn.close()

    def setUp(self):
        self.app = app
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()

    def test_01_unified_design_system_and_role_specific_content(self):
        # 1. Customer Login
        r_cust = self.client.get("/login")
        self.assertEqual(r_cust.status_code, 200)
        h_cust = r_cust.get_data(as_text=True)
        self.assertIn("rml-auth-shell", h_cust)
        self.assertIn("rml-auth-card", h_cust)
        self.assertIn("Welcome Back!", h_cust)
        self.assertIn("Sign in to your RML Construction Supply account to continue shopping.", h_cust)
        self.assertIn('name="remember_me"', h_cust)
        self.assertIn("Forgot password?", h_cust)
        self.assertIn("Create Account", h_cust)
        self.assertIn("togglePasswordVisibility", h_cust)
        self.assertIn("rml-auth-panel-logo", h_cust)
        self.assertIn("BUILDING QUALITY.", h_cust)
        self.assertIn("BUILDING THE FUTURE.", h_cust)
        self.assertNotIn("Customer Account", h_cust)
        self.assertNotIn("bi-bag-check-fill", h_cust)
        self.assertNotIn("figma_auth_hero.png", h_cust)
        self.assertNotIn("microsoft_icon.svg", h_cust)

        # 1b. Customer Register matches exact same unified rml-auth-* design system
        r_reg = self.client.get("/register")
        self.assertEqual(r_reg.status_code, 200)
        h_reg = r_reg.get_data(as_text=True)
        self.assertIn("rml-auth-shell", h_reg)
        self.assertIn("rml-auth-brand-panel", h_reg)
        self.assertIn("rml-auth-form-stage--register", h_reg)
        self.assertIn("rml-auth-card rml-auth-card--wide rml-auth-card--register", h_reg)
        self.assertIn("Create Account", h_reg)
        self.assertIn('id="agreeTerms"', h_reg)
        self.assertIn("Terms and Conditions", h_reg)
        self.assertIn("rml-auth-input", h_reg)
        self.assertIn("rml-google-btn", h_reg)
        self.assertNotIn("figma-auth-screen-layout", h_reg)
        self.assertNotIn("Customer Account", h_reg)

        # 2. Admin Login
        r_adm = self.client.get("/admin/login")
        self.assertEqual(r_adm.status_code, 200)
        h_adm = r_adm.get_data(as_text=True)
        self.assertIn("rml-auth-shell", h_adm)
        self.assertIn("rml-auth-card", h_adm)
        self.assertIn("Administrator Login", h_adm)
        self.assertIn("Access the RML Construction Supply administration portal.", h_adm)
        self.assertIn("togglePasswordVisibility", h_adm)
        # Ensure base.html customer navbar is NOT rendered on Admin Login
        self.assertNotIn("Browse Catalog", h_adm)
        self.assertNotIn("figma_auth_hero.png", h_adm)

        # 3. Driver Login
        r_drv = self.client.get("/driver/login")
        self.assertEqual(r_drv.status_code, 200)
        h_drv = r_drv.get_data(as_text=True)
        self.assertIn("rml-auth-shell", h_drv)
        self.assertIn("rml-auth-card", h_drv)
        self.assertIn("Driver Portal", h_drv)
        self.assertIn("Sign in to manage your assigned deliveries and delivery activities.", h_drv)
        self.assertIn("togglePasswordVisibility", h_drv)
        # Ensure base.html customer navbar is NOT rendered on Driver Login
        self.assertNotIn("Browse Catalog", h_drv)
        self.assertNotIn("figma_auth_hero.png", h_drv)

    def test_02_customer_authentication_remember_me_and_next_redirect(self):
        # Invalid password preserves email and displays clear error
        bad = self.client.post("/login", data={"identifier": "qa_cust_login@rml.test", "password": "WrongPassword!"})
        self.assertEqual(bad.status_code, 200)
        bad_html = bad.get_data(as_text=True)
        self.assertIn("Invalid email or password.", bad_html)
        self.assertIn('value="qa_cust_login@rml.test"', bad_html)

        # Valid login with Remember Me + next redirect
        ok = self.client.post(
            "/login?next=/customer/catalog",
            data={"identifier": "qa_cust_login@rml.test", "password": "TestPass2026!", "remember_me": "1"},
            follow_redirects=False,
        )
        self.assertEqual(ok.status_code, 302)
        self.assertTrue(ok.headers["Location"].endswith("/customer/catalog"))
        with self.client.session_transaction() as sess:
            self.assertEqual(sess.get("role"), "customer")
            self.assertTrue(sess.permanent)

        # Logout clears session
        out = self.client.get("/logout", follow_redirects=False)
        self.assertEqual(out.status_code, 302)
        self.assertIn("/login", out.headers["Location"])

    def test_03_admin_authentication_and_strict_role_isolation(self):
        # Customer blocked on /admin/login
        cust_try = self.client.post(
            "/admin/login",
            data={"identifier": "qa_cust_login@rml.test", "password": "TestPass2026!"},
        )
        self.assertIn("Access denied. Authorized administrative personnel only.", cust_try.get_data(as_text=True))

        # Driver blocked on /admin/login
        drv_try = self.client.post(
            "/admin/login",
            data={"identifier": "qa_driver_login@rml.test", "password": "DriverPass2026!"},
        )
        self.assertIn("Access denied. Authorized administrative personnel only.", drv_try.get_data(as_text=True))

        # Admin blocked on customer /login (redirected to /admin/login)
        adm_on_cust = self.client.post(
            "/login",
            data={"identifier": "qa_admin_login@rml.test", "password": "AdminPass2026!"},
            follow_redirects=False,
        )
        self.assertEqual(adm_on_cust.status_code, 302)
        self.assertIn("/admin/login", adm_on_cust.headers["Location"])

        # Admin succeeds on /admin/login via Staff ID
        adm_ok = self.client.post(
            "/admin/login",
            data={"identifier": "ADM-QA99", "password": "AdminPass2026!"},
            follow_redirects=False,
        )
        self.assertEqual(adm_ok.status_code, 302)
        self.assertIn("/admin/dashboard", adm_ok.headers["Location"])

        self.client.get("/admin/logout")

    def test_04_driver_authentication_and_strict_role_isolation(self):
        # Customer blocked on /driver/login
        cust_try = self.client.post(
            "/driver/login",
            data={"identifier": "qa_cust_login@rml.test", "password": "TestPass2026!"},
        )
        self.assertIn("Access denied. Authorized delivery drivers only.", cust_try.get_data(as_text=True))

        # Admin blocked on /driver/login
        adm_try = self.client.post(
            "/driver/login",
            data={"identifier": "qa_admin_login@rml.test", "password": "AdminPass2026!"},
        )
        self.assertIn("Access denied. Authorized delivery drivers only.", adm_try.get_data(as_text=True))

        # Driver blocked on customer /login (redirected to /driver/login)
        drv_on_cust = self.client.post(
            "/login",
            data={"identifier": "qa_driver_login@rml.test", "password": "DriverPass2026!"},
            follow_redirects=False,
        )
        self.assertEqual(drv_on_cust.status_code, 302)
        self.assertIn("/driver/login", drv_on_cust.headers["Location"])

        # Driver succeeds on /driver/login via Staff ID
        drv_ok = self.client.post(
            "/driver/login",
            data={"identifier": "DRV-QA99", "password": "DriverPass2026!"},
            follow_redirects=False,
        )
        self.assertEqual(drv_ok.status_code, 302)
        self.assertIn("/driver/dashboard", drv_ok.headers["Location"])

        self.client.get("/driver/logout")


if __name__ == "__main__":
    unittest.main()
