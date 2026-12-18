"""Automated verification tests for the redesigned RML Construction Supply landing page."""
import os
import re
import sys
import unittest

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from tests._bootstrap import ensure_test_database
ensure_test_database()

from app import app
from app.models import get_db


class TestLandingRedesign(unittest.TestCase):
    def setUp(self):
        self.app = app
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()

    def test_01_eight_section_hierarchy_and_copy(self):
        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)

        # Verify all 8 sections appear in the exact required order
        markers = [
            'class="rml-store-header"',
            "BUILDING QUALITY.",
            "QUALITY BUILDING MATERIALS",
            "POPULAR CONSTRUCTION SUPPLIES",
            ">SPOTLIGHT<",
            "WHY CHOOSE RML",
            "LET'S BUILD SOMETHING GREAT.",
            'class="rml-store-footer"',
        ]
        positions = []
        for m in markers:
            idx = html.find(m)
            self.assertNotEqual(idx, -1, f"Missing expected landing page marker: {m}")
            positions.append(idx)
        self.assertEqual(positions, sorted(positions), "Landing page sections are not in the expected 1-8 order")

        # Navigation links
        for nav_label in ["Home", "Products", "Categories", "About Us", "Contact Us"]:
            self.assertIn(nav_label, html)

        # Featured two cards
        self.assertIn("Shop Materials", html)
        self.assertIn("TOOLS FOR EVERY PROJECT", html)
        self.assertIn("Explore Tools", html)

        # Why Choose RML pillars
        for pillar in ["Quality Products", "Competitive Prices", "Reliable Availability", "Convenient Shopping"]:
            self.assertIn(pillar, html)

        # Bottom CTA
        self.assertIn("SHOP ALL PRODUCTS", html)

    def test_02_dynamic_popular_products_from_database(self):
        conn = get_db()
        cement = conn.execute("SELECT id, name FROM products WHERE name = 'Cement' AND is_active = 1").fetchone()
        bakal = conn.execute("SELECT id, name FROM products WHERE name IN ('Deformed Steel Rebar', 'Bakal') AND is_active = 1").fetchone()
        conn.close()

        resp = self.client.get("/")
        html = resp.get_data(as_text=True)

        # Must include carousel controls & product cards with Peso symbol
        self.assertIn('id="popularCarouselTrack"', html)
        self.assertIn('id="carouselPrevBtn"', html)
        self.assertIn('id="carouselNextBtn"', html)
        self.assertIn("&#8369;", html)

        if cement:
            self.assertIn(f"/customer/catalog?product={cement['id']}", html)
        if bakal:
            self.assertIn(f"/customer/catalog?product={bakal['id']}", html)

    def test_03_all_ten_spotlight_categories_and_filtered_listings(self):
        resp = self.client.get("/")
        html = resp.get_data(as_text=True)

        expected_spotlight = [
            "Cement",
            "Steel Products",
            "Lumber and Plywood",
            "Roofing Materials",
            "Plumbing Supplies",
            "Electrical Supplies",
            "Paint and Finishing",
            "Construction Tools",
            "Hardware and Fasteners",
            "Safety Equipment",
        ]
        for label in expected_spotlight:
            self.assertIn(f'<span class="rml-spotlight-label">{label}</span>', html)

        # Extract all Spotlight & Featured hrefs and verify every filtered catalog page returns real products
        spotlight_hrefs = re.findall(r'<a href="([^"]+)" class="rml-spotlight-item">', html)
        featured_hrefs = re.findall(r'<a href="([^"]+)" class="rml-featured-card">', html)
        self.assertEqual(len(spotlight_hrefs), 10)
        self.assertEqual(len(featured_hrefs), 2)

        conn = get_db()
        cust = conn.execute("SELECT id, name FROM users WHERE role='customer' AND is_active=1 LIMIT 1").fetchone()
        conn.close()

        with self.client.session_transaction() as sess:
            sess["user_id"] = cust["id"]
            sess["role"] = "customer"
            sess["user_name"] = cust["name"]

        for href in spotlight_hrefs + featured_hrefs:
            clean_href = href.replace("&amp;", "&")
            cat_resp = self.client.get(clean_href)
            self.assertEqual(cat_resp.status_code, 200, f"Filtered route {clean_href} failed")
            cat_html = cat_resp.get_data(as_text=True)
            self.assertNotIn("No construction materials found", cat_html, f"Filtered route {clean_href} returned 0 products")
            self.assertIn("b2b-product-card", cat_html)

    def test_04_banner_static_images_and_authenticated_customer_nav(self):
        for img_asset in [
            "/static/images/landing_hero_editorial.jpg",
            "/static/images/landing_featured_materials.jpg",
            "/static/images/landing_featured_tools.jpg",
            "/static/images/landing_promo_cta.jpg",
        ]:
            r = self.client.get(img_asset)
            self.assertEqual(r.status_code, 200, f"Missing banner image {img_asset}")
            self.assertGreater(len(r.data), 10000)
            r.close()

        conn = get_db()
        cust = conn.execute("SELECT id, name FROM users WHERE role='customer' AND is_active=1 LIMIT 1").fetchone()
        conn.close()

        with self.client.session_transaction() as sess:
            sess["user_id"] = cust["id"]
            sess["role"] = "customer"
            sess["user_name"] = cust["name"]

        resp = self.client.get("/", follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/customer/catalog", resp.headers.get("Location", ""))


if __name__ == "__main__":
    unittest.main()
