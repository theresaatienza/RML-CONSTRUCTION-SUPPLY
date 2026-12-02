# RML Construction Supply

A web-based construction materials ordering, inventory, payment verification, and live GPS delivery management system built for **RML Construction Supply** (Lipa City, Batangas).

---

## Project Overview

The system provides three role-isolated operational portals within a single Flask web application:

- **Customer Portal:** Public landing page, customer registration & login (credentials, Google OAuth 2.0, and optional 3-step ID/facial recognition verification), live product & variation catalog, shopping cart, checkout, automatic delivery slot reservation, online QR and Cash on Delivery (COD) payment workflows, live GPS order tracking, notifications, and printable invoices.
- **Administrator Console:** KPI operations dashboard, order review & manual/automatic schedule assignment, conflict detection, QR payment verification & COD approval, pre-dispatch delivery authorization, admin-controlled order cancellation with automatic stock restoration, inventory & variation management, fleet live GPS console, automatic sales/order reports, and role/access audit logging.
- **Driver Portal:** Assigned daily schedule, dispatch authorization enforcement, live mobile GPS sharing & OSRM road route preview, independent on-site COD cash collection confirmation, and site delivery acknowledgment.

---

## Technologies Used

- **Backend:** Python 3, Flask, Flask-WTF (CSRF), Werkzeug Security, Google Auth (`google-auth`)
- **Database:** Supabase PostgreSQL (production via `DATABASE_URL` & `psycopg2-binary`), SQLite3 (optional local dev/test fallback)
- **Frontend:** HTML5 (Jinja2 Templates), CSS3, Bootstrap 5.3, Bootstrap Icons, JavaScript
- **Mapping & Routing:** OpenStreetMap, Leaflet.js, Browser Geolocation API, Open Source Routing Machine (OSRM)
- **Server & Hosting:** Gunicorn WSGI (`wsgi:app`) on Render
- **Image & PDF Processing:** Pillow, fpdf2

---

## Project Directory Structure

```text
RML_Construction_Supply/
├── app/
│   ├── __init__.py                 # Application factory (create_app) & context processor
│   ├── models/
│   │   ├── __init__.py
│   │   ├── database.py             # Database connection, schema migrations, catalog seeding
│   │   └── catalog_data.py         # Official RML product & variation catalog definitions
│   ├── routes/
│   │   ├── __init__.py             # Blueprint definitions (main_bp, verify_bp) & Jinja filters
│   │   ├── auth.py                 # Public landing, authentication, Google OAuth, 3-step verification
│   │   ├── customer.py             # Customer catalog, cart, checkout, orders, payments, tracking
│   │   ├── admin.py                # Admin dashboard, orders, inventory, deliveries, payments, reports, access
│   │   └── driver.py               # Driver schedule, delivery confirmation, COD collection, GPS APIs
│   ├── services/
│   │   ├── __init__.py
│   │   ├── cart_service.py         # Cart calculation, stock validation, and legacy session migration
│   │   ├── scheduling_service.py   # Automatic delivery slot proposal & stale reservation expiration
│   │   └── gps_service.py          # OSRM road routing, Batangas geocoding, and signal staleness checks
│   └── utils/
│       ├── __init__.py
│       ├── security.py             # Role-based access decorators, login rate limiting, audit logging
│       └── helpers.py              # Input validators, order code formatting, image URL normalization
├── templates/                      # Jinja2 HTML templates (admin/, auth/, customer/, driver/)
├── static/                         # Static assets (css/, js/, images/, images/products/)
├── database/                       # Local SQLite dev database (gitignored) & backups
├── tests/                          # Automated unit and integration test suites
├── scripts/                        # Maintenance utilities (schema inspection, catalog check, lock reset)
├── docs/design_mockups/            # High-fidelity UI reference mockups
├── config.py                       # Centralized environment and Flask configuration
├── run.py                          # Local development entry point
├── wsgi.py                         # Production WSGI entry point (Gunicorn)
├── run_app.bat                     # Windows startup helper script
├── requirements.txt                # Python dependencies
├── .env.example                    # Environment configuration template
├── .gitignore                      # Git ignore rules
└── README.md                       # Project documentation
```

---

## Installation Requirements

- **Python:** 3.10 or newer
- **pip:** Python package installer

Create and activate a virtual environment from the project root, then install dependencies:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
```

*(On macOS/Linux: `python3 -m venv .venv && source .venv/bin/activate && pip install -r requirements.txt`)*

---

## Environment Configuration

Copy `.env.example` to `.env` in the project root and configure your environment values:

```powershell
Copy-Item .env.example .env
```

Available settings in `.env`:
- `FLASK_ENV` — `development` locally, `production` on Render.
- `FLASK_DEBUG` — `1` locally if desired, `0` in production.
- `AUTO_INIT_DB` — `1` locally for SQLite auto-setup, **`0` in production** so existing Supabase PostgreSQL records/schema are never altered on startup.
- `FLASK_SECRET_KEY` — Secret key used to sign Flask session cookies (required strong 16+ char random string in production).
- `SESSION_COOKIE_SECURE` — `0` for HTTP local dev, `1` (default in production) for HTTPS.
- `TRUST_PROXY` — Set to `1` behind a single reverse proxy (e.g. Render).
- `MAX_CONTENT_LENGTH_MB` — Maximum request payload size in MB (default: `10`).
- `DATABASE_URL` — Required PostgreSQL connection URI in production (Supabase).
- `DATABASE_PATH` — Optional local SQLite path when `DATABASE_URL` is unset in development (defaults to `database/rml_database.db`).
- `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `GOOGLE_REDIRECT_URI` — Google OAuth 2.0 Web Client credentials and callback URI (`https://<your-domain>/auth/google/callback` in production).

---

## Database Setup Instructions

In **local development** (`AUTO_INIT_DB=1`), `init_db()` in `app/models/database.py` initializes missing SQLite tables, settings, and demo/catalog data. In **production** (`FLASK_ENV=production`), `AUTO_INIT_DB` defaults to `0` and demo-account creation is disabled so the live Supabase PostgreSQL database is never modified on startup.

Optional maintenance scripts (run intentionally from the project root):
- Inspect database tables and row counts: `python scripts/inspect_schema.py`
- Verify database catalog alignment: `python scripts/verify_catalog.py`
- Reset temporary login rate-limit locks: `python scripts/reset_account_locks.py`

---

## Running the Flask Application

### Local Development
```powershell
.\.venv\Scripts\Activate.ps1
python run.py
```

The server starts on `http://127.0.0.1:5000`:
- **Customer Portal / Landing:** `http://127.0.0.1:5000/`
- **Admin Console Sign-In:** `http://127.0.0.1:5000/admin/login`
- **Driver Portal Sign-In:** `http://127.0.0.1:5000/driver/login`

### Production Deployment (Render)
Use the single-worker Gunicorn command (required so the in-process reservation expiry worker runs once without duplicate inventory restoration):

```bash
gunicorn -w 1 --threads 8 --timeout 120 -b 0.0.0.0:$PORT wsgi:app
```

### Known Limitations
- **HTTPS required on mobile devices:** Browser `getUserMedia` (Camera / Face Recognition / ID OCR) and `navigator.geolocation` (Driver GPS) require HTTPS in production (or `127.0.0.1` locally).
- **Client-side ID OCR:** Step 1 OCR extracts text in the browser; `id_verified = 1` indicates workflow completion rather than government-database authenticity verification.
- **Simulated GPS:** Disabled by default; only available when explicitly enabled for demo (`?demo_gps=1` or `window.RML_ALLOW_GPS_SIMULATION = true`).

---

## Running Automated Tests

Run `unittest` discovery across the `tests/` suite:

```powershell
python -m unittest discover -s tests -v
```

Individual workflow integration suites can also be executed directly:

```powershell
python tests/test_application_architecture.py
python tests/test_availability_workflow.py
python tests/test_admin_cancel_order.py
python tests/test_access_roles.py
python tests/test_driver_delivery.py
```
