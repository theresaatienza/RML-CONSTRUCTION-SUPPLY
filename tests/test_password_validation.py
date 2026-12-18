"""Registration password policy and password helper rendering tests."""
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


class TestPasswordValidation(unittest.TestCase):
    def setUp(self):
        app.config["TESTING"] = True
        app.config["WTF_CSRF_ENABLED"] = False
        self.client = app.test_client()

    def _registration_data(self, password, email="password-policy-test@example.com", confirm=None):
        return {
            "name": "Password Policy Test",
            "email": email,
            "phone": "09171112233",
            "address": "Lipa City",
            "password": password,
            "confirm_password": password if confirm is None else confirm,
        }

    def test_registration_password_rules_and_successful_signup(self):
        res = self.client.get("/register")
        self.assertEqual(res.status_code, 200)
        html = res.get_data(as_text=True)
        for removed in ('strengthBar', 'strengthLabel', 'id="ruleLength"', 'id="ruleUpper"', 'id="ruleSpecial"'):
            self.assertNotIn(removed, html)
        self.assertNotIn('<div class="card bg-light border p-2 mb-2 rounded-2">', html)
        self.assertIn('id="passwordHelper"', html)
        self.assertIn("Use at least 8 characters with uppercase, lowercase, a number, and a special character.", html)
        self.assertIn("togglePassword('regPassword', this)", html)
        self.assertIn("togglePassword('regConfirmPassword', this)", html)
        self.assertIn("Password must be at least 8 characters and include uppercase, lowercase, a number, and a special character.", html)
        self.assertIn("Password meets all requirements.", html)

        invalid_cases = (
            ("password123!", "uppercase letter"),
            ("PASSWORD123!", "lowercase letter"),
            ("Password!Special", "number (0-9)"),
            ("Password12345", "special character"),
            ("Sh0rt!", "at least 8 characters"),
            ("Space in@Password123", "must not contain spaces"),
        )
        for password, expected_error in invalid_cases:
            with self.subTest(password=password):
                response = self.client.post(
                    "/register",
                    data=self._registration_data(password),
                    follow_redirects=True,
                )
                self.assertIn(expected_error, response.get_data(as_text=True))

        mismatch = self.client.post(
            "/register",
            data=self._registration_data("Valid@Password2026", confirm="DifferentPassword@2026"),
            follow_redirects=True,
        )
        self.assertIn("Passwords do not match", mismatch.get_data(as_text=True))

        email = f"password-policy-{uuid.uuid4().hex}@example.com"
        try:
            success = self.client.post(
                "/register",
                data=self._registration_data("SecurePassword#2026", email=email),
                follow_redirects=True,
            )
            self.assertEqual(success.status_code, 200)
            self.assertTrue(
                "Account created successfully" in success.get_data(as_text=True)
                or "Customer Portal" in success.get_data(as_text=True)
            )
        finally:
            conn = get_db()
            conn.execute("DELETE FROM users WHERE email = ?", (email,))
            conn.commit()
            conn.close()


if __name__ == "__main__":
    unittest.main()
