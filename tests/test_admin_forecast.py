from datetime import date, timedelta
import html as html_mod
import json
import os
import re
import sqlite3
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tests._bootstrap import ensure_test_database
ensure_test_database()

from app import app
from app.models import get_db
from app.services.forecast_service import build_dashboard_intelligence, build_forecast_report
from app.services.reports_service import build_operational_reports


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
        self.assertIn("Total Active Products", html_30)
        self.assertIn("Products Needing Restock", html_30)
        self.assertIn("Overstock Risk", html_30)
        self.assertNotIn("Out-of-Stock Products", html_30)
        self.assertNotIn("Products with Sufficient Stock", html_30)
        self.assertNotIn("Demand Exceeding Stock", html_30)
        self.assertIn("Demand Forecast", html_30)
        self.assertIn("Past Demand", html_30)
        self.assertIn("Expected (30d)", html_30)
        self.assertIn("Inventory Overview", html_30)
        self.assertIn("Active Products", html_30)
        self.assertNotIn("ACTIVE SKUS", html_30)
        self.assertIn("Inventory Movement", html_30)
        self.assertNotIn("Product Stock Needs", html_30)
        self.assertIn("Product Stock Details", html_30)
        self.assertIn("Available Stock", html_30)
        self.assertNotIn("Expected Need", html_30)
        self.assertNotIn("Stock Difference", html_30)
        self.assertIn("Stock Status", html_30)
        self.assertIn("All Statuses", html_30)
        self.assertIn("Attention Required", html_30)
        self.assertNotIn("<th>Recommended Action</th>", html_30)
        self.assertIn("Out of Stock", html_30)
        self.assertIn("Page 1 of", html_30)
        self.assertIn("Business Insights", html_30)
        self.assertNotIn("Business Recommendations", html_30)
        self.assertIn("History Span", html_30)
        self.assertNotIn("30-Day Coverage", html_30)
        self.assertTrue(
            any(lbl in html_30 for lbl in ("Limited data", "Moderate data", "Standard window", "No sales data")),
            "Expected data-confidence badge in dashboard HTML",
        )
        self.assertNotIn("/admin/forecast", html_30)
        # Ensure Reports content is kept separate
        self.assertNotIn("Analytics &amp; Reports", html_30)

        # Switch forecast horizons: 7 Days and 90 Days
        resp_7 = self.client.get("/admin/dashboard?horizon=7")
        self.assertEqual(resp_7.status_code, 200)
        self.assertIn("Expected (7d)", resp_7.get_data(as_text=True))

        resp_90 = self.client.get("/admin/dashboard?horizon=90")
        self.assertEqual(resp_90.status_code, 200)
        self.assertIn("Expected (90d)", resp_90.get_data(as_text=True))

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

    def test_enhanced_business_overview_stock_comparison_and_delivery_snapshot(self):
        self._set_user_session("admin")
        resp = self.client.get("/admin/dashboard?horizon=30&date_preset=last30")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)

        for label in (
            "Total Orders",
            "Active Customers",
            "Total Billed Sales",
            "Average Order Value",
            "Completed Deliveries",
            "Open Orders",
            "Sales &amp; Orders Trend",
            "Top-Selling Products",
            "Delivery Performance",
            "History Span",
        ):
            self.assertIn(label, html)
        for removed_label in (
            "Total Customers",
            "Analytics &amp; Reports",
            "Product Stock Needs",
            "30-Day Coverage",
            "Orders Per Day",
            "Sales Per Day",
            "Active Deliveries",
            "Business overview, performance, and analytics.",
        ):
            self.assertNotIn(removed_label, html)

    def test_bi_six_section_hierarchy_valid_comparisons_and_findings(self):
        self._set_user_session("admin")
        resp = self.client.get("/admin/dashboard?horizon=30&date_preset=custom&start_date=2026-12-07&end_date=2026-12-12")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)

        for expected in (
            "Key Metrics",
            "Operational Status",
            "Open Orders",
            "Awaiting Admin Action",
            "Pending QR Verification",
            "COD Due on Delivery",
            "Recent Orders",
            "Sales &amp; Orders",
            "Sales &amp; Orders Trend (Daily)",
            "Order Status Distribution",
            "Top-Selling Products",
            "Inventory",
            "Total Active Products",
            "Products Needing Restock",
            "Overstock Risk",
            "Sufficient Stock",
            "Out of Stock",
            "Deliveries",
            "Completed Deliveries",
            "Pending Deliveries",
            "Cancelled Deliveries",
            "Recently Completed",
            "Delivery Performance",
            "Business Insights",
        ):
            self.assertIn(expected, html)

        # Verify removed verbose/redundant sections, descriptions & duplicate payment badges do not reappear
        for removed in (
            "Available Stock vs. Expected Need",
            "Product Demand Momentum",
            "Replenishment Recommendations",
            "Methodological Boundaries",
            "Orders Requiring Attention",
            "Pending Verification:",
            "Verified / Paid:",
            "Active Deliveries",
            "Out-of-Stock Products",
            "Products with Sufficient Stock",
            "Orders Per Day",
            "Sales Per Day",
            "Cross-Domain Actions",
            "Business overview, performance, and analytics.",
            "Ranked by quantity sold (product units)",
        ):
            self.assertNotIn(removed, html)

        # Verify All-Time dashboard shows all 4 domains in Business Insights and excludes itemless #TD test rows from Recent Orders
        all_resp = self.client.get("/admin/dashboard?horizon=30&date_preset=all")
        self.assertEqual(all_resp.status_code, 200)
        all_html = all_resp.get_data(as_text=True)
        for cat_lbl in ("INVENTORY", "ORDERS &amp; PAYMENTS", "SALES", "DELIVERY"):
            self.assertIn(cat_lbl, all_html)
        recent_block = all_html.split("<!-- C. RECENT ORDERS -->")[1].split("<!-- D. SALES & ORDERS -->")[0]
        conn = get_db()
        newest_item_order = conn.execute(
            """
            SELECT o.order_code FROM orders o
            JOIN users u ON o.customer_id = u.id
            WHERE u.role = 'customer'
              AND EXISTS (SELECT 1 FROM order_items oi WHERE oi.order_id = o.id)
            ORDER BY o.created_at DESC, o.id DESC
            LIMIT 1
            """
        ).fetchone()
        conn.close()
        if newest_item_order:
            self.assertIn(newest_item_order["order_code"], recent_block)
        self.assertNotIn("#TD925903H", recent_block)
        self.assertNotIn("#TD881743G", recent_block)

        # Verify 'Today' date filter works cleanly without 500 error or blanking live operational queues
        today_resp = self.client.get("/admin/dashboard?horizon=30&date_preset=today")
        self.assertEqual(today_resp.status_code, 200)
        today_html = today_resp.get_data(as_text=True)
        self.assertIn('<option value="today" selected>', today_html)
        self.assertIsNone(re.search(r"\bvat\b", today_html, flags=re.IGNORECASE))
        # Live Recent Orders still populate even if Today has 0 orders; Completed Deliveries populates when DB has completed deliveries
        self.assertNotIn("No recent orders.", today_html)
        conn_del = get_db()
        has_completed_deliv = bool(
            conn_del.execute(
                "SELECT 1 FROM deliveries WHERE LOWER(COALESCE(delivery_status, '')) = 'delivered' LIMIT 1"
            ).fetchone()
        )
        conn_del.close()
        if has_completed_deliv:
            self.assertNotIn("No completed deliveries.", today_html)

    def test_phase3_zero_vat_and_canonical_ui_bindings(self):
        self._set_user_session("admin")
        resp = self.client.get("/admin/dashboard?horizon=30&date_preset=all")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)

        # Zero-VAT policy: no standalone VAT token or calculation on rendered dashboard
        self.assertIsNone(re.search(r"\bvat\b", html, flags=re.IGNORECASE))

        for expected in (
            "Overstock Risk",
            "COD Due on Delivery",
            "Products Needing Restock",
            "Sufficient Stock",
            "Out of Stock",
            "Active Products",
        ):
            self.assertIn(expected, html)

        # Verify Product Stock Details JSON includes mixed-unit flag
        api_resp = self.client.get("/admin/dashboard/stock-details?horizon=30&page=1")
        self.assertEqual(api_resp.status_code, 200)
        payload = api_resp.get_json()
        self.assertGreater(len(payload.get("rows") or []), 0)
        self.assertIn("has_mixed_units", payload["rows"][0])


class Phase2CanonicalRulesTests(unittest.TestCase):
    """Isolated SQLite verification for Phase 2 Option A + zero-VAT backend corrections."""

    def _build_full_memory_db(self):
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
            CREATE TABLE product_variations (
                id INTEGER PRIMARY KEY,
                product_id INTEGER,
                variation_name TEXT,
                unit TEXT,
                price REAL,
                stock_quantity INTEGER,
                is_available INTEGER
            );
            CREATE TABLE inventory_logs (
                id INTEGER PRIMARY KEY,
                product_id INTEGER,
                movement_type TEXT,
                quantity INTEGER,
                remarks TEXT,
                created_at TEXT
            );
            CREATE TABLE trucks (
                id INTEGER PRIMARY KEY,
                truck_code TEXT,
                vehicle_category TEXT,
                vehicle_name TEXT
            );
            CREATE TABLE orders (
                id INTEGER PRIMARY KEY,
                customer_id INTEGER,
                order_code TEXT,
                subtotal REAL,
                delivery_fee REAL,
                vat_amount REAL,
                total_amount REAL,
                order_status TEXT,
                assigned_date TEXT,
                authorized_at TEXT,
                vehicle_category TEXT,
                created_at TEXT
            );
            CREATE TABLE order_items (
                id INTEGER PRIMARY KEY,
                order_id INTEGER,
                product_id INTEGER,
                variation_id INTEGER,
                quantity INTEGER,
                subtotal REAL
            );
            CREATE TABLE payments (
                id INTEGER PRIMARY KEY,
                order_id INTEGER,
                method TEXT,
                payment_status TEXT,
                amount REAL
            );
            CREATE TABLE deliveries (
                id INTEGER PRIMARY KEY,
                delivery_code TEXT,
                order_id INTEGER,
                driver_id INTEGER,
                truck_id INTEGER,
                delivery_status TEXT,
                vehicle_category TEXT,
                authorized_at TEXT,
                delivered_at TEXT
            );
            INSERT INTO users VALUES
                (1, 'Cust One', 'customer'),
                (2, 'Driver One', 'driver'),
                (3, 'Driver Two', 'driver');
            INSERT INTO categories VALUES (1, 'Paints'), (2, 'Lighting');
            INSERT INTO trucks VALUES
                (1, 'RML-PK-01', 'pickup', 'Hilux'),
                (2, 'RML-MC-01', 'motorcycle', 'TMX');
            INSERT INTO products VALUES
                (1, 'Vulcaseal', 'can', 1, 100, 20, 100.0, 1),
                (2, 'LED Tube', 'pc', 2, 80, 20, 150.0, 1),
                (3, 'Paint Thinner', 'bottle', 1, 0, 20, 50.0, 1),
                (4, 'Legacy Cement', 'bag', 1, 0, 20, 250.0, 0);
            INSERT INTO product_variations VALUES
                (1, 1, '1L Can', 'can', 200.0, 60, 1),
                (2, 1, 'Sachet', 'pouch', 50.0, 40, 1);
            """
        )

        # Anchor dates strictly within recent 10 days so preset='last30' encloses the whole dataset safely
        today = date.today()
        d1 = (today - timedelta(days=5)).strftime("%Y-%m-%d")
        d2 = (today - timedelta(days=4)).strftime("%Y-%m-%d")
        d3 = (today - timedelta(days=2)).strftime("%Y-%m-%d")
        d_future = (today + timedelta(days=2)).strftime("%Y-%m-%d")

        conn.executemany(
            "INSERT INTO orders VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                # Order 1 (d1): delivered, realized QR, mixed categories (Cat 1: 400 + Cat 2: 3000) + fee 200
                (1, 1, "#O1", 3400.0, 200.0, 0.0, 3600.0, "delivered", d1, f"{d1} 08:00:00", "pickup", f"{d1} 07:30:00"),
                # Order 2 (d2): delivered, realized COD paid, inactive SKU 1000 + fee 100
                (2, 1, "#O2", 1000.0, 100.0, 0.0, 1100.0, "delivered", d2, f"{d2} 08:00:00", "motorcycle", f"{d2} 07:45:00"),
                # Order 3 (d2): pending QR verification -> must NOT enter sales or Option A forecast demand
                (3, 1, "#O3", 500.0, 100.0, 0.0, 600.0, "pending_payment_verification", d_future, None, "pickup", f"{d2} 12:00:00"),
                # Order 4 (d2): COD payment_verified awaiting collection -> open order, COD due (not QR pending)
                (4, 1, "#O4", 200.0, 50.0, 0.0, 250.0, "payment_verified", None, None, "motorcycle", f"{d2} 14:00:00"),
                # Order 5 (d3): ready_for_dispatch QR verified -> open order, assigned future date
                (5, 1, "#O5", 1500.0, 150.0, 0.0, 1650.0, "ready_for_dispatch", d_future, f"{d3} 09:00:00", "pickup", f"{d3} 08:00:00"),
                # Order 6 (d1): cancelled after QR verified (must be excluded from revenue & active counts)
                (6, 1, "#CANC1", 500.0, 100.0, 0.0, 600.0, "cancelled", d1, None, "pickup", f"{d1} 10:00:00"),
                # Order 7 (d2): payment_rejected COD
                (7, 1, "#REJ1", 300.0, 50.0, 0.0, 350.0, "payment_rejected", None, None, "pickup", f"{d2} 16:00:00"),
            ],
        )
        conn.executemany(
            "INSERT INTO order_items VALUES (?, ?, ?, ?, ?, ?)",
            [
                (1, 1, 3, None, 8, 400.0),    # Cat 1 Paint Thinner
                (2, 1, 2, None, 20, 3000.0),  # Cat 2 LED Tube
                (3, 2, 4, None, 4, 1000.0),   # Inactive Legacy Cement
                (4, 3, 2, None, 10, 500.0),   # Unverified QR LED Tube (excluded)
                (5, 4, 1, 1, 1, 200.0),       # Vulcaseal (COD confirmed)
                (6, 5, 2, None, 10, 1500.0),  # LED Tube (ready_for_dispatch QR verified)
                (7, 6, 3, None, 10, 500.0),   # Cancelled
                (8, 7, 1, 2, 6, 300.0),       # Payment rejected
            ],
        )
        conn.executemany(
            "INSERT INTO payments VALUES (?, ?, ?, ?, ?)",
            [
                (1, 1, "qr", "verified", 3600.0),
                (2, 2, "cash", "paid", 1100.0),
                (3, 3, "qr", "pending_verification", 600.0),
                (4, 4, "cash", "payment_due", 250.0),
                (5, 5, "qr", "verified", 1650.0),
                (6, 6, "qr", "verified", 600.0),
                (7, 7, "cash", "rejected", 350.0),
            ],
        )
        conn.executemany(
            "INSERT INTO deliveries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (1, "D1", 1, 2, 1, "delivered", "pickup", f"{d1} 08:00:00", f"{d1} 10:00:00"),
                (2, "D2", 2, 3, 2, "delivered", "motorcycle", f"{d2} 08:00:00", f"{d2} 09:00:00"),
                (3, "D3", 3, 2, 1, "confirmed", "pickup", None, None),
                (4, "D5", 5, 2, 1, "authorized", "pickup", f"{d3} 09:00:00", None),
                (5, "DCANC", 6, 2, 1, "cancelled", "pickup", None, None),
            ],
        )
        conn.executemany(
            "INSERT INTO inventory_logs VALUES (?, ?, ?, ?, ?, ?)",
            [
                (1, 1, "stock_in", 100, "Weekly supplier restock", f"{d1} 06:00:00"),
                (2, 2, "stock_in", 50, "Initial stock on product creation", f"{d1} 06:05:00"),
                (3, 3, "stock_out", 10, "Checkout Order #CANC1", f"{d1} 10:00:00"),
                (4, 3, "stock_in", 10, "Restored stock from Order #CANC1 (Cancelled)", f"{d1} 10:15:00"),
                (5, 2, "stock_out", 20, "Checkout Order #O1", f"{d1} 07:30:00"),
                (6, 2, "adjustment", -5, "Damaged stock count adjustment", f"{d2} 09:00:00"),
            ],
        )
        return conn, d1, d2, d3

    def test_zero_vat_sales_open_orders_payments_inventory_and_deliveries(self):
        conn, d1, d2, d3 = self._build_full_memory_db()
        try:
            fc = build_forecast_report(conn, {"horizon": "30", "date_preset": "last30"})
            ops = build_operational_reports(conn, {"preset": "last30"})
            bi = build_dashboard_intelligence(conn, fc, ops)

            # 1. Zero VAT anywhere in BI dictionary (word-boundary check so 'observation' does not match)
            self.assertIsNone(re.search(r"\bvat\b", json.dumps(bi), re.IGNORECASE))

            # 2. Validated Sales & Revenue separation (Realized orders #1=3600, #2=1100, #5=1650 => 6350 total; mer=5900; deliv=450)
            self.assertEqual(bi["overview"]["merchandise_revenue"], 5900.0)
            self.assertEqual(bi["overview"]["delivery_fees_total"], 450.0)
            self.assertIn("Merchandise ₱5,900.00 · Delivery ₱450.00", bi["overview"]["sales"]["explanation"])

            # 3. Open Orders (Order #3, #4, #5 = 3) vs Awaiting Admin Action (#3 = 1)
            self.assertEqual(bi["overview"]["open_orders_count"], 3)
            self.assertEqual(bi["overview"]["awaiting_admin_count"], 1)

            # 4. Top-Selling Share divides by realized merchandise item revenue (400 + 3000 + 1000 + 1500 = 5900)
            top_map = {p["name"]: p for p in bi["sales"]["top_selling"]}
            self.assertAlmostEqual(top_map["LED Tube"]["share_pct"], round(4500.0 / 5900.0 * 100.0, 1), places=1)

            # 5. Payment Split: Verified=3 (6350), QR Pending=1 (600), COD Due=1 (250), Rejected=1 (350), Cancelled Verified=1 (600)
            ps = bi["sales"]["payment_summary"]
            self.assertEqual(ps["verified_count"], 3)
            self.assertEqual(ps["verified_amount"], 6350.0)
            self.assertEqual(ps["pending_count"], 1)
            self.assertEqual(ps["pending_amount"], 600.0)
            self.assertEqual(ps["cod_due_count"], 1)
            self.assertEqual(ps["cod_due_amount"], 250.0)
            self.assertEqual(ps["rejected_count"], 1)
            self.assertEqual(ps["cash"]["rejected_count"], 1)
            self.assertEqual(ps["cancelled_verified_count"], 1)

            # 6. Pre-store zero-day guard on Last 30 preset (true span d1..d3 = 4 days < 14 -> stays Limited data!)
            dq = fc["data_quality"]
            self.assertEqual(dq["observed_calendar_days"], 4)
            self.assertTrue(dq["is_preliminary"])
            self.assertFalse(dq["slow_moving_ready"])
            self.assertIn("Limited data", dq["confidence_badge"])

            # Option A Eligible Forecast Demand excludes #3 unverified (10 pcs LED) & #7 payment_rejected & #6 cancelled
            # Active items remaining: LED Tube (20+10=30), Paint Thinner (8), Vulcaseal (1) = 39 active + 4 inactive Legacy Cement
            self.assertEqual(fc["chart"]["historical_total"], 39)
            self.assertEqual(fc["chart"]["inactive_historical_units"], 4)

            # 7. Mutually exclusive Stock KPIs: LED Tube (80 < 225) => Restock Soon; Paint Thinner (0) => Restock Soon;
            #    Vulcaseal (stock=100 >= 3 * proj_90d=69) => Overstock Risk; total 2 + 1 + 0 == 3 (while physical threshold > 20 = 2)!
            self.assertEqual(fc["kpis"]["restock_needed_count"], 2)
            self.assertEqual(fc["kpis"]["overstock_risk_count"], 1)
            self.assertEqual(fc["kpis"]["sufficient_stock_count"], 0)
            self.assertEqual(fc["kpis"]["physical_sufficient_count"], 2)
            self.assertEqual(
                fc["kpis"]["restock_needed_count"] + fc["kpis"]["overstock_risk_count"] + fc["kpis"]["sufficient_stock_count"],
                fc["kpis"]["active_products_evaluated"],
            )

            # 8. Mixed variation units flagged cleanly on Vulcaseal (can, pouch)
            all_inv = {r["name"]: r for r in fc["all_inventory_rows"]}
            self.assertTrue(all_inv["Vulcaseal"]["has_mixed_units"])
            self.assertEqual(all_inv["Vulcaseal"]["variation_units"], ["can", "pouch"])

            # 9. Demand Momentum gated to Limited History under <14d window
            self.assertEqual(all_inv["LED Tube"]["trend_label"], "Limited History")

            # 10. Option A Inventory Movement isolates cancellation churn (10 out / 10 restored) & includes adjustment (-5)
            mov = fc["movement_summary"]
            self.assertEqual(mov["supplier_stock_in"], 100)
            self.assertEqual(mov["initial_stock_in"], 50)
            self.assertEqual(mov["total_stock_in"], 150)
            self.assertEqual(mov["total_stock_out"], 20)
            self.assertEqual(mov["adjustment_net"], -5)
            self.assertEqual(mov["net_change"], 125)
            self.assertEqual(mov["cancellation_restored_in"], 10)
            self.assertEqual(mov["cancelled_order_out"], 10)

            # 11. Delivery Analytics standardized active base = 4 (D1, D2 delivered; D3, D5 pending; DCANC=1 excluded from 4)
            dv = bi["delivery"]["analytics"]
            self.assertEqual(dv["total_deliveries"], 4)
            self.assertEqual(dv["completed_deliveries"], 2)
            self.assertEqual(dv["cancelled_deliveries"], 1)
            self.assertEqual(dv["completion_rate_pct"], 50.0)
            self.assertEqual(sum(v["total"] for v in dv["vehicle_breakdown"]), 4)
            self.assertEqual(sum(d["assigned_count"] for d in dv["driver_activity"]), 4)
            self.assertEqual(sum(v["assigned_count"] for v in dv["vehicle_activity"]), 4)

            # 12. Category 2 filter must scope Payment Analysis strictly to Category 2 item revenue (Order #1 3000 + Order #5 1500 = 4500)
            fc_c2 = build_forecast_report(conn, {"horizon": "30", "category_id": "2"})
            ops_c2 = build_operational_reports(conn, {"preset": "all", "category_id": "2"})
            bi_c2 = build_dashboard_intelligence(conn, fc_c2, ops_c2)
            self.assertEqual(ops_c2["kpis"]["total_revenue"], 4500.0)
            self.assertEqual(bi_c2["sales"]["payment_summary"]["verified_amount"], 4500.0)
            self.assertEqual(bi_c2["sales"]["payment_summary"]["pending_amount"], 500.0)

            # 13. Bounded cohort Dec 07..today-2 (#5 created on d3, assigned d_future) includes D5 in cohort Delivery Analytics!
            fc_d3 = build_forecast_report(conn, {"horizon": "30", "date_preset": "custom", "start_date": d3, "end_date": d3})
            ops_d3 = build_operational_reports(conn, {"preset": "custom", "start_date": d3, "end_date": d3})
            bi_d3 = build_dashboard_intelligence(conn, fc_d3, ops_d3)
            self.assertEqual(bi_d3["overview"]["open_orders_count"], 1)
            self.assertEqual(bi_d3["delivery"]["analytics"]["total_deliveries"], 1)
            self.assertEqual(bi_d3["delivery"]["analytics"]["pending_deliveries"], 1)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
