import os
import sys
import unittest
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tests._bootstrap import ensure_test_database
ensure_test_database()

from app import app
from app.models import get_db


class TestDeliveryAvailabilityCards(unittest.TestCase):
    def setUp(self):
        self.app = app
        self.app.config["TESTING"] = True
        self.app.config["WTF_CSRF_ENABLED"] = False
        self.client = self.app.test_client()
        with self.client.session_transaction() as sess:
            sess["user_id"] = 1
            sess["role"] = "admin"
            sess["user_name"] = "RML Admin"
            sess["_fresh"] = True
        # Pick a future test date outside existing customized rows and clean up in tearDown
        self.test_date = (datetime.now().date() + timedelta(days=3)).strftime("%Y-%m-%d")
        self.test_slot = "Morning (08:00 - 12:00)"
        conn = get_db()
        self.orig_row = conn.execute(
            "SELECT * FROM delivery_availability WHERE delivery_date = ? AND time_slot = ?",
            (self.test_date, self.test_slot),
        ).fetchone()
        conn.close()

    def tearDown(self):
        conn = get_db()
        if self.orig_row:
            conn.execute(
                """
                INSERT INTO delivery_availability (delivery_date, time_slot, max_capacity, is_available, notes)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(delivery_date, time_slot) DO UPDATE SET
                    max_capacity = excluded.max_capacity,
                    is_available = excluded.is_available,
                    notes = excluded.notes
                """,
                (
                    self.orig_row["delivery_date"],
                    self.orig_row["time_slot"],
                    self.orig_row["max_capacity"],
                    self.orig_row["is_available"],
                    self.orig_row["notes"],
                ),
            )
        else:
            conn.execute(
                "DELETE FROM delivery_availability WHERE delivery_date = ? AND time_slot = ?",
                (self.test_date, self.test_slot),
            )
        conn.commit()
        conn.close()

    def test_01_structured_card_sections_and_clean_modal_dom(self):
        """Verify 3-section availability cards render cleanly with modals outside the card list."""
        resp = self.client.get("/admin/delivery-availability")
        self.assertEqual(resp.status_code, 200)
        html = resp.data.decode("utf-8")

        self.assertIn("rml-avail-card__schedule", html)
        self.assertIn("rml-avail-card__metrics", html)
        self.assertIn("rml-avail-card__actions", html)
        self.assertIn("Fleet Capacity", html)
        self.assertIn("Assigned Orders", html)
        self.assertIn("Available Slots", html)
        self.assertIn("Lead Time", html)

        # Ensure modals are placed AFTER #availabilityCardList, never nested inside it
        list_start = html.index('id="availabilityCardList"')
        modals_marker = html.index("MODALS PLACED CLEANLY OUTSIDE LIST CONTAINERS")
        first_edit_modal = html.index('id="editSlotModal1"')
        self.assertLess(list_start, modals_marker)
        self.assertLess(modals_marker, first_edit_modal)

    def test_02_block_unblock_and_edit_slot_actions(self):
        """Verify Block/Unblock (toggle_slot) and Edit (update_slot) persist and update status accurately."""
        # 1. Edit slot to available with capacity 6 and custom note
        edit_resp = self.client.post(
            "/admin/delivery-availability",
            data={
                "action": "update_slot",
                "delivery_date": self.test_date,
                "time_slot": self.test_slot,
                "is_available": "1",
                "max_capacity": "6",
                "notes": "Extra flatbed available",
            },
            follow_redirects=True,
        )
        self.assertEqual(edit_resp.status_code, 200)
        self.assertIn(b"Extra flatbed available", edit_resp.data)

        conn = get_db()
        row = conn.execute(
            "SELECT max_capacity, is_available, notes FROM delivery_availability WHERE delivery_date = ? AND time_slot = ?",
            (self.test_date, self.test_slot),
        ).fetchone()
        conn.close()
        self.assertEqual(row["max_capacity"], 6)
        self.assertEqual(row["is_available"], 1)
        self.assertEqual(row["notes"], "Extra flatbed available")

        # 2. Click Block (toggle_slot -> flips is_available to 0)
        block_resp = self.client.post(
            "/admin/delivery-availability",
            data={
                "action": "toggle_slot",
                "delivery_date": self.test_date,
                "time_slot": self.test_slot,
            },
            follow_redirects=True,
        )
        self.assertEqual(block_resp.status_code, 200)
        conn = get_db()
        blocked = conn.execute(
            "SELECT is_available FROM delivery_availability WHERE delivery_date = ? AND time_slot = ?",
            (self.test_date, self.test_slot),
        ).fetchone()
        conn.close()
        self.assertEqual(blocked["is_available"], 0)

        # 3. Click Unblock (toggle_slot -> flips is_available back to 1)
        unblock_resp = self.client.post(
            "/admin/delivery-availability",
            data={
                "action": "toggle_slot",
                "delivery_date": self.test_date,
                "time_slot": self.test_slot,
            },
            follow_redirects=True,
        )
        self.assertEqual(unblock_resp.status_code, 200)
        conn = get_db()
        unblocked = conn.execute(
            "SELECT is_available FROM delivery_availability WHERE delivery_date = ? AND time_slot = ?",
            (self.test_date, self.test_slot),
        ).fetchone()
        conn.close()
        self.assertEqual(unblocked["is_available"], 1)


if __name__ == "__main__":
    unittest.main()
