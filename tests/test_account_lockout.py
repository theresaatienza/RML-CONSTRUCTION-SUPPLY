from datetime import datetime, timedelta, timezone
import json
import os
import sqlite3
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tests._bootstrap import ensure_test_database
ensure_test_database()

from werkzeug.security import generate_password_hash
from app import app
from app.models import get_db
from app.utils.security import (
    MANILA_TZ,
    check_login_rate_limit,
    now_manila,
    record_login_failure,
    reset_login_failures,
)


class AccountLockoutUnitTests(unittest.TestCase):
    """Isolated unit tests for 15-minute lockout, auto-expiration, counter reset, and timezone alignment."""

    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(
            """
            CREATE TABLE users (
                id INTEGER PRIMARY KEY,
                email TEXT,
                failed_login_attempts INTEGER DEFAULT 0,
                locked_until TEXT
            );
            INSERT INTO users (id, email, failed_login_attempts, locked_until)
            VALUES (1, 'user@example.com', 0, NULL);
            """
        )

    def tearDown(self):
        self.conn.close()

    def _get_user(self):
        return self.conn.execute("SELECT * FROM users WHERE id = 1").fetchone()

    def test_five_failures_trigger_15_min_lockout_and_active_enforcement(self):
        t0 = datetime(2026, 12, 19, 10, 0, 0)
        for expected in range(1, 5):
            record_login_failure(self.conn, 1, now=t0)
            u = self._get_user()
            self.assertEqual(u["failed_login_attempts"], expected)
            self.assertIsNone(u["locked_until"])
            locked, rem = check_login_rate_limit(self.conn, u, now=t0)
            self.assertFalse(locked)
            self.assertEqual(rem, 0)

        # 5th failure locks for exact 15 minutes
        record_login_failure(self.conn, 1, now=t0)
        u = self._get_user()
        self.assertEqual(u["failed_login_attempts"], 5)
        self.assertEqual(u["locked_until"], "2026-12-19 10:15:00")

        # Active at +1 min (14 min remaining) and +14m59s (1 min remaining)
        locked_1m, rem_1m = check_login_rate_limit(self.conn, u, now=t0 + timedelta(minutes=1))
        self.assertTrue(locked_1m)
        self.assertEqual(rem_1m, 14)

        locked_last_sec, rem_last_sec = check_login_rate_limit(
            self.conn, u, now=t0 + timedelta(minutes=14, seconds=59)
        )
        self.assertTrue(locked_last_sec)
        self.assertEqual(rem_last_sec, 1)

    def test_expired_lockout_auto_unlocks_and_resets_counter_preventing_perpetual_relock(self):
        """Regression test: after 15 minutes expire, counter resets to 0 and 1 wrong password does NOT re-lock."""
        t0 = datetime(2026, 12, 19, 10, 0, 0)
        # Simulate historical stuck state (attempts=8, locked_until=10:15:00)
        self.conn.execute(
            "UPDATE users SET failed_login_attempts = 8, locked_until = '2026-12-19 10:15:00' WHERE id = 1"
        )
        self.conn.commit()

        # At exact expiration (10:15:00), check_login_rate_limit unlocks and resets DB state
        t_exp = t0 + timedelta(minutes=15)
        locked, rem = check_login_rate_limit(self.conn, self._get_user(), now=t_exp)
        self.assertFalse(locked)
        self.assertEqual(rem, 0)

        u_after = self._get_user()
        self.assertEqual(u_after["failed_login_attempts"], 0)
        self.assertIsNone(u_after["locked_until"])

        # Even if record_login_failure is called directly on an expired lockout without prior check,
        # a single new failed attempt starts at 1 (NOT 9 -> instant re-lock!)
        self.conn.execute(
            "UPDATE users SET failed_login_attempts = 8, locked_until = '2026-12-19 10:15:00' WHERE id = 1"
        )
        self.conn.commit()
        record_login_failure(self.conn, 1, now=t_exp + timedelta(days=7))
        u_retry = self._get_user()
        self.assertEqual(u_retry["failed_login_attempts"], 1)
        self.assertIsNone(u_retry["locked_until"])

    def test_timezone_consistency_between_utc_and_manila(self):
        """Verify UTC/tz-aware timestamps compare consistently in Asia/Manila (UTC+8)."""
        # 2026-12-18 16:30:00Z == 2026-12-19 00:30:00 Asia/Manila
        self.conn.execute(
            "UPDATE users SET failed_login_attempts = 5, locked_until = '2026-12-18T16:30:00Z' WHERE id = 1"
        )
        self.conn.commit()

        # At 00:25 Manila -> still locked (5 min left)
        locked, rem = check_login_rate_limit(
            self.conn, self._get_user(), now=datetime(2026, 12, 19, 0, 25, 0)
        )
        self.assertTrue(locked)
        self.assertEqual(rem, 5)

        # At 00:31 Manila -> expired and auto-cleared
        locked2, _ = check_login_rate_limit(
            self.conn, self._get_user(), now=datetime(2026, 12, 19, 0, 31, 0)
        )
        self.assertFalse(locked2)
        self.assertEqual(self._get_user()["failed_login_attempts"], 0)


class AccountLockoutRouteIntegrationTests(unittest.TestCase):
    """End-to-end Flask route tests for Password, Google OAuth, and Face Login lockout lifecycle."""

    def setUp(self):
        self.app = app
        self.app.config["TESTING"] = True
        self.app.config["WTF_CSRF_ENABLED"] = False
        self.client = self.app.test_client()
        self.test_email = f"locktest_{int(datetime.now().timestamp() * 1000)}@example.com"
        self.password = "ValidPass#2026"
        self.face_vec = [0.12] * 128

        conn = get_db()
        cur = conn.execute(
            """
            INSERT INTO users (
                name, email, phone, address, password_hash, role, is_active, is_verified,
                google_id, auth_provider, face_descriptor
            ) VALUES (?, ?, '09171234567', 'Lipa City', ?, 'customer', 1, 1, ?, 'local', ?)
            """,
            (
                "Lockout Tester",
                self.test_email,
                generate_password_hash(self.password),
                f"google-sub-{self.test_email}",
                json.dumps(self.face_vec),
            ),
        )
        self.user_id = cur.lastrowid
        conn.commit()
        conn.close()

    def tearDown(self):
        conn = get_db()
        conn.execute("DELETE FROM notifications WHERE user_id = ?", (self.user_id,))
        conn.execute("DELETE FROM users WHERE id = ?", (self.user_id,))
        conn.commit()
        conn.close()

    def _fetch_state(self):
        conn = get_db()
        row = conn.execute(
            "SELECT failed_login_attempts, locked_until FROM users WHERE id = ?",
            (self.user_id,),
        ).fetchone()
        conn.close()
        return dict(row)

    def test_password_google_and_face_login_lockout_and_post_expiry_recovery(self):
        # 1. Normal password login succeeds
        ok_resp = self.client.post(
            "/login",
            data={"identifier": self.test_email, "password": self.password},
            follow_redirects=False,
        )
        self.assertEqual(ok_resp.status_code, 302)
        self.assertIn("/customer/catalog", ok_resp.headers.get("Location", ""))
        self.client.get("/logout")

        # 2. Five failed password attempts lock the account for 15 minutes
        for _ in range(5):
            self.client.post("/login", data={"identifier": self.test_email, "password": "WrongPassword!"})
        st = self._fetch_state()
        self.assertEqual(st["failed_login_attempts"], 5)
        self.assertIsNotNone(st["locked_until"])

        # 3. Active lockout blocks password login (even with valid password), Face login, and Google login
        blocked_pw = self.client.post(
            "/login",
            data={"identifier": self.test_email, "password": self.password},
            follow_redirects=True,
        )
        self.assertIn("Account temporarily locked", blocked_pw.get_data(as_text=True))

        blocked_face = self.client.post(
            "/api/auth/face-login",
            json={"email": self.test_email, "descriptor": self.face_vec},
        )
        self.assertEqual(blocked_face.status_code, 429)

        with patch("app.routes.auth._get_google_oauth_config", return_value=("cid-1", "sec-1", "http://localhost/cb")), \
             patch("app.routes.auth._verify_google_id_token_strict", return_value=({
                 "email": self.test_email,
                 "email_verified": True,
                 "sub": f"google-sub-{self.test_email}",
                 "name": "Lockout Tester",
             }, None)):
            blocked_google = self.client.post("/auth/google", json={"credential": "fake-jwt"})
            self.assertEqual(blocked_google.status_code, 429)

        # 4. Simulate lockout expiration (past timestamp + high attempt count = 8) -> single wrong password resets to 1, NOT re-locked!
        expired_str = (now_manila() - timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S")
        conn = get_db()
        conn.execute(
            "UPDATE users SET failed_login_attempts = 8, locked_until = ? WHERE id = ?",
            (expired_str, self.user_id),
        )
        conn.commit()
        conn.close()

        one_fail = self.client.post(
            "/login",
            data={"identifier": self.test_email, "password": "StillWrongOnce"},
            follow_redirects=True,
        )
        self.assertNotIn("Account temporarily locked", one_fail.get_data(as_text=True))
        st_after_one_fail = self._fetch_state()
        self.assertEqual(st_after_one_fail["failed_login_attempts"], 1)
        self.assertIsNone(st_after_one_fail["locked_until"])

        # 5. Valid password login after expiration succeeds and resets counter to 0
        ok_after_exp = self.client.post(
            "/login",
            data={"identifier": self.test_email, "password": self.password},
            follow_redirects=False,
        )
        self.assertEqual(ok_after_exp.status_code, 302)
        self.assertEqual(self._fetch_state()["failed_login_attempts"], 0)
        self.client.get("/logout")

        # 6. Face login after expired lockout succeeds and resets counter to 0
        conn = get_db()
        conn.execute(
            "UPDATE users SET failed_login_attempts = 7, locked_until = ? WHERE id = ?",
            (expired_str, self.user_id),
        )
        conn.commit()
        conn.close()

        face_ok = self.client.post(
            "/api/auth/face-login",
            json={"email": self.test_email, "descriptor": self.face_vec},
        )
        self.assertEqual(face_ok.status_code, 200)
        self.assertTrue(face_ok.get_json()["ok"])
        self.assertEqual(self._fetch_state()["failed_login_attempts"], 0)
        self.assertIsNone(self._fetch_state()["locked_until"])
        self.client.get("/logout")

        # 7. Google OAuth login after expired lockout succeeds and resets counter to 0
        conn = get_db()
        conn.execute(
            "UPDATE users SET failed_login_attempts = 6, locked_until = ? WHERE id = ?",
            (expired_str, self.user_id),
        )
        conn.commit()
        conn.close()

        with patch("app.routes.auth._get_google_oauth_config", return_value=("cid-1", "sec-1", "http://localhost/cb")), \
             patch("app.routes.auth._verify_google_id_token_strict", return_value=({
                 "email": self.test_email,
                 "email_verified": True,
                 "sub": f"google-sub-{self.test_email}",
                 "name": "Lockout Tester",
             }, None)):
            google_ok = self.client.post("/auth/google", json={"credential": "fake-jwt"})
            self.assertEqual(google_ok.status_code, 200)
            self.assertTrue(google_ok.get_json()["success"])
        self.assertEqual(self._fetch_state()["failed_login_attempts"], 0)
        self.assertIsNone(self._fetch_state()["locked_until"])


if __name__ == "__main__":
    unittest.main()
