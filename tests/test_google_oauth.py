import os
import sys
import time
import unittest
from urllib.parse import parse_qs, urlparse
from unittest.mock import MagicMock, patch
from werkzeug.security import generate_password_hash

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tests._bootstrap import ensure_test_database
ensure_test_database()

from app import app
from app.models import get_db


class TestGoogleOAuth2Flow(unittest.TestCase):
    """Comprehensive tests covering Server-Side OAuth 2.0 Authorization Code flow, ID-token security, and customer linking."""

    TEST_CLIENT_ID = "test-client-123.apps.googleusercontent.com"
    TEST_CLIENT_SECRET = "test-secret-xyz"
    TEST_REDIRECT_URI = "http://192.168.1.133:5000/auth/google/callback"

    def setUp(self):
        self.app = app
        self.app.config["TESTING"] = True
        self.app.config["WTF_CSRF_ENABLED"] = False
        self.client = self.app.test_client()
        self.created_emails = []

    def tearDown(self):
        with self.app.app_context():
            db = get_db()
            for email in self.created_emails:
                row = db.execute("SELECT id FROM users WHERE LOWER(email) = ?", (email.lower(),)).fetchone()
                if row:
                    uid = row["id"]
                    db.execute("DELETE FROM notifications WHERE user_id = ?", (uid,))
                    db.execute("DELETE FROM cart_items WHERE user_id = ?", (uid,))
                    db.execute("DELETE FROM access_logs WHERE affected_user_id = ? OR performed_by = ?", (uid, uid))
                    db.execute("DELETE FROM users WHERE id = ?", (uid,))
            db.commit()
            db.close()

    def _oauth_env(self):
        return patch.dict(
            os.environ,
            {
                "GOOGLE_CLIENT_ID": self.TEST_CLIENT_ID,
                "GOOGLE_CLIENT_SECRET": self.TEST_CLIENT_SECRET,
                "GOOGLE_REDIRECT_URI": self.TEST_REDIRECT_URI,
            },
        )

    def _mock_token_exchange_and_id_verify(self, claims):
        token_resp = MagicMock()
        token_resp.status_code = 200
        token_resp.content = b'{"id_token": "mock.jwt.token"}'
        token_resp.json.return_value = {"id_token": "mock.jwt.token", "token_type": "Bearer"}
        return (
            patch("app.routes.auth.http_requests.post", return_value=token_resp),
            patch("app.routes.auth.google_id_token.verify_oauth2_token", return_value=claims),
        )

    def test_01_missing_credentials_graceful_handling(self):
        """Missing GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET shows clear config notice instead of faking login."""
        with patch.dict(os.environ, {"GOOGLE_CLIENT_ID": "", "GOOGLE_CLIENT_SECRET": ""}):
            self.app.config["GOOGLE_CLIENT_ID"] = ""
            self.app.config["GOOGLE_CLIENT_SECRET"] = ""
            r_login = self.client.get("/login")
            html = r_login.get_data(as_text=True)
            self.assertEqual(r_login.status_code, 200)
            self.assertIn("Continue with Google", html)
            self.assertIn('data-oauth-ready="0"', html)

            r_init = self.client.get("/auth/google/login?next=/customer/checkout", follow_redirects=False)
            self.assertEqual(r_init.status_code, 302)
            self.assertIn("/login?next=/customer/checkout", r_init.headers["Location"])

            r_back = self.client.get(r_init.headers["Location"])
            self.assertIn("GOOGLE_CLIENT_ID", r_back.get_data(as_text=True))

    def test_02_configured_login_button_and_checkout_redirect_flow(self):
        """First-time Google registration opens consent URL, creates customer, and preserves checkout destination."""
        new_email = f"google_new_{int(time.time() * 1000)}@gmail.com"
        self.created_emails.append(new_email)

        with self._oauth_env():
            # 1. Guest hitting Checkout gets redirected to /login?next=/customer/checkout
            r_co = self.client.get("/customer/checkout", follow_redirects=False)
            self.assertEqual(r_co.status_code, 302)
            self.assertIn("/login?next=/customer/checkout", r_co.headers["Location"])

            login_html = self.client.get(r_co.headers["Location"]).get_data(as_text=True)
            self.assertIn('data-oauth-ready="1"', login_html)
            self.assertIn("rml-google-btn", login_html)
            self.assertIn("google_icon.svg", login_html)
            self.assertIn("const isOAuthReady = true;", login_html)

            # 2. Clicking Continue with Google hits /auth/google/login?next=/customer/checkout
            r_auth = self.client.get("/auth/google/login?next=/customer/checkout", follow_redirects=False)
            self.assertEqual(r_auth.status_code, 302)
            parsed = urlparse(r_auth.headers["Location"])
            self.assertEqual(parsed.netloc, "accounts.google.com")
            self.assertEqual(parsed.path, "/o/oauth2/v2/auth")
            qs = parse_qs(parsed.query)
            self.assertEqual(qs["client_id"][0], self.TEST_CLIENT_ID)
            self.assertEqual(qs["redirect_uri"][0], self.TEST_REDIRECT_URI)
            self.assertEqual(qs["response_type"][0], "code")
            self.assertIn("openid", qs["scope"][0])
            self.assertIn("email", qs["scope"][0])
            state = qs["state"][0]

            # 3. Google redirects back with authorization code & state
            claims = {
                "iss": "https://accounts.google.com",
                "aud": self.TEST_CLIENT_ID,
                "exp": int(time.time()) + 3600,
                "sub": f"gsub_{int(time.time() * 1000)}",
                "email": new_email,
                "email_verified": True,
                "name": "Elena Google Buyer",
                "picture": "https://lh3.googleusercontent.com/a/mock-avatar",
            }
            p_post, p_ver = self._mock_token_exchange_and_id_verify(claims)
            with p_post as mock_post, p_ver:
                r_cb = self.client.get(
                    f"/auth/google/callback?code=auth_code_abc&state={state}",
                    follow_redirects=False,
                )
                self.assertEqual(r_cb.status_code, 302)
                # Preserved original Checkout destination!
                self.assertTrue(r_cb.headers["Location"].endswith("/customer/checkout"))
                # Verified client_secret sent ONLY server-to-server to oauth2.googleapis.com
                call_kwargs = mock_post.call_args.kwargs
                self.assertEqual(call_kwargs["data"]["client_secret"], self.TEST_CLIENT_SECRET)
                self.assertEqual(call_kwargs["data"]["redirect_uri"], self.TEST_REDIRECT_URI)

            # Verify DB created customer cleanly with customer role only
            with self.app.app_context():
                db = get_db()
                u = db.execute("SELECT * FROM users WHERE LOWER(email) = ?", (new_email,)).fetchone()
                self.assertIsNotNone(u)
                self.assertEqual(u["role"], "customer")
                self.assertEqual(u["auth_provider"], "google")
                self.assertEqual(u["google_id"], claims["sub"])
                self.assertEqual(u["is_verified"], 1)
                db.close()

    def test_03_existing_google_login_and_duplicate_prevention(self):
        """Existing Google customer signs in cleanly without creating duplicate account rows."""
        email = f"google_existing_{int(time.time() * 1000)}@gmail.com"
        sub = f"gsub_existing_{int(time.time() * 1000)}"
        self.created_emails.append(email)

        with self.app.app_context():
            db = get_db()
            db.execute(
                """
                INSERT INTO users (name, email, phone, address, password_hash, role, is_active, is_verified, google_id, auth_provider)
                VALUES ('Returning Google User', ?, '09171234567', 'Lipa City', ?, 'customer', 1, 1, ?, 'google')
                """,
                (email, generate_password_hash("unused_random"), sub),
            )
            db.commit()
            db.close()

        with self._oauth_env():
            r_auth = self.client.get("/auth/google/login", follow_redirects=False)
            state = parse_qs(urlparse(r_auth.headers["Location"]).query)["state"][0]
            claims = {
                "iss": "accounts.google.com",
                "aud": self.TEST_CLIENT_ID,
                "exp": int(time.time()) + 3600,
                "sub": sub,
                "email": email.upper(),
                "email_verified": True,
                "name": "Returning Google User",
                "picture": "https://lh3.googleusercontent.com/a/new-pic",
            }
            p_post, p_ver = self._mock_token_exchange_and_id_verify(claims)
            with p_post, p_ver:
                r_cb = self.client.get(f"/auth/google/callback?code=code_2&state={state}", follow_redirects=False)
                self.assertEqual(r_cb.status_code, 302)
                self.assertTrue(r_cb.headers["Location"].endswith("/customer/catalog"))

        with self.app.app_context():
            db = get_db()
            count = db.execute("SELECT COUNT(*) FROM users WHERE LOWER(email) = ?", (email,)).fetchone()[0]
            row = db.execute("SELECT avatar_url FROM users WHERE LOWER(email) = ?", (email,)).fetchone()
            db.close()
            self.assertEqual(count, 1)
            self.assertEqual(row["avatar_url"], "https://lh3.googleusercontent.com/a/new-pic")

    def test_04_existing_email_password_account_links_safely(self):
        """Verified Google login safely links an existing email/password customer while preserving password login."""
        email = f"hybrid_cust_{int(time.time() * 1000)}@gmail.com"
        sub = f"gsub_hybrid_{int(time.time() * 1000)}"
        self.created_emails.append(email)

        with self.app.app_context():
            db = get_db()
            db.execute(
                """
                INSERT INTO users (name, email, phone, address, password_hash, role, is_active, is_verified, auth_provider)
                VALUES ('Hybrid Customer', ?, '09171234567', 'Lipa City', ?, 'customer', 1, 1, 'local')
                """,
                (email, generate_password_hash("LocalPass123!"),),
            )
            db.commit()
            db.close()

        with self._oauth_env():
            r_auth = self.client.get("/auth/google/login", follow_redirects=False)
            state = parse_qs(urlparse(r_auth.headers["Location"]).query)["state"][0]
            claims = {
                "iss": "https://accounts.google.com",
                "aud": self.TEST_CLIENT_ID,
                "exp": int(time.time()) + 3600,
                "sub": sub,
                "email": email,
                "email_verified": True,
                "name": "Hybrid Customer",
            }
            p_post, p_ver = self._mock_token_exchange_and_id_verify(claims)
            with p_post, p_ver:
                r_cb = self.client.get(f"/auth/google/callback?code=code_3&state={state}", follow_redirects=False)
                self.assertEqual(r_cb.status_code, 302)

        # Logout and confirm email/password sign-in STILL works!
        self.client.get("/logout")
        pwd_resp = self.client.post("/login", data={"identifier": email, "password": "LocalPass123!"}, follow_redirects=False)
        self.assertEqual(pwd_resp.status_code, 302)
        self.assertTrue(pwd_resp.headers["Location"].endswith("/customer/catalog"))

        # Confirm attempting to hijack this email from a DIFFERENT google_id is rejected
        self.client.get("/logout")
        with self._oauth_env():
            r_auth2 = self.client.get("/auth/google/login", follow_redirects=False)
            state2 = parse_qs(urlparse(r_auth2.headers["Location"]).query)["state"][0]
            bad_claims = {
                "iss": "https://accounts.google.com",
                "aud": self.TEST_CLIENT_ID,
                "exp": int(time.time()) + 3600,
                "sub": "different_attacker_sub_999",
                "email": email,
                "email_verified": True,
                "name": "Spoofer",
            }
            p_post2, p_ver2 = self._mock_token_exchange_and_id_verify(bad_claims)
            with p_post2, p_ver2:
                r_hijack = self.client.get(f"/auth/google/callback?code=c4&state={state2}", follow_redirects=True)
                self.assertIn("already linked to a different Google account", r_hijack.get_data(as_text=True))
                with self.client.session_transaction() as sess:
                    self.assertNotIn("user_id", sess)

    def test_05_cancelled_and_invalid_token_security_checks(self):
        """Cancelled auth, CSRF state mismatch, expired/wrong-aud/wrong-iss/unverified-email tokens are blocked."""
        with self._oauth_env():
            # 1. Cancelled authentication preserves ?next=/customer/checkout
            r_init = self.client.get("/auth/google/login?next=/customer/checkout", follow_redirects=False)
            r_cancel = self.client.get("/auth/google/callback?error=access_denied", follow_redirects=True)
            self.assertIn("cancelled", r_cancel.get_data(as_text=True).lower())
            with self.client.session_transaction() as sess:
                self.assertNotIn("user_id", sess)

            # 2. CSRF state mismatch rejected
            self.client.get("/auth/google/login", follow_redirects=False)
            r_csrf = self.client.get("/auth/google/callback?code=abc&state=tampered_state", follow_redirects=True)
            self.assertIn("Security validation failed", r_csrf.get_data(as_text=True))

            # 3. Expired, wrong audience, wrong issuer, or unverified email tokens rejected via /auth/google too
            invalid_cases = [
                ("expired", {"iss": "https://accounts.google.com", "aud": self.TEST_CLIENT_ID, "exp": int(time.time()) - 60, "sub": "s1", "email": "x@gmail.com", "email_verified": True}),
                ("wrong_aud", {"iss": "https://accounts.google.com", "aud": "other-app.apps.googleusercontent.com", "exp": int(time.time()) + 300, "sub": "s1", "email": "x@gmail.com", "email_verified": True}),
                ("wrong_iss", {"iss": "https://evil.example.com", "aud": self.TEST_CLIENT_ID, "exp": int(time.time()) + 300, "sub": "s1", "email": "x@gmail.com", "email_verified": True}),
                ("unverified", {"iss": "https://accounts.google.com", "aud": self.TEST_CLIENT_ID, "exp": int(time.time()) + 300, "sub": "s1", "email": "x@gmail.com", "email_verified": False}),
            ]
            for label, bad_claims in invalid_cases:
                with patch("app.routes.auth.google_id_token.verify_oauth2_token", return_value=bad_claims):
                    resp = self.client.post("/auth/google", json={"credential": "dummy.jwt"})
                    self.assertEqual(resp.status_code, 400, f"Case '{label}' should be rejected with 400")
                    self.assertFalse(resp.get_json()["success"])

    def test_06_admin_and_driver_restricted_from_google_login(self):
        """Admin and Driver accounts must never authenticate or escalate roles via Google OAuth."""
        adm_email = f"qa_adm_google_{int(time.time() * 1000)}@rml.test"
        drv_email = f"qa_drv_google_{int(time.time() * 1000)}@rml.test"
        self.created_emails.extend([adm_email, drv_email])

        with self.app.app_context():
            db = get_db()
            db.execute(
                "INSERT INTO users (name, email, phone, address, password_hash, role, is_active, is_verified) VALUES ('QA Adm', ?, '09170000001', 'HQ', ?, 'admin', 1, 1)",
                (adm_email, generate_password_hash("Admin123!")),
            )
            db.execute(
                "INSERT INTO users (name, email, phone, address, password_hash, role, is_active, is_verified) VALUES ('QA Drv', ?, '09170000002', 'Yard', ?, 'driver', 1, 1)",
                (drv_email, generate_password_hash("Driver123!")),
            )
            db.commit()
            db.close()

        with self._oauth_env():
            for email, expected_redirect in [(adm_email, "/admin/login"), (drv_email, "/driver/login")]:
                r_auth = self.client.get("/auth/google/login", follow_redirects=False)
                state = parse_qs(urlparse(r_auth.headers["Location"]).query)["state"][0]
                claims = {
                    "iss": "https://accounts.google.com",
                    "aud": self.TEST_CLIENT_ID,
                    "exp": int(time.time()) + 3600,
                    "sub": f"sub_{email}",
                    "email": email,
                    "email_verified": True,
                    "name": "Staff User",
                }
                p_post, p_ver = self._mock_token_exchange_and_id_verify(claims)
                with p_post, p_ver:
                    r_cb = self.client.get(f"/auth/google/callback?code=staff_c&state={state}", follow_redirects=False)
                    self.assertEqual(r_cb.status_code, 302)
                    self.assertIn(expected_redirect, r_cb.headers["Location"])
                    with self.client.session_transaction() as sess:
                        self.assertNotIn("user_id", sess)


if __name__ == "__main__":
    unittest.main()
