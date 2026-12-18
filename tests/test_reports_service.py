from datetime import datetime
import sqlite3
import os
import sys
import unittest
import xml.etree.ElementTree as ET

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tests._bootstrap import ensure_test_database
ensure_test_database()

from app.services.reports_service import (
    _clean_date,
    _parse_dt,
    _resolve_reporting_dates,
    build_excel_workbook_xml,
    build_operational_reports,
)


class OperationalReportsServiceTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(
            """
            CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT, role TEXT);
            CREATE TABLE categories (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE products (
                id INTEGER PRIMARY KEY, name TEXT, unit TEXT,
                category_id INTEGER, is_active INTEGER
            );
            CREATE TABLE orders (
                id INTEGER PRIMARY KEY, customer_id INTEGER, order_code TEXT,
                created_at TEXT, order_status TEXT, total_amount REAL,
                subtotal REAL, delivery_fee REAL, vat_amount REAL, recipient_name TEXT
            );
            CREATE TABLE order_items (
                id INTEGER PRIMARY KEY, order_id INTEGER, product_id INTEGER,
                quantity INTEGER, subtotal REAL
            );
            CREATE TABLE payments (
                id INTEGER PRIMARY KEY, order_id INTEGER, method TEXT,
                payment_status TEXT, amount REAL
            );
            INSERT INTO users VALUES (1, 'Ari', 'customer'), (2, 'Bea', 'customer');
            INSERT INTO categories VALUES (10, 'Masonry'), (20, 'Plumbing');
            INSERT INTO products VALUES
                (1, 'Cement Mix', 'bag', 10, 1),
                (2, 'PVC Pipe', 'piece', 20, 1);
            INSERT INTO orders VALUES
                (1, 1, 'RML-001', '2026-06-05 10:00:00', 'delivered', 1000, 1000, 0, 0, 'Ari'),
                (2, 1, 'RML-002', '2026-06-20 10:00:00', 'delivered', 500, 500, 0, 0, 'Ari'),
                (3, 2, 'RML-003', '2026-07-03 10:00:00', 'pending_payment', 300, 300, 0, 0, 'Bea'),
                (4, 2, 'RML-004', '2026-07-04 10:00:00', 'cancelled', 400, 400, 0, 0, 'Bea'),
                (5, 2, 'RML-005', '2026-07-07 10:00:00', 'ready_for_dispatch', 250, 250, 0, 0, 'Bea'),
                (6, 1, 'RML-006', '2026-07-09 10:00:00', 'payment_rejected', 100, 100, 0, 0, 'Ari');
            INSERT INTO order_items VALUES
                (1, 1, 1, 2, 800), (2, 1, 2, 1, 200),
                (3, 2, 1, 1, 500), (4, 3, 1, 3, 300),
                (5, 4, 2, 4, 400), (6, 5, 2, 1, 250),
                (7, 6, 1, 1, 100);
            INSERT INTO payments VALUES
                (1, 1, 'qr', 'verified', 1000),
                (2, 2, 'cash', 'paid', 500),
                (3, 3, 'cash', 'payment_due', 0),
                (4, 4, 'qr', 'verified', 400),
                (5, 5, 'qr', 'pending', 0),
                (6, 6, 'qr', 'failed', 0);
            """
        )

    def tearDown(self):
        self.conn.close()

    def build_report(self, **filters):
        report_filters = {
            "preset": "custom",
            "start_date": "2026-06-01",
            "end_date": "2026-07-31",
            "product_id": "",
            "category_id": "",
        }
        report_filters.update(filters)
        return build_operational_reports(self.conn, report_filters)

    def test_date_only_and_timestamp_parsing(self):
        self.assertEqual(_parse_dt("2026-06-05").strftime("%Y-%m-%d"), "2026-06-05")
        self.assertEqual(_parse_dt("2026-06-05 10:00:00").hour, 10)
        self.assertEqual(_clean_date("2026-02-31"), "")
        preset, start, end, _, _, label = _resolve_reporting_dates("last7", "", "")
        self.assertEqual(preset, "last7")
        start_day = datetime.strptime(start, "%Y-%m-%d").date()
        end_day = datetime.strptime(end, "%Y-%m-%d").date()
        self.assertEqual((end_day - start_day).days, 6)
        self.assertEqual(label, "Last 7 Days")

    def test_revenue_order_filters_and_monthly_series(self):
        report = self.build_report()
        kpis = report["kpis"]

        self.assertEqual(kpis["total_revenue"], 1500)
        self.assertEqual(kpis["completed_orders"], 2)
        self.assertEqual(kpis["cancelled_orders"], 1)
        self.assertEqual(kpis["avg_order_value"], 750)
        self.assertEqual(kpis["total_units_sold"], 4)
        self.assertEqual(kpis["retention_rate"], 100)
        self.assertEqual(kpis["total_orders"], 6)
        self.assertEqual(report["pending_orders"], 1)

        statuses = {status["key"]: status["count"] for status in report["status_distribution"]}
        self.assertEqual(statuses["completed"], 2)
        self.assertEqual(statuses["pending"], 1)
        self.assertEqual(statuses["processing"], 1)
        self.assertEqual(statuses["cancelled"], 1)
        self.assertEqual(statuses["rejected"], 1)
        self.assertEqual(statuses["other"], 0)
        self.assertEqual(report["customer_mix"], {
            "new": 0, "repeat": 2, "total": 2, "new_pct": 0.0, "repeat_pct": 100.0,
        })

        products = {p["name"]: p for p in report["top5_products"]}
        self.assertEqual(products["Cement Mix"]["revenue"], 1300)
        self.assertEqual(products["Cement Mix"]["qty_sold"], 3)
        self.assertEqual(products["PVC Pipe"]["revenue"], 200)

        categories = {c["name"]: c for c in report["category_sales"]}
        self.assertEqual(categories["Masonry"]["percentage"], 86.7)
        self.assertEqual(categories["Plumbing"]["percentage"], 13.3)

        months = {m["ym"]: m for m in report["monthly_data"]}
        self.assertEqual(months["2026-06"]["realized"], 1500)
        self.assertEqual(months["2026-07"]["pending"], 550)
        self.assertEqual(months["2026-07"]["cancelled"], 400)
        self.assertEqual(months["2026-07"]["payment_issue"], 100)
        self.assertEqual(months["2026-07"]["units"], 5)
        self.assertEqual(months["2026-06"]["aov"], 750)
        daily = {point["date"]: point for point in report["daily_activity"]["points"]}
        self.assertEqual(daily["2026-06-05"]["order_count"], 1)
        self.assertEqual(daily["2026-06-05"]["revenue"], 1000)
        self.assertEqual(daily["2026-07-04"]["order_count"], 1)
        self.assertEqual(daily["2026-07-04"]["revenue"], 0)
        self.assertGreater(report["daily_activity"]["max_orders"], 0)
        self.assertEqual(report["daily_activity"]["max_revenue"], 1000)

    def test_product_and_category_filters_apply_to_the_same_items(self):
        matching = self.build_report(product_id="1", category_id="10")
        self.assertEqual(matching["kpis"]["total_revenue"], 1300)
        self.assertEqual(len(matching["kpis"]["realized_orders"]), 2)
        self.assertEqual(matching["monthly_data"][-1]["pending"], 300)
        self.assertEqual(matching["monthly_data"][-1]["payment_issue"], 100)

        report = self.build_report(product_id="1", category_id="20")
        self.assertEqual(report["orders"], [])
        self.assertEqual(report["kpis"]["total_revenue"], 0)
        self.assertEqual(report["kpis"]["realized_orders"], [])
        self.assertFalse(report["monthly_has_data"])

    def test_customer_mix_separates_single_order_new_customers(self):
        self.conn.executescript(
            """
            INSERT INTO users VALUES (3, 'Cam', 'customer');
            INSERT INTO orders VALUES
                (7, 3, 'RML-007', '2026-07-10 10:00:00', 'pending_payment', 50, 50, 0, 0, 'Cam');
            INSERT INTO order_items VALUES (8, 7, 2, 1, 50);
            INSERT INTO payments VALUES (7, 7, 'cash', 'payment_due', 0);
            """
        )
        report = self.build_report()
        self.assertEqual(report["customer_mix"], {
            "new": 1, "repeat": 2, "total": 3, "new_pct": 33.3, "repeat_pct": 66.7,
        })

    def test_empty_date_range_has_zeroed_metrics_and_no_chart_points(self):
        report = self.build_report(start_date="2025-01-01", end_date="2025-01-02")
        self.assertEqual(report["kpis"]["total_orders"], 0)
        self.assertEqual(report["kpis"]["total_revenue"], 0)
        self.assertEqual(report["pending_orders"], 0)
        self.assertEqual(report["daily_activity"]["points"], [])
        self.assertEqual(report["daily_activity"]["max_revenue"], 0)
        self.assertEqual(sum(status["count"] for status in report["status_distribution"]), 0)
        self.assertEqual(report["customer_mix"]["total"], 0)

    def test_excel_export_includes_filtered_calculations_and_trends(self):
        report = self.build_report(product_id="1", category_id="10")
        workbook = build_excel_workbook_xml(report)
        ET.fromstring(workbook)
        self.assertIn('ss:Name="Executive KPIs"', workbook)
        self.assertIn('ss:Name="Top Products"', workbook)
        self.assertIn('ss:Name="Top Selling"', workbook)
        self.assertIn('ss:Name="Categories"', workbook)
        self.assertIn('ss:Name="Order Status"', workbook)
        self.assertIn('ss:Name="Daily Activity"', workbook)
        self.assertIn('ss:Name="Monthly Sales"', workbook)
        self.assertIn("Product Filter", workbook)
        self.assertIn("Cement Mix", workbook)
        self.assertIn("&#8369;", workbook)
        self.assertIn("Realized non-cancelled orders", workbook)
        self.assertIn('ss:Name="Payment Methods"', workbook)
        self.assertIn('ss:Name="Delivery Analytics"', workbook)

    def test_payment_method_weekly_monthly_and_delivery_analytics(self):
        report = self.build_report()
        pm = report["payment_method_distribution"]
        self.assertTrue(pm["has_data"])
        self.assertEqual(pm["qr"]["count"], 3)
        self.assertEqual(pm["cash"]["count"], 2)
        self.assertEqual(pm["qr"]["realized_amount"], 1000)
        self.assertEqual(pm["cash"]["realized_amount"], 500)
        self.assertTrue(len(report["weekly_activity"]["points"]) >= 1)
        self.assertTrue(len(report["monthly_activity"]["points"]) >= 1)
        self.assertEqual(sum(s["count"] for s in report["workflow_status_distribution"]), 6)

        # Verify delivery analytics with deliveries & trucks tables populated
        self.conn.executescript(
            """
            CREATE TABLE trucks (id INTEGER PRIMARY KEY, truck_code TEXT, vehicle_category TEXT, vehicle_name TEXT);
            CREATE TABLE deliveries (
                id INTEGER PRIMARY KEY, delivery_code TEXT, order_id INTEGER, driver_id INTEGER, truck_id INTEGER,
                delivery_status TEXT, vehicle_category TEXT, authorized_at TEXT, delivered_at TEXT
            );
            INSERT INTO users VALUES (4, 'Driver One', 'driver');
            INSERT INTO trucks VALUES (1, 'RML-MC-01', 'motorcycle', 'Honda TMX');
            INSERT INTO deliveries VALUES
                (1, 'DLV-01', 1, 4, 1, 'delivered', 'motorcycle', '2026-06-05 08:00:00', '2026-06-05 11:00:00'),
                (2, 'DLV-02', 5, 4, 1, 'en_route', 'motorcycle', '2026-06-06 08:00:00', NULL);
            """
        )
        # Ensure orders have created_at / assigned_date / authorized_at compatibility
        self.conn.execute("ALTER TABLE orders ADD COLUMN assigned_date TEXT")
        self.conn.execute("ALTER TABLE orders ADD COLUMN authorized_at TEXT")
        self.conn.execute("ALTER TABLE orders ADD COLUMN vehicle_category TEXT")
        self.conn.execute("UPDATE orders SET assigned_date = '2026-06-05' WHERE id = 1")
        deliv_rep = self.build_report()["delivery_analytics"]
        self.assertTrue(deliv_rep["has_data"])
        self.assertEqual(deliv_rep["total_deliveries"], 2)
        self.assertEqual(deliv_rep["completed_deliveries"], 1)
        self.assertEqual(deliv_rep["in_transit_deliveries"], 1)
        self.assertEqual(deliv_rep["completion_rate_pct"], 50.0)
        self.assertEqual(deliv_rep["avg_completion_hours"], 3.0)
        self.assertEqual(deliv_rep["on_time_rate_pct"], 100.0)
        self.assertEqual(deliv_rep["carrier_breakdown"]["lalamove_count"], 0)


if __name__ == "__main__":
    unittest.main()
