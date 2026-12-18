import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tests._bootstrap import ensure_test_database
ensure_test_database()

from app import app


class AdminReportsRouteTests(unittest.TestCase):
    def setUp(self):
        self.client = app.test_client()
        with self.client.session_transaction() as session:
            session["user_id"] = 1
            session["role"] = "admin"
            session["user_name"] = "Admin"
            session["_fresh"] = True

    def test_reports_page_matches_analytics_layout_and_preserves_filters(self):
        response = self.client.get("/admin/reports")
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        for content in (
            "Analytics &amp; Reports",
            "Business performance, sales, products, and customer insights.",
            "Last 7 Days",
            "Last 30 Days",
            "Last 90 Days",
            "Orders per Day",
            "Revenue Trend",
            "Order Status Distribution",
            "Top-Selling Products",
            "Product Revenue Ranking",
            "Sales by Category",
            "Customer Insights",
            "Export Excel",
            "Total Orders",
            "Total Revenue",
            "Average Order Value",
            "Pending Orders",
            "Download PDF",
        ):
            self.assertIn(content, html)
        self.assertNotIn("Export Reports", html)
        self.assertEqual(html.count("Export Excel"), 1)
        self.assertEqual(html.count("Download PDF"), 1)

    def test_custom_date_filter_and_excel_csv_exports(self):
        filtered = self.client.get(
            "/admin/reports?start_date=2026-11-01&end_date=2026-11-30"
        )
        self.assertEqual(filtered.status_code, 200)
        self.assertIn("Custom (2026-11-01 to 2026-11-30)", filtered.get_data(as_text=True))

        excel = self.client.get(
            "/admin/reports/export?format=excel&start_date=2026-11-01&end_date=2026-11-30"
        )
        self.assertEqual(excel.status_code, 200)
        self.assertIn('ss:Name="Monthly Sales"', excel.get_data(as_text=True))
        self.assertIn('ss:Name="Order Status"', excel.get_data(as_text=True))
        self.assertIn('ss:Name="Daily Activity"', excel.get_data(as_text=True))

        csv_export = self.client.get("/admin/reports/export?format=csv")
        self.assertEqual(csv_export.status_code, 200)
        csv_body = csv_export.get_data(as_text=True)
        self.assertIn("RML Construction Supply - Operational Reports Export", csv_body)
        self.assertIn("Pending Orders", csv_body)


if __name__ == "__main__":
    unittest.main()
