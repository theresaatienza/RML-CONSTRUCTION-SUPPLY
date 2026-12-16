import html as html_mod
import os
import sqlite3
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import app
from app.models import get_db
from app.services.forecast_service import build_forecast_report


class ForecastServiceUnitTests(unittest.TestCase):
    def _make_memory_db(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript(
            """
            CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT, role TEXT);
            CREATE TABLE categories (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE products (
                id INTEGER PRIMARY KEY,
                name TEXT,
                unit TEXT,
                category_id INTEGER,
                stock_quantity INTEGER,
                low_stock_threshold INTEGER,
                price REAL,
                is_active INTEGER
            );
            CREATE TABLE orders (
                id INTEGER PRIMARY KEY,
                customer_id INTEGER,
                order_code TEXT,
                created_at TEXT,
                order_status TEXT
            );
            CREATE TABLE order_items (
                id INTEGER PRIMARY KEY,
                order_id INTEGER,
                product_id INTEGER,
                quantity INTEGER
            );
            INSERT INTO users VALUES (1, 'Cust A', 'customer'), (2, 'Staff B', 'admin');
            INSERT INTO categories VALUES (1, 'Finishes'), (2, 'Electrical');
            """
        )
        return conn

    def test_empty_history_returns_honest_no_data(self):
        conn = self._make_memory_db()
        conn.execute("INSERT INTO products VALUES (1, 'Varnish', 'gal', 1, 5, 10, 120.0, 1)")
        conn.execute("INSERT INTO products VALUES (2, 'Archived Paint', 'gal', 1, 0, 10, 100.0, 0)")

        res = build_forecast_report(conn, {"horizon": "30"})
        self.assertFalse(res["data_quality"]["has_history"])
        self.assertFalse(res["chart"]["has_data"])
        self.assertEqual(res["chart"]["projected_total"], 0)
        self.assertEqual(res["kpis"]["active_products_evaluated"], 1)
        self.assertEqual(res["kpis"]["restock_needed_count"], 1)
        self.assertEqual(res["inventory_overview"]["total"], 1)
        self.assertEqual(res["demand_ranking"], [])
        row = res["restock_rows"][0]
        self.assertEqual(row["name"], "Varnish")
        self.assertIsNone(row["suggested_restock_qty"])
        conn.close()

    def test_five_day_preliminary_window_and_visual_datasets(self):
        conn = self._make_memory_db()
        conn.executescript(
            """
            INSERT INTO products VALUES
                (1, 'Thinner A', 'gal', 1, 14, 20, 65.0, 1),
                (2, 'Alcohol B', 'btl', 1, 0, 10, 50.0, 1),
                (3, 'Bulb C', 'pc', 2, 100, 10, 80.0, 1),
                (4, 'Exact Cement', 'bag', 2, 30, 5, 220.0, 1),
                (5, 'Discontinued Cement', 'bag', 1, 0, 50, 220.0, 0);

            INSERT INTO orders VALUES
                (1, 1, 'RML-1', '2026-12-01 09:00:00', 'delivered'),
                (2, 1, 'RML-2', '2026-12-03 10:00:00', 'delivered'),
                (3, 1, 'RML-3', '2026-12-05 11:00:00', 'payment_verified'),
                (4, 1, 'RML-4', '2026-12-04 12:00:00', 'cancelled');

            INSERT INTO order_items VALUES
                (1, 1, 2, 10),   -- Alcohol B: 10 units on Dec 1 only -> 30d proj = 60
                (2, 2, 1, 10),   -- Thinner A: 10 units on Dec 3
                (3, 3, 1, 20),   -- Thinner A: 20 units on Dec 5 -> 30d proj = 180 (Increasing)
                (4, 3, 3, 5),    -- Bulb C: 5 units on Dec 5 -> 30d proj = 30
                (5, 3, 4, 5),    -- Exact Cement: 5 units on Dec 5 -> 30d proj = 30 == stock 30 (0 balance)
                (6, 4, 3, 500),  -- Cancelled order ignored
                (7, 1, 5, 20);   -- Discontinued SKU ignored
            """
        )

        r7 = build_forecast_report(conn, {"horizon": "7"})
        r30 = build_forecast_report(conn, {"horizon": "30"})
        r90 = build_forecast_report(conn, {"horizon": "90"})

        self.assertTrue(r30["data_quality"]["is_preliminary"])
        self.assertEqual(r30["data_quality"]["observed_calendar_days"], 5)
        self.assertEqual(r30["data_quality"]["confidence_badge"], "Limited data · 5 days")
        self.assertEqual(r7["chart"]["historical_total"], 50)
        self.assertEqual(r7["chart"]["projected_total"], 70)
        self.assertEqual(r30["chart"]["projected_total"], 300)
        self.assertEqual(r90["chart"]["projected_total"], 900)

        # Inventory overview doughnut counts only 4 active SKUs (2 sufficient, 1 low, 1 out)
        inv = r30["inventory_overview"]
        self.assertEqual(inv["total"], 4)
        slice_map = {s["key"]: s["count"] for s in inv["slices"]}
        self.assertEqual(slice_map, {"sufficient": 2, "low": 1, "out": 1})

        # Product Stock Needs sorted by urgency (Out of Stock -> Short by N -> Enough Stock)
        ranking_names = [r["name"] for r in r30["demand_ranking"]]
        self.assertEqual(ranking_names, ["Alcohol B", "Thinner A", "Bulb C", "Exact Cement"])
        self.assertEqual(r30["demand_ranking"][0]["expected_unit"], "bottles")
        self.assertEqual(r30["demand_ranking"][0]["need_status"], "Out of Stock")
        self.assertEqual(r30["demand_ranking"][1]["projected_demand"], 180)
        self.assertEqual(r30["demand_ranking"][1]["stock_difference"], 14 - 180)
        self.assertEqual(r30["demand_ranking"][1]["expected_unit"], "gallons")
        self.assertEqual(r30["demand_ranking"][1]["shortage_qty"], 166)
        self.assertEqual(r30["demand_ranking"][1]["need_status"], "Short by 166")
        self.assertEqual(r30["demand_ranking"][2]["expected_unit"], "pieces")
        self.assertEqual(r30["demand_ranking"][2]["need_status"], "Enough Stock")
        self.assertTrue(r30["demand_ranking"][1]["is_deficit"])
        self.assertGreater(r30["demand_ranking"][1]["proj_pct"], r30["demand_ranking"][1]["stock_pct"])
        self.assertFalse(r30["demand_ranking"][2]["is_deficit"])

        # All inventory rows vs attention-only rows + exact balance (0) check
        all_map = {r["name"]: r for r in r30["all_inventory_rows"]}
        self.assertEqual(len(r30["all_inventory_rows"]), 4)
        self.assertEqual([r["name"] for r in r30["attention_rows"]], ["Alcohol B", "Thinner A"])
        self.assertEqual(all_map["Bulb C"]["stock_difference"], 70)
        self.assertEqual(all_map["Exact Cement"]["stock_difference"], 0)
        self.assertEqual(all_map["Exact Cement"]["display_status"], "Sufficient Stock")

        # Priority groups dynamically exclude empty 'monitor' bucket (Critical=2, Stable=2)
        group_map = {g["key"]: g for g in r30["priority_groups"]}
        self.assertEqual(set(group_map.keys()), {"critical", "stable"})
        self.assertEqual(group_map["critical"]["count"], 2)
        self.assertEqual(group_map["stable"]["count"], 2)

        # Category filter narrows active SKU overview, ranking, and priority groups
        cat_res = build_forecast_report(conn, {"horizon": "30", "category_id": "2"})
        self.assertEqual(cat_res["inventory_overview"]["total"], 2)
        self.assertFalse(cat_res["has_priority_issues"])
        self.assertEqual(list(g["key"] for g in cat_res["priority_groups"]), ["stable"])

        # Forecast summary KPI counts & concise action recommendations
        kpis = r30["kpis"]
        self.assertEqual(kpis["active_products_evaluated"], 4)
        self.assertEqual(kpis["sufficient_stock_count"], 2)
        self.assertEqual(kpis["products_in_stock_count"], 3)
        self.assertEqual(kpis["low_stock_count"], 1)
        self.assertEqual(kpis["out_of_stock_count"], 1)
        self.assertEqual(kpis["demand_exceeds_stock_count"], 2)
        self.assertEqual(kpis["total_projected_demand"], 300)
        self.assertTrue(r30["action_recommendations"])
        self.assertLessEqual(len(r30["action_recommendations"]), 3)
        self.assertEqual(cat_res["action_recommendations"], [])

        # Table search, status filter, and date-range filter
        q_res = build_forecast_report(conn, {"horizon": "30", "q": "Thinner"})
        self.assertEqual([r["name"] for r in q_res["table_pagination"]["rows"]], ["Thinner A"])

        st_res = build_forecast_report(conn, {"horizon": "30", "status": "attention"})
        self.assertEqual([r["name"] for r in st_res["table_pagination"]["rows"]], ["Alcohol B", "Thinner A"])

        dr_res = build_forecast_report(conn, {"horizon": "30", "start_date": "2026-12-03", "end_date": "2026-12-05"})
        self.assertEqual(dr_res["chart"]["historical_total"], 40)

        # Minimal SQLite schema without inventory_logs yields safe empty movement_summary
        self.assertEqual(r30["movement_summary"]["total_stock_in"], 0)
        self.assertEqual(r30["movement_summary"]["total_stock_out"], 0)

        # Adding inventory_logs populates dynamic Stock In / Stock Out movement summary
        conn.executescript(
            """
            CREATE TABLE inventory_logs (
                id INTEGER PRIMARY KEY,
                product_id INTEGER,
                movement_type TEXT,
                quantity INTEGER,
                created_at TEXT
            );
            INSERT INTO inventory_logs VALUES
                (1, 1, 'stock_in', 25, '2026-12-02 09:00:00'),
                (2, 1, 'stock_out', 10, '2026-12-03 10:00:00'),
                (3, 5, 'stock_in', 99, '2026-12-03 10:00:00'); -- Discontinued SKU ignored
            """
        )
        mv_res = build_forecast_report(conn, {"horizon": "30"})
        self.assertEqual(mv_res["movement_summary"]["total_stock_in"], 25)
        self.assertEqual(mv_res["movement_summary"]["total_stock_out"], 10)
        self.assertEqual(mv_res["movement_summary"]["net_change"], 15)
        conn.close()


class AdminForecastDashboardRouteTests(unittest.TestCase):
    def setUp(self):
        self.app = app
        self.app.config["TESTING"] = True
        self.app.config["WTF_CSRF_ENABLED"] = False
        self.client = self.app.test_client()

    def _set_user_session(self, role):
        conn = get_db()
        row = conn.execute(
            "SELECT id, name FROM users WHERE role = ? AND is_active = 1 ORDER BY id LIMIT 1",
            (role,),
        ).fetchone()
        conn.close()
        self.assertIsNotNone(row, f"Missing active {role} user in DB")
        with self.client.session_transaction() as sess:
            sess["user_id"] = row["id"]
            sess["role"] = role
            sess["user_name"] = row["name"]
            sess["_fresh"] = True

    def test_no_separate_forecast_route_and_rbac_preserved(self):
        self._set_user_session("admin")
        # Separate /admin/forecast route must not exist anymore
        old_resp = self.client.get("/admin/forecast", follow_redirects=False)
        self.assertEqual(old_resp.status_code, 404)

        # Customer & driver remain blocked from /admin/dashboard
        self._set_user_session("customer")
        self.assertEqual(self.client.get("/admin/dashboard", follow_redirects=False).status_code, 302)

        self._set_user_session("driver")
        drv_resp = self.client.get("/admin/dashboard", follow_redirects=False)
        self.assertEqual(drv_resp.status_code, 302)
        self.assertIn("/driver/dashboard", drv_resp.headers.get("Location", ""))

    def test_admin_dashboard_is_forecast_dashboard_with_period_and_category_filters(self):
        self._set_user_session("admin")

        resp_30 = self.client.get("/admin/dashboard")
        self.assertEqual(resp_30.status_code, 200)
        html_30 = resp_30.get_data(as_text=True)

        self.assertIn("Admin Dashboard", html_30)
        self.assertIn("Products Needing Restock", html_30)
        self.assertIn("Out-of-Stock Products", html_30)
        self.assertIn("Products with Sufficient Stock", html_30)
        self.assertNotIn("Demand Exceeding Stock", html_30)
        self.assertIn("Demand Forecast", html_30)
        self.assertIn("Past Demand", html_30)
        self.assertIn("Expected Demand (30 Days)", html_30)
        self.assertIn("Inventory Overview", html_30)
        self.assertIn("Active Products", html_30)
        self.assertNotIn("ACTIVE SKUS", html_30)
        self.assertIn("Inventory Movement", html_30)
        self.assertNotIn("Product Stock Needs", html_30)
        self.assertIn("Product Stock Details", html_30)
        self.assertIn("Available Stock", html_30)
        self.assertIn("Expected Need", html_30)
        self.assertIn("Stock Difference", html_30)
        self.assertIn("Stock Status", html_30)
        self.assertIn("All Statuses", html_30)
        self.assertIn("Attention Required", html_30)
        self.assertNotIn("<th>Recommended Action</th>", html_30)
        self.assertIn("Out of Stock", html_30)
        self.assertIn("Page 1 of", html_30)
        self.assertIn("Business Recommendations", html_30)
        self.assertIn("Forecast Data Confidence", html_30)
        self.assertIn("Limited data", html_30)
        self.assertNotIn("/admin/forecast", html_30)
        # Ensure Reports content is kept separate
        self.assertNotIn("Analytics &amp; Reports", html_30)

        # Switch forecast horizons: 7 Days and 90 Days
        resp_7 = self.client.get("/admin/dashboard?horizon=7")
        self.assertEqual(resp_7.status_code, 200)
        self.assertIn("Expected Demand (7 Days)", resp_7.get_data(as_text=True))

        resp_90 = self.client.get("/admin/dashboard?horizon=90")
        self.assertEqual(resp_90.status_code, 200)
        self.assertIn("Expected Demand (90 Days)", resp_90.get_data(as_text=True))

        # Pagination, status filter, search, and date range work cleanly
        page2_resp = self.client.get("/admin/dashboard?horizon=30&page=2")
        self.assertEqual(page2_resp.status_code, 200)
        self.assertIn("Page 2 of", page2_resp.get_data(as_text=True))

        attn_resp = self.client.get("/admin/dashboard?horizon=30&status=attention")
        self.assertEqual(attn_resp.status_code, 200)
        self.assertIn('<option value="attention" selected>', attn_resp.get_data(as_text=True))

        dr_resp = self.client.get("/admin/dashboard?horizon=30&start_date=2026-12-01&end_date=2026-12-05")
        self.assertEqual(dr_resp.status_code, 200)
        self.assertIn('value="2026-12-01"', dr_resp.get_data(as_text=True))

        # Category filter dynamically scopes dashboard
        conn = get_db()
        cat = conn.execute(
            "SELECT c.id, c.name FROM categories c JOIN products p ON p.category_id = c.id WHERE p.is_active = 1 LIMIT 1"
        ).fetchone()
        conn.close()
        if cat:
            cat_resp = self.client.get(f"/admin/dashboard?horizon=30&category_id={cat['id']}")
            self.assertEqual(cat_resp.status_code, 200)
            cat_html = html_mod.unescape(cat_resp.get_data(as_text=True))
            self.assertIn(cat["name"], cat_html)
            self.assertIn(f'<option value="{cat["id"]}" selected>', cat_html)

        # Existing Reports page stays untouched and accessible
        rep_resp = self.client.get("/admin/reports")
        self.assertEqual(rep_resp.status_code, 200)
        self.assertIn("Analytics &amp; Reports", rep_resp.get_data(as_text=True))

    def test_async_stock_details_pagination_filters_and_rbac(self):
        # Customer and driver must remain blocked from async stock-details endpoint
        self._set_user_session("customer")
        self.assertEqual(self.client.get("/admin/dashboard/stock-details", follow_redirects=False).status_code, 302)
        self._set_user_session("driver")
        self.assertEqual(self.client.get("/admin/dashboard/stock-details", follow_redirects=False).status_code, 302)

        self._set_user_session("admin")
        p1_resp = self.client.get("/admin/dashboard/stock-details?horizon=30&page=1")
        self.assertEqual(p1_resp.status_code, 200)
        p1 = p1_resp.get_json()
        self.assertTrue(p1["ok"])
        self.assertEqual(p1["pagination"]["page"], 1)
        self.assertEqual(p1["pagination"]["start_num"], 1)
        self.assertEqual(p1["pagination"]["end_num"], len(p1["rows"]))
        self.assertFalse(p1["pagination"]["has_prev"])

        if p1["pagination"]["total_pages"] >= 2:
            p2_resp = self.client.get("/admin/dashboard/stock-details?horizon=30&page=2")
            self.assertEqual(p2_resp.status_code, 200)
            p2 = p2_resp.get_json()
            self.assertEqual(p2["pagination"]["page"], 2)
            self.assertEqual(p2["pagination"]["start_num"], 11)
            self.assertTrue(p2["pagination"]["has_prev"])
            p1_names = {r["name"] for r in p1["rows"]}
            p2_names = {r["name"] for r in p2["rows"]}
            self.assertEqual(p1_names & p2_names, set(), "Duplicate records found across Page 1 and Page 2")

        # Search + status filter preserves filters and clamps out-of-range page safely
        filt_resp = self.client.get("/admin/dashboard/stock-details?horizon=7&status=attention&page=99")
        self.assertEqual(filt_resp.status_code, 200)
        filt = filt_resp.get_json()
        self.assertEqual(filt["filters"]["horizon"], 7)
        self.assertEqual(filt["filters"]["status"], "attention")
        self.assertLessEqual(filt["pagination"]["page"], filt["pagination"]["total_pages"])
        self.assertGreaterEqual(filt["pagination"]["page"], 1)

        search_resp = self.client.get("/admin/dashboard/stock-details?horizon=30&q=Cement&page=5")
        self.assertEqual(search_resp.status_code, 200)
        sr = search_resp.get_json()
        self.assertEqual(sr["filters"]["q"], "Cement")
        self.assertEqual(sr["pagination"]["page"], sr["pagination"]["total_pages"])
        for row in sr["rows"]:
            self.assertTrue("cement" in row["name"].lower() or "cement" in row["category_name"].lower())


if __name__ == "__main__":
    unittest.main()
