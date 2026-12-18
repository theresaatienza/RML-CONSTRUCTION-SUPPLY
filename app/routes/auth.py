from datetime import datetime, timedelta
import json
import math
import os
import re
import secrets
import sqlite3
import time
from urllib.parse import urlencode
from flask import current_app, flash, jsonify, redirect, render_template, request, session, url_for
import requests as http_requests
from werkzeug.security import check_password_hash, generate_password_hash

try:
    from google.oauth2 import id_token as google_id_token
    from google.auth.transport import requests as google_transport_requests
    HAS_GOOGLE_AUTH = True
except ImportError:
    google_id_token = None
    google_transport_requests = None
    HAS_GOOGLE_AUTH = False

from app.models import get_db, create_notification
from app.models.database import DB_INTEGRITY_ERRORS
from app.routes import main_bp, verify_bp
from app.utils import (
    customer_required,
    check_login_rate_limit,
    record_login_failure,
    reset_login_failures,
    now_manila,
    validate_email_format,
    validate_password_strength,
    validate_ph_phone,
    _validate_ph_phone,
    _validate_name,
    _validate_id_number,
)


@main_bp.route("/")
def home():
    role = session.get("role")
    if role in ("admin", "staff"):
        return redirect(url_for("main.admin_dashboard"))
    if role == "driver":
        return redirect(url_for("main.driver_dashboard"))
    if role == "customer":
        return redirect(url_for("main.customer_catalog"))

    conn = get_db()

    # Fetch dynamic Popular Construction Supplies from the live database,
    # prioritizing core construction staples across key categories while
    # automatically including any active products from inventory.
    popular_raw = conn.execute(
        """
        SELECT p.*, c.name AS category_name,
               (SELECT COUNT(*) FROM product_variations pv WHERE pv.product_id = p.id AND pv.is_available = 1) AS var_count,
               (SELECT MIN(pv.price) FROM product_variations pv WHERE pv.product_id = p.id AND pv.is_available = 1 AND pv.price > 0) AS min_var_price
        FROM products p
        JOIN categories c ON p.category_id = c.id
        WHERE p.is_active = 1
        ORDER BY
            CASE p.name
                WHEN 'Cement' THEN 1
                WHEN 'Deformed Steel Rebar' THEN 2
                WHEN 'Neltex pvc pipe (orange)' THEN 3
                WHEN 'Corrugated GI Roofing Sheet' THEN 4
                WHEN 'Marine Plywood' THEN 5
                WHEN 'G.I Wire' THEN 6
                WHEN 'CENTRO Varnish' THEN 7
                WHEN 'E Tape' THEN 8
                WHEN 'Cut off Blade' THEN 9
                WHEN 'Solignum Wood Preservative' THEN 10
                WHEN 'Opple LED Bulb' THEN 11
                WHEN 'Helmet' THEN 12
                ELSE 50
            END ASC,
            CASE WHEN p.stock_quantity > 0 THEN 0 ELSE 1 END ASC,
            CASE WHEN p.image_url LIKE '/static/%' THEN 0 ELSE 1 END ASC,
            p.id ASC
        LIMIT 12
        """
    ).fetchall()

    popular_products = []
    for row in popular_raw:
        item = dict(row)
        display_price = item["min_var_price"] if item.get("min_var_price") else item["price"]
        item["display_price"] = float(display_price or 0)
        if item.get("var_count", 0) > 0:
            var_rows = conn.execute(
                "SELECT variation_name FROM product_variations WHERE product_id = ? AND is_available = 1 ORDER BY price ASC LIMIT 3",
                (item["id"],),
            ).fetchall()
            sample_names = ", ".join(v["variation_name"] for v in var_rows)
            if item["var_count"] > 3:
                item["variant_label"] = f"{item['var_count']} options ({sample_names}, ...)"
            else:
                item["variant_label"] = sample_names
        else:
            item["variant_label"] = item.get("category_name") or f"Per {item.get('unit', 'unit')}"
        popular_products.append(item)

    categories = conn.execute(
        """
        SELECT c.*,
               (SELECT COUNT(*) FROM products p WHERE p.category_id = c.id AND p.is_active = 1) AS product_count
        FROM categories c
        WHERE (SELECT COUNT(*) FROM products p WHERE p.category_id = c.id AND p.is_active = 1) > 0
        ORDER BY c.id ASC
        """
    ).fetchall()
    category_ids = {
        str(row["name"]).strip().casefold(): row["id"]
        for row in conn.execute("SELECT id, name FROM categories").fetchall()
    }

    def _category_href(name, collection):
        category_id = category_ids.get(name.casefold())
        if category_id is not None:
            return url_for("main.customer_catalog", category=category_id)
        return url_for("main.customer_catalog", collection=collection)

    # Resolve live product imagery from the database for the 10 Spotlight categories
    def _pick_product_image(where_clause, params=(), fallback="/static/images/products/cement-fortune.jpg"):
        r = conn.execute(
            f"SELECT image_url FROM products WHERE is_active = 1 AND ({where_clause}) ORDER BY CASE WHEN image_url LIKE '/static/%' THEN 0 ELSE 1 END, id ASC LIMIT 1",
            params,
        ).fetchone()
        return r["image_url"] if (r and r["image_url"]) else fallback

    spotlight_categories = [
        {
            "name": "Cement",
            "image_url": _pick_product_image("name = 'Cement' OR category_id = ?", (category_ids.get("cement & aggregates", -1),), fallback="/static/images/products/cement-fortune.jpg"),
            "href": _category_href("Cement & Aggregates", "materials"),
        },
        {
            "name": "Steel Products",
            "image_url": _pick_product_image("name IN ('Deformed Steel Rebar', 'Bakal') OR category_id = ?", (category_ids.get("steel & rebar", -1),), fallback="/static/images/products/bakal.jpg"),
            "href": _category_href("Steel & Rebar", "materials"),
        },
        {
            "name": "Lumber and Plywood",
            "image_url": _pick_product_image("name = 'Marine Plywood' OR category_id = ?", (category_ids.get("boards & lumber", -1),), fallback="/static/images/products/marine-plywood.jpg"),
            "href": _category_href("Boards & Lumber", "materials"),
        },
        {
            "name": "Roofing Materials",
            "image_url": _pick_product_image("name IN ('Corrugated GI Roofing Sheet', 'Yero', 'Plain Sheet')", fallback="/static/images/products/yero.jpg"),
            "href": url_for("main.customer_catalog", collection="roofing"),
        },
        {
            "name": "Plumbing Supplies",
            "image_url": _pick_product_image("name LIKE 'Neltex pvc pipe%' OR category_id = ?", (category_ids.get("plumbing & fittings", -1),), fallback="/static/images/products/neltex-pvc-pipe-orange.jpg"),
            "href": _category_href("Plumbing & Fittings", "tools"),
        },
        {
            "name": "Electrical Supplies",
            "image_url": _pick_product_image("name = 'Opple LED Bulb' OR category_id = ?", (category_ids.get("lighting & fixtures", -1),), fallback="/static/images/products/opple-led-bulb.jpg"),
            "href": url_for("main.customer_catalog", collection="electrical"),
        },
        {
            "name": "Paint and Finishing",
            "image_url": _pick_product_image("name = 'CENTRO Varnish' OR category_id = ?", (category_ids.get("paints & thinners", -1),), fallback="/static/images/products/centro-varnish.jpg"),
            "href": _category_href("Paints & Thinners", "materials"),
        },
        {
            "name": "Construction Tools",
            "image_url": _pick_product_image("name IN ('Cut off Blade', 'Steel Brush', 'Roller Brush')", fallback="/static/images/products/cut-off-blade.jpg"),
            "href": url_for("main.customer_catalog", collection="construction-tools"),
        },
        {
            "name": "Hardware and Fasteners",
            "image_url": _pick_product_image("name IN ('Door & Cabinet Hinge', 'Bisagra', 'G.I Wire')", fallback="/static/images/products/bisagra.jpg"),
            "href": url_for("main.customer_catalog", collection="hardware"),
        },
        {
            "name": "Safety Equipment",
            "image_url": _pick_product_image("name IN ('Helmet', 'Rubber Gloves')", fallback="/static/images/products/helmet.jpg"),
            "href": url_for("main.customer_catalog", collection="safety"),
        },
    ]

    conn.close()

    return render_template(
        "customer/landing.html",
        featured_products=popular_products[:6],
        popular_products=popular_products,
        categories=categories,
        spotlight_categories=spotlight_categories,
        category_ids={
            "cement": category_ids.get("cement & aggregates"),
            "steel": category_ids.get("steel & rebar"),
            "lumber": category_ids.get("boards & lumber"),
            "plumbing": category_ids.get("plumbing & fittings"),
            "paint": category_ids.get("paints & thinners"),
        },
    )


@main_bp.route("/login", methods=["GET", "POST"])
def login():
    if session.get("role") == "customer":
        next_url = request.args.get("next")
        if next_url and next_url.startswith("/") and not next_url.startswith("//"):
            return redirect(next_url)
        return redirect(url_for("main.customer_catalog"))
    elif session.get("role") in ("admin", "staff"):
        return redirect(url_for("main.admin_dashboard"))
    elif session.get("role") == "driver":
        return redirect(url_for("main.driver_dashboard"))

    if request.method == "POST":
        identifier = (request.form.get("identifier") or request.form.get("email") or "").strip()
        password = request.form.get("password", "")

        conn = get_db()
        user = conn.execute(
            "SELECT * FROM users WHERE (LOWER(email) = ? OR UPPER(staff_id) = UPPER(?)) AND is_active = 1",
            (identifier.lower(), identifier),
        ).fetchone()

        if user:
            # Check if this account belongs to admin/staff or driver
            if user["role"] in ("admin", "staff"):
                conn.close()
                flash("Admin/Staff accounts must sign in via the restricted Admin Portal.", "warning")
                return redirect(url_for("main.admin_login"))
            elif user["role"] == "driver":
                conn.close()
                flash("Driver accounts must sign in via the restricted Driver Portal.", "warning")
                return redirect(url_for("main.driver_login"))

            # Rate limiting check
            is_locked, rem_min = check_login_rate_limit(conn, user)
            if is_locked:
                conn.close()
                flash(f"Account temporarily locked due to too many failed attempts. Please try again in {rem_min} minute(s).", "danger")
                return render_template("auth/login.html", identifier_value=identifier, google_client_id=os.environ.get("GOOGLE_CLIENT_ID", ""))

            if check_password_hash(user["password_hash"], password):
                reset_login_failures(conn, user["id"])
                session["user_id"] = user["id"]
                session["role"] = user["role"]
                session["user_name"] = user["name"]
                session.permanent = bool(request.form.get("remember_me"))
                conn.close()
                flash(f"Welcome back, {user['name']}!", "success")
                next_url = request.form.get("next") or request.args.get("next")
                if next_url and next_url.startswith("/") and not next_url.startswith("//"):
                    return redirect(next_url)
                return redirect(url_for("main.customer_catalog"))
            else:
                record_login_failure(conn, user["id"])
                conn.close()
                flash("Invalid email or password.", "danger")
                return render_template("auth/login.html", identifier_value=identifier, google_client_id=os.environ.get("GOOGLE_CLIENT_ID", ""))
        else:
            conn.close()
            flash("Invalid email or password.", "danger")
            return render_template("auth/login.html", identifier_value=identifier)

    return render_template("auth/login.html")


def _sanitize_next_url(next_url):
    """Allow only safe relative application redirect targets and avoid auth redirect loops."""
    candidate = (next_url or "").strip()
    if not candidate or not candidate.startswith("/") or candidate.startswith("//") or "\\" in candidate:
        return ""
    lower_path = candidate.split("?", 1)[0].lower()
    if lower_path in ("/login", "/logout", "/register", "/auth/google", "/auth/google/login", "/auth/google/callback"):
        return ""
    return candidate


def _get_google_oauth_config():
    """Return active Google OAuth 2.0 client credentials and callback redirect URI."""
    client_id = (os.environ.get("GOOGLE_CLIENT_ID") or current_app.config.get("GOOGLE_CLIENT_ID") or "").strip()
    client_secret = (os.environ.get("GOOGLE_CLIENT_SECRET") or current_app.config.get("GOOGLE_CLIENT_SECRET") or "").strip()
    configured_redirect = (os.environ.get("GOOGLE_REDIRECT_URI") or current_app.config.get("GOOGLE_REDIRECT_URI") or "").strip()
    redirect_uri = configured_redirect or url_for("main.google_auth_callback", _external=True)
    return client_id, client_secret, redirect_uri


def _verify_google_id_token_strict(credential, expected_client_id):
    """Validate Google ID token signature, issuer, audience, expiration, and verified email claim."""
    if not expected_client_id:
        return None, ("Google OAuth Client ID is not configured on the server.", 503)
    if not HAS_GOOGLE_AUTH:
        return None, ("Google authentication service library is not installed on the server.", 500)

    try:
        transport_req = google_transport_requests.Request()
        id_info = google_id_token.verify_oauth2_token(
            credential,
            transport_req,
            audience=expected_client_id,
        )
    except ValueError as val_err:
        return None, (f"Invalid or expired Google authentication token: {str(val_err)}", 400)
    except Exception as err:
        return None, (f"Google token verification failed: {str(err)}", 400)

    if not isinstance(id_info, dict):
        return None, ("Invalid Google token payload.", 400)

    issuer = str(id_info.get("iss", "")).strip()
    if issuer not in ("accounts.google.com", "https://accounts.google.com"):
        return None, ("Invalid token issuer. Token was not issued by Google.", 400)

    aud = str(id_info.get("aud", "")).strip()
    if aud != expected_client_id:
        return None, ("Token audience does not match configured Google OAuth Client ID.", 400)

    exp = id_info.get("exp")
    if exp is not None:
        try:
            if float(exp) < time.time():
                return None, ("Google authentication token has expired. Please sign in again.", 400)
        except (TypeError, ValueError):
            return None, ("Malformed expiration claim in Google token.", 400)

    email = (id_info.get("email") or "").strip().lower()
    if not email:
        return None, ("Verified Google token does not contain an email address.", 400)

    if id_info.get("email_verified") is not True:
        return None, ("Your Google account email has not been verified by Google. Unverified emails cannot be linked.", 400)

    google_sub = str(id_info.get("sub", "")).strip()
    if not google_sub:
        return None, ("Google token is missing the unique subject identifier.", 400)

    return id_info, None


def _authenticate_or_create_google_customer(id_info, next_url="", is_ajax=False):
    """Safely authenticate existing customer or create a new customer from verified Google claims."""
    email = (id_info.get("email") or "").strip().lower()
    google_sub = str(id_info.get("sub", "")).strip()
    full_name = (id_info.get("name") or id_info.get("given_name") or email.split("@")[0]).strip()
    profile_pic = (id_info.get("picture") or "").strip()

    def _error_response(msg, status=400, redirect_endpoint="main.login", category="danger"):
        if is_ajax:
            payload = {"success": False, "error": msg}
            if redirect_endpoint != "main.login":
                payload["redirect"] = url_for(redirect_endpoint)
            return jsonify(payload), status
        flash(msg, category)
        safe_next = _sanitize_next_url(next_url)
        if redirect_endpoint == "main.login" and safe_next:
            return redirect(url_for(redirect_endpoint, next=safe_next))
        return redirect(url_for(redirect_endpoint))

    conn = get_db()
    # Look up by verified Google provider ID first, then by verified email
    user = conn.execute("SELECT * FROM users WHERE google_id = ?", (google_sub,)).fetchone()
    if not user:
        user = conn.execute("SELECT * FROM users WHERE LOWER(email) = ?", (email,)).fetchone()

    is_new_customer = False
    if user:
        # Strict Role Protection: Google OAuth never grants Admin/Staff/Driver access
        if user["role"] in ("admin", "staff"):
            conn.close()
            return _error_response(
                "Admin and staff accounts must sign in using credentials via the restricted Admin Portal.",
                status=403,
                redirect_endpoint="main.admin_login",
                category="warning",
            )
        if user["role"] == "driver":
            conn.close()
            return _error_response(
                "Driver accounts must sign in using credentials via the restricted Driver Portal.",
                status=403,
                redirect_endpoint="main.driver_login",
                category="warning",
            )
        if user["role"] != "customer":
            conn.close()
            return _error_response("Google Sign-In is only permitted for customer accounts.", status=403)

        if not user["is_active"]:
            conn.close()
            return _error_response("Your customer account is currently inactive. Please contact support.", status=403)

        # Prevent overwriting another Google identity linked to this email
        existing_gid = (user["google_id"] or "").strip()
        if existing_gid and existing_gid != google_sub:
            conn.close()
            return _error_response(
                "This email address is already linked to a different Google account.",
                status=403,
            )

        is_locked, rem_min = check_login_rate_limit(conn, user)
        if is_locked:
            conn.close()
            return _error_response(
                f"Account temporarily locked due to too many failed attempts. Please try again in {rem_min} minute(s).",
                status=429,
            )

        reset_login_failures(conn, user["id"])
        conn.execute(
            """
            UPDATE users
            SET google_id = COALESCE(NULLIF(?, ''), google_id),
                avatar_url = CASE WHEN ? != '' THEN ? ELSE avatar_url END,
                is_verified = 1
            WHERE id = ?
            """,
            (google_sub, profile_pic, profile_pic, user["id"]),
        )
        conn.commit()
        user_id = user["id"]
        user_name = user["name"]
        conn.close()
    else:
        is_new_customer = True
        pwd_hash = generate_password_hash(secrets.token_urlsafe(32))
        try:
            cur = conn.cursor()
            cur.execute(
                """
                INSERT INTO users (name, email, phone, address, password_hash, role, is_active, is_verified, google_id, avatar_url, auth_provider)
                VALUES (?, ?, '', '', ?, 'customer', 1, 1, ?, ?, 'google')
                """,
                (full_name, email, pwd_hash, google_sub, profile_pic),
            )
            user_id = cur.lastrowid
            user_name = full_name
            create_notification(
                conn,
                user_id,
                "Welcome to RML Construction Supply!",
                "Your customer account was successfully created via Google Sign-In. You can now browse our catalog, place orders, and track site deliveries.",
                "account",
            )
            conn.commit()
            conn.close()
        except DB_INTEGRITY_ERRORS:
            # Handle race condition cleanly without duplicate creation
            existing = conn.execute(
                "SELECT id, name, role, is_active FROM users WHERE google_id = ? OR LOWER(email) = ?",
                (google_sub, email),
            ).fetchone()
            conn.close()
            if not existing or existing["role"] != "customer" or not existing["is_active"]:
                return _error_response("Unable to complete Google registration due to an account conflict.", status=409)
            is_new_customer = False
            user_id = existing["id"]
            user_name = existing["name"]

    # Preserve any guest session cart across session rotation
    guest_cart = session.get("cart")
    session.clear()
    if guest_cart:
        session["cart"] = guest_cart
    session["user_id"] = user_id
    session["role"] = "customer"
    session["user_name"] = user_name
    session.permanent = True

    safe_target = _sanitize_next_url(next_url) or url_for("main.customer_catalog")
    greeting = f"Welcome to RML Construction Supply, {user_name}!" if is_new_customer else f"Welcome back, {user_name}!"

    if is_ajax:
        return jsonify({
            "success": True,
            "message": greeting,
            "redirect_url": safe_target,
            "user": {
                "id": user_id,
                "name": user_name,
                "email": email,
                "role": "customer",
            },
        })

    flash(greeting, "success")
    return redirect(safe_target)


@main_bp.route("/auth/google/login")
def google_auth_login():
    """Initiate standard OAuth 2.0 Authorization Code flow with Google."""
    next_url = _sanitize_next_url(request.args.get("next", ""))
    role = session.get("role")
    if role == "customer":
        return redirect(next_url or url_for("main.customer_catalog"))
    if role in ("admin", "staff"):
        return redirect(url_for("main.admin_dashboard"))
    if role == "driver":
        return redirect(url_for("main.driver_dashboard"))

    client_id, client_secret, redirect_uri = _get_google_oauth_config()
    if not client_id or not client_secret:
        flash(
            "Google Sign-In is not configured on this server yet (missing GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET). "
            "Please configure OAuth credentials in .env or sign in with your email and password.",
            "warning",
        )
        return redirect(url_for("main.login", next=next_url) if next_url else url_for("main.login"))

    state = secrets.token_urlsafe(32)
    session["google_oauth_state"] = state
    session["google_oauth_next"] = next_url
    session["google_oauth_redirect_uri"] = redirect_uri

    params = urlencode({
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        "access_type": "online",
        "prompt": "select_account",
    })
    return redirect(f"https://accounts.google.com/o/oauth2/v2/auth?{params}")


@main_bp.route("/auth/google/callback")
def google_auth_callback():
    """Handle Google OAuth 2.0 authorization callback, validate CSRF state, exchange code, and verify ID token."""
    expected_state = session.pop("google_oauth_state", None)
    next_url = _sanitize_next_url(session.pop("google_oauth_next", ""))
    stored_redirect_uri = session.pop("google_oauth_redirect_uri", "")
    login_redirect = url_for("main.login", next=next_url) if next_url else url_for("main.login")

    oauth_error = (request.args.get("error") or "").strip()
    if oauth_error:
        if oauth_error == "access_denied":
            flash("Google authentication was cancelled. Please try again or sign in with email and password.", "info")
        else:
            err_desc = (request.args.get("error_description") or oauth_error).strip()
            flash(f"Google authentication failed: {err_desc}", "danger")
        return redirect(login_redirect)

    returned_state = (request.args.get("state") or "").strip()
    if not expected_state or not returned_state or not secrets.compare_digest(expected_state, returned_state):
        flash("Security validation failed (invalid or expired OAuth state). Please try signing in again.", "danger")
        return redirect(login_redirect)

    code = (request.args.get("code") or "").strip()
    if not code:
        flash("Authorization code was not returned by Google. Please try again.", "danger")
        return redirect(login_redirect)

    client_id, client_secret, default_redirect_uri = _get_google_oauth_config()
    if not client_id or not client_secret:
        flash("Google OAuth credentials are not configured on this server.", "danger")
        return redirect(login_redirect)

    redirect_uri = stored_redirect_uri or default_redirect_uri

    try:
        token_resp = http_requests.post(
            "https://oauth2.googleapis.com/token",
            data={
                "code": code,
                "client_id": client_id,
                "client_secret": client_secret,
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
            },
            timeout=12,
        )
        token_payload = token_resp.json() if token_resp.content else {}
    except Exception:
        flash("Unable to reach Google authentication servers to verify your login. Please try again.", "danger")
        return redirect(login_redirect)

    if token_resp.status_code != 200 or token_payload.get("error"):
        err_msg = token_payload.get("error_description") or token_payload.get("error") or "Token exchange failed"
        flash(f"Google Sign-In could not be completed ({err_msg}). Please try again.", "danger")
        return redirect(login_redirect)

    raw_id_token = (token_payload.get("id_token") or "").strip()
    if not raw_id_token:
        flash("Google did not return a valid ID token. Please check OAuth scopes.", "danger")
        return redirect(login_redirect)

    id_info, err = _verify_google_id_token_strict(raw_id_token, client_id)
    if err:
        err_msg, _ = err
        flash(err_msg, "danger")
        return redirect(login_redirect)

    return _authenticate_or_create_google_customer(id_info, next_url=next_url, is_ajax=False)


@main_bp.route("/auth/google", methods=["POST"])
def google_auth():
    """Verify Google OAuth 2.0 ID token submitted via Google Identity Services and sign in/register customer."""
    is_ajax = (
        request.is_json
        or request.headers.get("X-Requested-With") == "XMLHttpRequest"
        or "application/json" in request.headers.get("Accept", "")
    )

    if request.is_json:
        data = request.get_json(silent=True) or {}
        credential = (data.get("credential") or data.get("id_token") or "").strip()
        g_csrf_token_body = (data.get("g_csrf_token") or "").strip()
        next_url = _sanitize_next_url(data.get("next") or "")
    else:
        credential = (request.form.get("credential") or request.form.get("id_token") or "").strip()
        g_csrf_token_body = (request.form.get("g_csrf_token") or "").strip()
        next_url = _sanitize_next_url(request.form.get("next") or "")

    if not credential:
        msg = "Missing Google ID token credential."
        if is_ajax:
            return jsonify({"success": False, "error": msg}), 400
        flash(msg, "danger")
        return redirect(url_for("main.login", next=next_url) if next_url else url_for("main.login"))

    g_csrf_cookie = request.cookies.get("g_csrf_token")
    if g_csrf_cookie and g_csrf_token_body and g_csrf_cookie != g_csrf_token_body:
        msg = "CSRF verification failed for Google Sign-In request."
        if is_ajax:
            return jsonify({"success": False, "error": msg}), 400
        flash(msg, "danger")
        return redirect(url_for("main.login", next=next_url) if next_url else url_for("main.login"))

    google_client_id, _, _ = _get_google_oauth_config()
    id_info, err = _verify_google_id_token_strict(credential, google_client_id)
    if err:
        err_msg, status_code = err
        if is_ajax:
            return jsonify({"success": False, "error": err_msg}), status_code
        flash(err_msg, "danger")
        return redirect(url_for("main.login", next=next_url) if next_url else url_for("main.login"))

    return _authenticate_or_create_google_customer(
        id_info,
        next_url=next_url or _sanitize_next_url(request.args.get("next", "")),
        is_ajax=is_ajax,
    )


@main_bp.route("/register", methods=["GET", "POST"])
def register():
    if session.get("role") == "customer":
        return redirect(url_for("main.customer_catalog"))

    if request.method == "POST":
        name = request.form.get("name", "").strip()
        email = request.form.get("email", "").strip().lower()
        phone = request.form.get("phone", "").strip()
        address = request.form.get("address", "").strip()
        password = request.form.get("password", "")
        confirm_password = request.form.get("confirm_password", "")

        if not name or not email or not phone or not address or not password:
            flash("All fields are required. Please fill in all fields.", "warning")
            return render_template("auth/register.html")

        if not validate_email_format(email):
            flash("Please enter a valid email address.", "warning")
            return render_template("auth/register.html")

        is_phone_valid, clean_phone = validate_ph_phone(phone)
        if not is_phone_valid:
            flash("Please enter a valid Philippine mobile number (e.g., 09171234567 or +639171234567).", "warning")
            return render_template("auth/register.html")

        if password != confirm_password:
            flash("Passwords do not match. Please verify your password confirmation.", "danger")
            return render_template("auth/register.html")

        is_valid_pwd, pwd_err = validate_password_strength(password)
        if not is_valid_pwd:
            flash(pwd_err, "danger")
            return render_template("auth/register.html")

        conn = get_db()
        existing = conn.execute("SELECT id FROM users WHERE LOWER(email) = ?", (email,)).fetchone()
        if existing:
            conn.close()
            flash("An account with that email already exists. Please sign in.", "warning")
            return redirect(url_for("main.login"))

        conn.execute(
            """
            INSERT INTO users (name, email, phone, address, password_hash, role, is_active, is_verified)
            VALUES (?, ?, ?, ?, ?, 'customer', 1, 1)
            """,
            (name, email, clean_phone, address, generate_password_hash(password)),
        )
        conn.commit()
        conn.close()

        flash("Account created successfully! You can now sign in.", "success")
        return redirect(url_for("main.login"))

    return render_template("auth/register.html")


@main_bp.route("/logout")
def logout():
    session.clear()
    flash("You have been signed out from the Customer Portal.", "info")
    return redirect(url_for("main.login"))


@main_bp.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        if not email or not validate_email_format(email):
            flash("Please enter a valid email address.", "warning")
            return render_template("auth/forgot_password.html")

        conn = get_db()
        user = conn.execute("SELECT * FROM users WHERE LOWER(email) = ? AND role = 'customer'", (email,)).fetchone()
        if user:
            token = secrets.token_urlsafe(32)
            expires_at = (now_manila() + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
            conn.execute(
                "UPDATE users SET reset_token = ?, reset_token_expires_at = ? WHERE id = ?",
                (token, expires_at, user["id"]),
            )
            conn.commit()
            conn.close()

            if current_app.debug or current_app.config.get("TESTING"):
                reset_url = url_for("main.reset_password", token=token, _external=True)
                current_app.logger.debug("Password reset URL generated for %s: %s", email, reset_url)
            flash("If an account exists with that email address, password reset instructions have been generated.", "info")
            return redirect(url_for("main.login"))
        else:
            conn.close()
            flash("If an account exists with that email address, password reset instructions have been generated.", "info")
            return redirect(url_for("main.login"))

    return render_template("auth/forgot_password.html")


@main_bp.route("/reset-password/<token>", methods=["GET", "POST"])
def reset_password(token):
    conn = get_db()
    now_str = now_manila().strftime("%Y-%m-%d %H:%M:%S")
    user = conn.execute(
        "SELECT * FROM users WHERE reset_token = ? AND reset_token_expires_at > ?",
        (token, now_str),
    ).fetchone()

    if not user:
        conn.close()
        flash("Invalid or expired password reset link. Please submit a new request.", "danger")
        return redirect(url_for("main.forgot_password"))

    if request.method == "POST":
        password = request.form.get("password", "")
        confirm_password = request.form.get("confirm_password", "")

        if not password or password != confirm_password:
            flash("Passwords do not match.", "danger")
            email_val = user["email"]
            conn.close()
            return render_template("auth/reset_password.html", token=token, user_email=email_val)

        is_valid_pwd, pwd_err = validate_password_strength(password)
        if not is_valid_pwd:
            flash(pwd_err, "danger")
            email_val = user["email"]
            conn.close()
            return render_template("auth/reset_password.html", token=token, user_email=email_val)

        conn.execute(
            "UPDATE users SET password_hash = ?, reset_token = NULL, reset_token_expires_at = NULL, failed_login_attempts = 0, locked_until = NULL WHERE id = ?",
            (generate_password_hash(password), user["id"]),
        )
        conn.commit()
        conn.close()

        flash("Your password has been reset successfully! You can now sign in with your new password.", "success")
        return redirect(url_for("main.login"))

    email_val = user["email"]
    conn.close()
    return render_template("auth/reset_password.html", token=token, user_email=email_val)


@main_bp.route("/customer")
@main_bp.route("/customer/")
def customer_portal_entry():
    if session.get("role") == "customer":
        return redirect(url_for("main.customer_catalog"))
    return redirect(url_for("main.login"))


@main_bp.route("/admin")
@main_bp.route("/admin/")
def admin_portal_entry():
    if session.get("role") in ("admin", "staff"):
        return redirect(url_for("main.admin_dashboard"))
    return redirect(url_for("main.admin_login"))


@main_bp.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    if session.get("role") in ("admin", "staff"):
        return redirect(url_for("main.admin_dashboard"))

    if request.method == "POST":
        identifier = request.form.get("identifier", "").strip()
        password = request.form.get("password", "")

        conn = get_db()
        user = conn.execute(
            "SELECT * FROM users WHERE LOWER(email) = ? OR UPPER(staff_id) = UPPER(?)",
            (identifier.lower(), identifier),
        ).fetchone()

        if user:
            if user["role"] not in ("admin", "staff"):
                conn.close()
                flash("Access denied. Authorized administrative personnel only.", "danger")
                return render_template("auth/admin_login.html", identifier_value=identifier)

            if not user["is_active"]:
                conn.close()
                flash("This administrator/staff account is currently inactive. Please contact system administration.", "danger")
                return render_template("auth/admin_login.html", identifier_value=identifier)

            is_locked, rem_min = check_login_rate_limit(conn, user)
            if is_locked:
                conn.close()
                flash(f"Account locked due to multiple failed login attempts. Try again in {rem_min} minute(s).", "danger")
                return render_template("auth/admin_login.html", identifier_value=identifier)

            if check_password_hash(user["password_hash"], password):
                reset_login_failures(conn, user["id"])
                session["user_id"] = user["id"]
                session["role"] = user["role"]
                session["user_name"] = user["name"]
                conn.close()
                flash(f"Welcome, {user['name']}! (Admin Console)", "success")
                return redirect(url_for("main.admin_dashboard"))
            else:
                record_login_failure(conn, user["id"])
                conn.close()
                flash("Invalid administrator credentials.", "danger")
                return render_template("auth/admin_login.html", identifier_value=identifier)
        else:
            conn.close()
            flash("Invalid administrator credentials.", "danger")
            return render_template("auth/admin_login.html", identifier_value=identifier)

    return render_template("auth/admin_login.html")


@main_bp.route("/admin/logout")
def admin_logout():
    session.clear()
    flash("Administrator session closed.", "info")
    return redirect(url_for("main.admin_login"))


@main_bp.route("/driver")
@main_bp.route("/driver/")
def driver_portal_entry():
    if session.get("role") == "driver":
        return redirect(url_for("main.driver_dashboard"))
    return redirect(url_for("main.driver_login"))


@main_bp.route("/driver/login", methods=["GET", "POST"])
def driver_login():
    if session.get("role") == "driver":
        return redirect(url_for("main.driver_dashboard"))

    if request.method == "POST":
        identifier = request.form.get("identifier", "").strip()
        password = request.form.get("password", "")

        conn = get_db()
        user = conn.execute(
            "SELECT * FROM users WHERE LOWER(email) = ? OR UPPER(staff_id) = UPPER(?)",
            (identifier.lower(), identifier),
        ).fetchone()

        if user:
            if user["role"] != "driver":
                conn.close()
                flash("Access denied. Authorized delivery drivers only.", "danger")
                return render_template("auth/driver_login.html", identifier_value=identifier)

            if not user["is_active"]:
                conn.close()
                flash("This driver account is currently inactive. Please contact depot administration.", "danger")
                return render_template("auth/driver_login.html", identifier_value=identifier)

            is_locked, rem_min = check_login_rate_limit(conn, user)
            if is_locked:
                conn.close()
                flash(f"Account locked due to multiple failed attempts. Try again in {rem_min} minute(s).", "danger")
                return render_template("auth/driver_login.html", identifier_value=identifier)

            if check_password_hash(user["password_hash"], password):
                reset_login_failures(conn, user["id"])
                session["user_id"] = user["id"]
                session["role"] = user["role"]
                session["user_name"] = user["name"]
                conn.close()
                flash(f"Signed in as Delivery Driver: {user['name']}", "success")
                return redirect(url_for("main.driver_dashboard"))
            else:
                record_login_failure(conn, user["id"])
                conn.close()
                flash("Invalid driver credentials.", "danger")
                return render_template("auth/driver_login.html", identifier_value=identifier)
        else:
            conn.close()
            flash("Invalid driver credentials.", "danger")
            return render_template("auth/driver_login.html", identifier_value=identifier)

    return render_template("auth/driver_login.html")


@main_bp.route("/driver/logout")
def driver_logout():
    session.clear()
    flash("Driver session closed.", "info")
    return redirect(url_for("main.driver_login"))


@verify_bp.route("/customer/verification/step1", methods=["GET", "POST"])
@verify_bp.route("/customer/verification/step2", methods=["GET", "POST"])
@verify_bp.route("/customer/verification/step3", methods=["GET", "POST"])
@customer_required
def redirect_old_steps():
    return redirect(url_for("verify.wizard"))


@verify_bp.route("/customer/verification", methods=["GET", "POST"])
@customer_required
def wizard():

    user_id = session.get("user_id")
    conn = get_db()
    customer = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()

    current_step = session.get("verify_step", 1)
    if current_step not in (1, 2, 3):
        current_step = 1

    if request.method == "POST":
        nav = request.form.get("nav", "")

        # Handle Back navigation without changing URL
        if nav == "back_to_1":
            session["verify_step"] = 1
            conn.close()
            return redirect(url_for("verify.wizard"))
        if nav == "back_to_2":
            if session.get("verify_step1") and customer["face_descriptor"]:
                session["verify_step"] = 2
            else:
                session["verify_step"] = 1
            conn.close()
            return redirect(url_for("verify.wizard"))

        # Handle Step 1 Submission: Facial Recognition + ID OCR only
        if current_step == 1 or request.form.get("wizard_step") == "1":
            step1_sess = session.get("verify_step1") or {}
            id_type = (request.form.get("id_type") or step1_sess.get("id_type") or customer["id_type"] or "").strip()
            id_number = (request.form.get("id_number") or step1_sess.get("id_number") or customer["id_number"] or "").strip()
            id_ocr_name = (request.form.get("id_ocr_name") or step1_sess.get("id_ocr_name") or customer["id_ocr_name"] or "").strip()
            id_ocr_text = (request.form.get("id_ocr_text") or step1_sess.get("id_ocr_text") or customer["id_ocr_text"] or "").strip()
            ocr_address = (request.form.get("ocr_address") or step1_sess.get("ocr_address") or "").strip()

            # 1. Enforce Face Scan
            if not customer["face_descriptor"]:
                conn.close()
                session["verify_step"] = 1
                flash("Facial scan is required. Please capture and enroll your Face ID first.", "warning")
                return redirect(url_for("verify.wizard"))

            # 2. Enforce ID OCR Scan (must have actual OCR text extracted from ID image)
            if not id_type:
                conn.close()
                session["verify_step"] = 1
                flash("Please select a valid ID Type.", "warning")
                return redirect(url_for("verify.wizard"))

            if not id_ocr_text or len(id_ocr_text) < 10:
                conn.close()
                session["verify_step"] = 1
                flash("Government ID OCR scan is required. Please upload your ID photo and click 'Scan ID with OCR'.", "warning")
                return redirect(url_for("verify.wizard"))

            session["verify_step1"] = {
                "id_type": id_type,
                "id_number": id_number[:40],
                "id_ocr_name": id_ocr_name[:60],
                "ocr_address": ocr_address[:120],
                "ocr_verified": True,
            }
            conn.execute(
                "UPDATE users SET id_type = ?, id_number = ?, id_ocr_name = ?, id_ocr_text = ? WHERE id = ?",
                (id_type, id_number, id_ocr_name, id_ocr_text, user_id),
            )
            conn.commit()
            conn.close()
            session["verify_step"] = 2
            return redirect(url_for("verify.wizard"))

        # Handle Step 2 Submission: Basic Information (uses existing provided ID automatically)
        if current_step == 2 and request.form.get("wizard_step") == "2":
            first_name = request.form.get("first_name", "").strip()
            middle_name = request.form.get("middle_name", "").strip()
            last_name = request.form.get("last_name", "").strip()
            email = request.form.get("email", "").strip().lower()
            phone = request.form.get("phone", "").strip()
            birthdate = request.form.get("birthdate", "").strip()
            gender = request.form.get("gender", "").strip()
            address = request.form.get("address", "").strip()

            step1_sess = session.get("verify_step1") or {}
            provided_id_number = (step1_sess.get("id_number") or customer["id_number"] or f"CUST-{user_id:04d}").strip()

            full_name = " ".join(p for p in (first_name, middle_name, last_name) if p).strip()
            step2_draft = {
                "first_name": first_name,
                "middle_name": middle_name,
                "last_name": last_name,
                "name": full_name,
                "email": email,
                "phone": phone,
                "birthdate": birthdate,
                "gender": gender,
                "address": address,
            }

            personal_name_re = re.compile(r"^[A-Za-z\u00C0-\u024F\s.'-]+$")
            for val, label, required in (
                (first_name, "First Name", True),
                (middle_name, "Middle Name", False),
                (last_name, "Last Name", True),
            ):
                if required and (not val or len(val) < 2):
                    conn.close()
                    flash(f"{label} must be at least 2 characters.", "warning")
                    return render_template("customer/verify_step2.html", customer=customer, step1_data=step1_sess, step2_data=step2_draft)
                if val and (len(val) > 40 or not personal_name_re.match(val)):
                    conn.close()
                    flash(f"{label} must only contain letters, spaces, hyphens, or apostrophes (max 40 characters).", "warning")
                    return render_template("customer/verify_step2.html", customer=customer, step1_data=step1_sess, step2_data=step2_draft)

            if not email or len(email) > 100 or not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
                conn.close()
                flash("Please enter a valid email address (max 100 characters).", "danger")
                return render_template("customer/verify_step2.html", customer=customer, step1_data=step1_sess, step2_data=step2_draft)

            is_phone_ok, clean_phone = _validate_ph_phone(phone)
            if not is_phone_ok:
                conn.close()
                flash("Please enter a valid Philippine mobile number (e.g. 09171234567).", "danger")
                return render_template("customer/verify_step2.html", customer=customer, step1_data=step1_sess, step2_data=step2_draft)

            if not birthdate or not re.match(r"^\d{4}-\d{2}-\d{2}$", birthdate):
                conn.close()
                flash("Please enter a valid birthday.", "warning")
                return render_template("customer/verify_step2.html", customer=customer, step1_data=step1_sess, step2_data=step2_draft)

            try:
                dob = datetime.strptime(birthdate, "%Y-%m-%d").date()
                today_d = datetime.now().date()
                age = today_d.year - dob.year - ((today_d.month, today_d.day) < (dob.month, dob.day))
                if dob > today_d or age < 13 or age > 120:
                    conn.close()
                    flash("Please enter a valid birthday (must be at least 13 years old).", "warning")
                    return render_template("customer/verify_step2.html", customer=customer, step1_data=step1_sess, step2_data=step2_draft)
            except ValueError:
                conn.close()
                flash("Please enter a valid birthday.", "warning")
                return render_template("customer/verify_step2.html", customer=customer, step1_data=step1_sess, step2_data=step2_draft)

            if gender not in ("Male", "Female", "Prefer not to say"):
                conn.close()
                flash("Please select a valid gender option.", "warning")
                return render_template("customer/verify_step2.html", customer=customer, step1_data=step1_sess, step2_data=step2_draft)

            if not address or len(address) < 10 or len(address) > 200:
                conn.close()
                flash("Delivery address must be between 10 and 200 characters.", "warning")
                return render_template("customer/verify_step2.html", customer=customer, step1_data=step1_sess, step2_data=step2_draft)

            dup = conn.execute(
                "SELECT id FROM users WHERE LOWER(email) = ? AND id != ?",
                (email, user_id),
            ).fetchone()
            if dup:
                conn.close()
                flash("That email address is already used by another account.", "danger")
                return render_template("customer/verify_step2.html", customer=customer, step1_data=step1_sess, step2_data=step2_draft)

            session["verify_step2"] = {
                "first_name": first_name,
                "middle_name": middle_name,
                "last_name": last_name,
                "name": full_name,
                "id_number": provided_id_number,
                "email": email,
                "phone": clean_phone,
                "birthdate": birthdate,
                "gender": gender,
                "address": address,
            }
            conn.close()
            session["verify_step"] = 3
            return redirect(url_for("verify.wizard"))

        # Handle Step 3 Submission: Confirm 1 & 2
        if current_step == 3 and request.form.get("wizard_step") == "3":
            step1_data = session.get("verify_step1")
            step2_data = session.get("verify_step2")

            if not customer["face_descriptor"] or not step1_data or not step2_data:
                conn.close()
                session["verify_step"] = 1
                flash("Verification session incomplete. Please complete Step 1 and Step 2.", "warning")
                return redirect(url_for("verify.wizard"))

            conn.execute(
                """
                UPDATE users
                SET first_name = ?, middle_name = ?, last_name = ?,
                    name = ?, email = ?, phone = ?, birthdate = ?, gender = ?, address = ?,
                    id_type = ?, id_number = ?, id_ocr_name = ?, id_ocr_text = ?,
                    id_verified = 1, id_verified_at = datetime('now', 'localtime')
                WHERE id = ?
                """,
                (
                    step2_data.get("first_name", ""),
                    step2_data.get("middle_name", ""),
                    step2_data.get("last_name", ""),
                    step2_data["name"],
                    step2_data["email"],
                    step2_data["phone"],
                    step2_data.get("birthdate", ""),
                    step2_data.get("gender", ""),
                    step2_data["address"],
                    step1_data["id_type"],
                    step2_data.get("id_number") or step1_data.get("id_number", ""),
                    step1_data.get("id_ocr_name", ""),
                    step1_data.get("id_ocr_text") or customer["id_ocr_text"] or "",
                    user_id,
                ),
            )
            conn.commit()
            conn.close()

            session["user_name"] = step2_data["name"]
            session["user_email"] = step2_data["email"]
            session.pop("verify_step", None)
            session.pop("verify_step1", None)
            session.pop("verify_step2", None)

            flash("Verification and basic information confirmed and saved!", "success")
            return redirect(url_for("main.customer_settings"))

    # Server-side guard on GET: enforce prerequisites before rendering Step 2 or Step 3
    if current_step == 3 and (not customer["face_descriptor"] or not session.get("verify_step1") or not session.get("verify_step2")):
        current_step = 2 if (customer["face_descriptor"] and session.get("verify_step1")) else 1
        session["verify_step"] = current_step

    if current_step == 2 and (not customer["face_descriptor"] or not session.get("verify_step1")):
        current_step = 1
        session["verify_step"] = 1

    conn.close()
    if current_step == 2:
        return render_template(
            "customer/verify_step2.html",
            customer=customer,
            step1_data=session.get("verify_step1", {}),
            step2_data=session.get("verify_step2", {}),
        )
    if current_step == 3:
        return render_template(
            "customer/verify_step3.html",
            customer=customer,
            step1_data=session.get("verify_step1", {}),
            step2_data=session.get("verify_step2", {}),
        )
    return render_template("customer/verify_step1.html", customer=customer)


@verify_bp.route("/api/customer/face/enroll", methods=["POST"])
@customer_required
def api_face_enroll():
    data = request.get_json(silent=True) or {}
    descriptor = data.get("descriptor")
    if not isinstance(descriptor, list) or len(descriptor) != 128:
        return jsonify({"ok": False, "error": "Invalid 128-d face descriptor."}), 400
    try:
        clean_desc = [float(x) for x in descriptor]
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "Descriptor must be numeric."}), 400

    user_id = session.get("user_id")
    conn = get_db()
    conn.execute(
        "UPDATE users SET face_descriptor = ?, face_enrolled_at = datetime('now', 'localtime') WHERE id = ?",
        (json.dumps(clean_desc), user_id),
    )
    conn.commit()
    conn.close()
    return jsonify({"ok": True, "message": "Face ID enrolled successfully!"})


@verify_bp.route("/api/customer/face/remove", methods=["POST"])
@customer_required
def api_face_remove():
    user_id = session.get("user_id")
    conn = get_db()
    conn.execute(
        "UPDATE users SET face_descriptor = NULL, face_enrolled_at = NULL WHERE id = ?",
        (user_id,),
    )
    conn.commit()
    conn.close()
    session["verify_step"] = 1
    return jsonify({"ok": True, "message": "Face ID removed."})


@verify_bp.route("/api/customer/id-ocr/save", methods=["POST"])
@customer_required
def api_id_ocr_save():
    user_id = session.get("user_id")
    data = request.get_json(silent=True) or {}
    id_type = (data.get("id_type") or "").strip()
    id_number = (data.get("id_number") or "").strip()[:40]
    id_ocr_name = (data.get("id_ocr_name") or "").strip()[:60]
    id_ocr_text = (data.get("id_ocr_text") or "").strip()
    ocr_address = (data.get("ocr_address") or "").strip()[:200]

    if not id_type:
        return jsonify({"ok": False, "error": "Please select a valid ID Type."}), 400
    if len(id_ocr_text) < 10:
        return jsonify({"ok": False, "error": "Could not extract enough text from the ID image."}), 400

    conn = get_db()
    conn.execute(
        "UPDATE users SET id_type = ?, id_number = ?, id_ocr_name = ?, id_ocr_text = ? WHERE id = ?",
        (id_type, id_number, id_ocr_name, id_ocr_text, user_id),
    )
    conn.commit()
    conn.close()

    session["verify_step1"] = {
        "id_type": id_type,
        "id_number": id_number[:40],
        "id_ocr_name": id_ocr_name[:60],
        "ocr_address": ocr_address[:120],
        "ocr_verified": True,
    }
    return jsonify({"ok": True})


@verify_bp.route("/api/auth/face-login", methods=["POST"])
def api_face_login():
    data = request.get_json(silent=True) or {}
    descriptor = data.get("descriptor")
    email_hint = (data.get("email") or "").strip().lower()

    if not isinstance(descriptor, list) or len(descriptor) != 128:
        return jsonify({"ok": False, "error": "Invalid face descriptor."}), 400
    try:
        probe = [float(x) for x in descriptor]
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "Invalid face descriptor format."}), 400

    # Session-level rate limit for unhinted biometric scans to block brute-force probing
    now_dt = now_manila()
    sess_lock_raw = session.get("face_locked_until")
    if sess_lock_raw and not email_hint:
        try:
            sess_lock_dt = datetime.strptime(str(sess_lock_raw)[:19], "%Y-%m-%d %H:%M:%S")
            if sess_lock_dt > now_dt:
                rem_sec = max(1, int((sess_lock_dt - now_dt).total_seconds()))
                rem_min = max(1, math.ceil(rem_sec / 60.0))
                return jsonify({
                    "ok": False,
                    "error": f"Too many failed biometric attempts. Please try again in {rem_min} minute(s) or sign in with your password.",
                }), 429
            session.pop("face_locked_until", None)
            session.pop("face_failed_attempts", None)
        except ValueError:
            session.pop("face_locked_until", None)

    conn = get_db()
    hinted_user = None
    if email_hint:
        hinted_user = conn.execute(
            "SELECT * FROM users WHERE role = 'customer' AND is_active = 1 AND LOWER(email) = ?",
            (email_hint,),
        ).fetchone()
        if hinted_user:
            is_locked, rem_min = check_login_rate_limit(conn, hinted_user)
            if is_locked:
                conn.close()
                return jsonify({
                    "ok": False,
                    "error": f"Account temporarily locked due to too many failed attempts. Please try again in {rem_min} minute(s).",
                }), 429
        if not hinted_user or not hinted_user["face_descriptor"] or not str(hinted_user["face_descriptor"]).strip():
            conn.close()
            return jsonify({
                "ok": False,
                "error": "No enrolled Face ID found for this email address. Please enroll Face ID in Customer Verification first.",
            }), 401
        candidates = [hinted_user]
    else:
        candidates = conn.execute(
            "SELECT * FROM users WHERE role = 'customer' AND is_active = 1 AND face_descriptor IS NOT NULL AND TRIM(face_descriptor) != ''"
        ).fetchall()
        if not candidates:
            conn.close()
            return jsonify({
                "ok": False,
                "error": "No enrolled Face ID records found. Please enroll Face ID in Customer Verification first.",
            }), 401

    best_user = None
    best_dist = 999.0
    for u in candidates:
        try:
            raw_desc = u["face_descriptor"]
            stored = raw_desc if isinstance(raw_desc, list) else json.loads(raw_desc)
            if not isinstance(stored, list) or len(stored) != 128:
                continue
            dist = math.sqrt(sum((float(a) - float(b)) ** 2 for a, b in zip(probe, stored)))
            if math.isfinite(dist) and dist < best_dist:
                best_dist = dist
                best_user = u
        except Exception:
            continue

    if best_user and best_dist <= 0.52:
        is_locked, rem_min = check_login_rate_limit(conn, best_user)
        if is_locked:
            conn.close()
            return jsonify({
                "ok": False,
                "error": f"Account temporarily locked due to too many failed attempts. Please try again in {rem_min} minute(s).",
            }), 429
        reset_login_failures(conn, best_user["id"])
        session.pop("face_failed_attempts", None)
        session.pop("face_locked_until", None)
        session["user_id"] = best_user["id"]
        session["role"] = best_user["role"]
        session["user_role"] = best_user["role"]
        session["user_name"] = best_user["name"]
        session["user_email"] = best_user["email"]
        conn.close()
        return jsonify({
            "ok": True,
            "name": best_user["name"],
            "distance": round(best_dist, 4),
            "redirect": url_for("main.customer_catalog"),
        })

    if hinted_user:
        record_login_failure(conn, hinted_user["id"])
    else:
        fails = int(session.get("face_failed_attempts", 0) or 0) + 1
        if fails >= 5:
            session["face_locked_until"] = (now_manila() + timedelta(minutes=15)).strftime("%Y-%m-%d %H:%M:%S")
            session["face_failed_attempts"] = 0
        else:
            session["face_failed_attempts"] = fails

    conn.close()
    return jsonify({
        "ok": False,
        "error": "Face did not match an enrolled customer profile. Please ensure good lighting, look directly at the camera, or sign in with your password.",
    }), 401

