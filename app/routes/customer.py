from datetime import datetime
import io
import random
import re
import uuid
from flask import flash, jsonify, redirect, render_template, request, send_file, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

from app.models import (
    get_db,
    create_notification,
    sync_customer_notifications,
    deduct_order_inventory,
    restore_order_inventory,
)
from app.routes import main_bp
from app.services import (
    VEHICLE_CATEGORY_LABELS,
    check_slot_and_resource_conflict,
    expire_stale_reservations,
    find_and_reserve_delivery_slot,
    get_customer_cart_details,
)
from app.services.scheduling_service import acquire_scheduling_lock
from app.utils import (
    clean_order_code,
    extract_first_name,
    format_notification_time,
    get_notification_date_group,
    login_required,
    validate_password_strength,
    validate_ph_phone,
)


@main_bp.route("/customer/dashboard")
@login_required("customer")
def customer_dashboard():
    user_id = session.get("user_id")
    conn = get_db()
    expire_stale_reservations(conn)
    sync_customer_notifications(conn, user_id)
    customer = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()

    orders = conn.execute(
        """
        SELECT o.*,
               (SELECT COUNT(*) FROM order_items oi WHERE oi.order_id = o.id) AS item_count
        FROM orders o
        WHERE o.customer_id = ?
        ORDER BY o.created_at DESC
        """,
        (user_id,),
    ).fetchall()

    total_orders_count = len(orders)
    pending_orders_count = sum(1 for o in orders if o["order_status"] in ("pending", "pending_scheduling", "for_scheduling", "awaiting_confirmation"))
    processing_orders_count = sum(1 for o in orders if o["order_status"] in ("scheduled", "schedule_confirmed", "pending_payment", "pending_payment_verification", "payment_verified", "approved", "preparing"))
    active_deliveries_count = sum(1 for o in orders if o["order_status"] in ("ready_for_dispatch", "out_for_delivery", "in_transit") or (o["assigned_date"] and o["order_status"] not in ("delivered", "cancelled", "rejected")))
    awaiting_orders = [o for o in orders if o["order_status"] == "awaiting_confirmation"]
    awaiting_count = len(awaiting_orders)
    completed_orders_count = sum(1 for o in orders if o["order_status"] == "delivered")
    recent_orders = orders[:5]

    recent_updates = conn.execute(
        """
        SELECT n.*, o.order_code
        FROM notifications n
        LEFT JOIN orders o ON o.id = n.order_id
        WHERE n.user_id = ?
        ORDER BY n.created_at DESC
        LIMIT 6
        """,
        (user_id,),
    ).fetchall()

    unread_count = conn.execute(
        "SELECT COUNT(*) FROM notifications WHERE user_id = ? AND is_read = 0",
        (user_id,),
    ).fetchone()[0]

    customer_first_name = extract_first_name(
        customer["name"] if customer else session.get("user_name")
    )

    conn.close()
    return render_template(
        "customer/dashboard.html",
        customer=customer,
        customer_first_name=customer_first_name,
        total_orders_count=total_orders_count,
        pending_orders_count=pending_orders_count,
        processing_orders_count=processing_orders_count,
        active_deliveries_count=active_deliveries_count,
        awaiting_count=awaiting_count,
        awaiting_orders=awaiting_orders,
        completed_orders_count=completed_orders_count,
        recent_orders=recent_orders,
        recent_updates=recent_updates,
        unread_count=unread_count,
    )


@main_bp.route("/customer/settings", methods=["GET", "POST"], endpoint="customer_settings")
@main_bp.route("/customer/profile", methods=["GET", "POST"], endpoint="customer_profile")
@login_required("customer")
def customer_settings():
    user_id = session.get("user_id")
    conn = get_db()
    customer = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()

    if request.method == "POST":
        action = request.form.get("action")
        if action in ("update_profile", "update_info", "update_settings"):
            name = request.form.get("name", "").strip()
            email = request.form.get("email", "").strip().lower()
            phone = request.form.get("phone", "").strip()
            address = request.form.get("address", "").strip()

            if not name or not email or not phone or not address:
                flash("Please fill in all personal and delivery address fields.", "warning")
            elif not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
                flash("Please enter a valid email address.", "danger")
            else:
                is_phone_valid, clean_phone = validate_ph_phone(phone)
                if not is_phone_valid:
                    flash("Please enter a valid Philippine mobile number (e.g. 09171234567 or +639171234567).", "danger")
                else:
                    existing_email = conn.execute(
                        "SELECT id FROM users WHERE LOWER(email) = ? AND id != ?",
                        (email, user_id),
                    ).fetchone()
                    if existing_email:
                        flash("This email address is already in use by another account.", "danger")
                    else:
                        conn.execute(
                            "UPDATE users SET name = ?, email = ?, phone = ?, address = ? WHERE id = ?",
                            (name, email, clean_phone, address, user_id),
                        )
                        conn.commit()
                        session["user_name"] = name
                        session["user_email"] = email
                        flash("Account profile and settings updated successfully.", "success")
                        conn.close()
                        return redirect(url_for("main.customer_settings"))

        elif action == "change_password":
            current_pwd = request.form.get("current_password", "")
            new_pwd = request.form.get("new_password", "")
            confirm_pwd = request.form.get("confirm_password", "") or request.form.get("confirm_new_password", "")

            if not current_pwd or not new_pwd:
                flash("Please fill in current and new password fields.", "warning")
            elif not check_password_hash(customer["password_hash"], current_pwd):
                flash("Current password is incorrect.", "danger")
            elif new_pwd != confirm_pwd:
                flash("New passwords do not match.", "danger")
            else:
                is_valid_pwd, pwd_err = validate_password_strength(new_pwd)
                if not is_valid_pwd:
                    flash(pwd_err, "danger")
                else:
                    conn.execute(
                        "UPDATE users SET password_hash = ? WHERE id = ?",
                        (generate_password_hash(new_pwd), user_id),
                    )
                    conn.commit()
                    flash("Password updated successfully! Please use your new password next time you sign in.", "success")
                    conn.close()
                    return redirect(url_for("main.customer_settings"))

    orders_count = conn.execute("SELECT COUNT(*) FROM orders WHERE customer_id = ?", (user_id,)).fetchone()[0]
    customer = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    conn.close()
    return render_template("customer/profile.html", customer=customer, orders_count=orders_count)


@main_bp.route("/customer/tracking")
@login_required("customer")
def customer_tracking():
    user_id = session.get("user_id")
    conn = get_db()
    expire_stale_reservations(conn)

    deliveries = conn.execute(
        """
        SELECT o.id AS order_id, o.order_code, o.order_status, o.total_amount,
               o.delivery_address, o.assigned_date, o.assigned_time_slot,
               o.created_at AS order_date,
               d.id AS delivery_id, d.delivery_code, d.delivery_status,
               d.current_lat, d.current_lng, d.last_gps_update, d.delivered_at,
               d.recipient_received_by, d.quantity_received, d.completion_time,
               t.truck_code, t.plate_number, t.capacity AS truck_capacity,
               u_drv.name AS driver_name, u_drv.phone AS driver_phone
        FROM orders o
        LEFT JOIN deliveries d ON d.order_id = o.id
        LEFT JOIN trucks t ON t.id = d.truck_id
        LEFT JOIN users u_drv ON u_drv.id = d.driver_id
        WHERE o.customer_id = ?
        ORDER BY o.created_at DESC
        """,
        (user_id,),
    ).fetchall()

    conn.close()

    active_deliveries = [
        d for d in deliveries
        if d["order_status"] not in ("cancelled", "rejected", "delivered")
        and (
            d["delivery_status"] in ("en_route", "loading", "ready_for_dispatch", "authorized", "confirmed", "proposed", "assigned")
            or d["order_status"] in ("ready_for_dispatch", "out_for_delivery", "in_transit", "scheduled", "schedule_confirmed", "pending_payment_verification", "payment_verified")
        )
    ]
    completed_deliveries = [
        d for d in deliveries
        if (d["delivery_status"] == "delivered" or d["order_status"] == "delivered")
    ]

    return render_template(
        "customer/delivery_tracking.html",
        deliveries=deliveries,
        active_deliveries=active_deliveries,
        completed_deliveries=completed_deliveries,
    )


@main_bp.route("/customer/notifications")
@login_required("customer")
def customer_notifications():
    user_id = session.get("user_id")
    conn = get_db()
    sync_customer_notifications(conn, user_id)

    filter_type = request.args.get("type", "").strip().lower()

    base_query = """
        SELECT n.*, o.order_code
        FROM notifications n
        LEFT JOIN orders o ON o.id = n.order_id
        WHERE n.user_id = ?
    """
    params = [user_id]

    if filter_type in ("order", "schedule", "payment", "delivery"):
        base_query += " AND n.notification_type = ?"
        params.append(filter_type)
    elif filter_type == "unread":
        base_query += " AND n.is_read = 0"

    base_query += " ORDER BY n.created_at DESC, n.id DESC"

    notifications_raw = conn.execute(base_query, tuple(params)).fetchall()

    all_notifs = conn.execute(
        "SELECT id, is_read, notification_type FROM notifications WHERE user_id = ?",
        (user_id,),
    ).fetchall()
    unread_count = sum(1 for n in all_notifs if not n["is_read"])
    total_count = len(all_notifs)

    conn.close()

    now = datetime.now()
    notifications = []
    grouped_notifications = {
        "Today": [],
        "Yesterday": [],
        "Earlier": [],
    }

    for row in notifications_raw:
        item = dict(row)
        item["relative_time"] = format_notification_time(item.get("created_at"), now)
        grp = get_notification_date_group(item.get("created_at"), now)
        item["date_group"] = grp
        notifications.append(item)
        if grp in grouped_notifications:
            grouped_notifications[grp].append(item)
        else:
            grouped_notifications["Earlier"].append(item)

    return render_template(
        "customer/notifications.html",
        notifications=notifications,
        grouped_notifications=grouped_notifications,
        unread_count=unread_count,
        total_count=total_count,
        active_filter=filter_type,
    )


@main_bp.route("/customer/notifications/<int:notification_id>/read", methods=["POST"])
@login_required("customer")
def customer_notification_mark_read(notification_id):
    user_id = session.get("user_id")
    conn = get_db()
    conn.execute(
        "UPDATE notifications SET is_read = 1 WHERE id = ? AND user_id = ?",
        (notification_id, user_id),
    )
    conn.commit()
    conn.close()
    flash("Notification marked as read.", "success")
    return redirect(url_for("main.customer_notifications"))


@main_bp.route("/customer/notifications/mark-all-read", methods=["POST"])
@login_required("customer")
def customer_notifications_mark_all_read():
    user_id = session.get("user_id")
    conn = get_db()
    conn.execute(
        "UPDATE notifications SET is_read = 1 WHERE user_id = ?",
        (user_id,),
    )
    conn.commit()
    conn.close()
    flash("All notifications marked as read.", "success")
    return redirect(url_for("main.customer_notifications"))


@main_bp.route("/customer/cart", methods=["GET"])
@login_required("customer")
def customer_cart():
    """Shopping Cart view: Allows reviewing and managing customer-selected products."""
    user_id = session.get("user_id")
    conn = get_db()
    cart_data = get_customer_cart_details(conn, user_id)
    conn.close()
    return render_template(
        "customer/cart.html",
        cart_items=cart_data["items"],
        subtotal=cart_data["subtotal"],
        delivery_fee=cart_data["delivery_fee"],
        vat_amount=cart_data["vat_amount"],
        total_amount=cart_data["total_amount"],
        total_items_count=cart_data["total_items_count"],
        has_out_of_stock=cart_data.get("has_out_of_stock", False),
        min_order_amount=cart_data["min_order_amount"],
        meets_min_order=cart_data["meets_min_order"],
        min_order_shortfall=cart_data["min_order_shortfall"],
        load_profile=cart_data["load_profile"],
        distance_km=cart_data["distance_km"],
        suitable_methods=cart_data["suitable_methods"],
        selected_method=cart_data["selected_method"],
        can_schedule=cart_data["can_schedule"],
        unschedulable_reason=cart_data["unschedulable_reason"],
    )


@main_bp.route("/customer/catalog")
def customer_catalog():
    if session.get("role") in ("admin", "staff"):
        return redirect(url_for("main.admin_dashboard"))
    elif session.get("role") == "driver":
        return redirect(url_for("main.driver_dashboard"))

    if not session.get("user_id") or session.get("role") != "customer":
        flash("You need to sign in to access the complete product catalog.", "warning")
        next_target = request.full_path if (request.query_string and request.query_string.strip()) else request.path
        if next_target.endswith("?"):
            next_target = next_target[:-1]
        return redirect(url_for("main.login", next=next_target))

    search = request.args.get("q", "").strip() or request.args.get("search", "").strip()
    category_id = request.args.get("category", "").strip()
    collection = request.args.get("collection", "").strip().lower()
    focus_product_id = request.args.get("product", "").strip()
    stock_filter = request.args.get("stock", "").strip()
    sort_filter = request.args.get("sort", "").strip()
    min_price = request.args.get("min_price", "").strip()
    max_price = request.args.get("max_price", "").strip()

    collection_labels = {
        "materials": "Building Materials",
        "tools": "Tools & Site Equipment",
        "roofing": "Roofing Materials",
        "electrical": "Electrical Supplies",
        "construction-tools": "Construction Tools",
        "hardware": "Hardware & Fasteners",
        "safety": "Safety Equipment",
    }

    conn = get_db()
    active_cust = conn.execute("SELECT id FROM users WHERE id = ? AND role = 'customer' AND is_active = 1", (session["user_id"],)).fetchone()
    if not active_cust:
        conn.close()
        session.clear()
        flash("Your session ended because this account is inactive or suspended.", "danger")
        return redirect(url_for("main.login"))
    categories = conn.execute(
        """
        SELECT c.*, (SELECT COUNT(*) FROM products p WHERE p.category_id = c.id AND p.is_active = 1) AS product_count
        FROM categories c
        WHERE (SELECT COUNT(*) FROM products p WHERE p.category_id = c.id AND p.is_active = 1) > 0
        ORDER BY c.name
        """
    ).fetchall()

    query = """
        SELECT p.*, c.name AS category_name
        FROM products p
        JOIN categories c ON p.category_id = c.id
        WHERE p.is_active = 1
    """
    params = []
    if search:
        query += " AND (p.name LIKE ? OR p.description LIKE ? OR c.name LIKE ?)"
        params.extend([f"%{search}%", f"%{search}%", f"%{search}%"])
    if category_id:
        query += " AND p.category_id = ?"
        params.append(category_id)
    if collection == "materials":
        query += " AND p.category_id IN (1, 2, 3, 4)"
    elif collection == "tools":
        query += " AND p.category_id IN (13, 16)"
    elif collection == "roofing":
        query += " AND p.name IN ('Corrugated GI Roofing Sheet', 'Yero', 'Plain Sheet', 'ElastoSeal', 'Vulcaseal')"
    elif collection == "electrical":
        query += " AND (p.category_id IN (5, 14) OR p.name = 'E Tape')"
    elif collection == "construction-tools":
        query += " AND p.name IN ('Cut off Blade', 'Steel Brush', 'Roller Brush', 'Wire Mesh Sand Sifter', 'Bistayan')"
    elif collection == "hardware":
        query += " AND (p.category_id IN (12, 13) OR p.name IN ('Door & Cabinet Hinge', 'Bisagra'))"
    elif collection == "safety":
        query += " AND p.name IN ('Helmet', 'Rubber Gloves')"
    if stock_filter == "instock":
        query += " AND p.stock_quantity > 0"
    if min_price:
        try:
            query += " AND p.price >= ?"
            params.append(float(min_price))
        except ValueError:
            pass
    if max_price:
        try:
            query += " AND p.price <= ?"
            params.append(float(max_price))
        except ValueError:
            pass

    if sort_filter == "price_asc":
        query += " ORDER BY p.price ASC"
    elif sort_filter == "price_desc":
        query += " ORDER BY p.price DESC"
    elif sort_filter == "name_asc":
        query += " ORDER BY p.name ASC"
    else:
        query += " ORDER BY p.id"

    products_raw = conn.execute(query, params).fetchall()

    # Load all active product variations
    all_vars = conn.execute(
        "SELECT * FROM product_variations WHERE is_available = 1 ORDER BY price ASC"
    ).fetchall()
    vars_by_prod = {}
    for v in all_vars:
        vars_by_prod.setdefault(v["product_id"], []).append(dict(v))

    products = []
    for p in products_raw:
        p_dict = dict(p)
        p_dict["variations"] = vars_by_prod.get(p["id"], [])
        products.append(p_dict)

    # Calculate cart total from customer database cart
    cart_total = 0.0
    if session.get("user_id"):
        c_items = conn.execute(
            """
            SELECT ci.quantity, COALESCE(pv.price, p.price) AS price
            FROM cart_items ci
            JOIN products p ON ci.product_id = p.id
            LEFT JOIN product_variations pv ON ci.variation_id = pv.id
            WHERE ci.user_id = ? AND p.is_active = 1
            """,
            (session["user_id"],),
        ).fetchall()
        for ci in c_items:
            cart_total += float(ci["quantity"]) * float(ci["price"])

    all_in_stock = all(p["stock_quantity"] > 0 for p in products)
    conn.close()

    return render_template(
        "customer/catalog.html",
        products=products,
        categories=categories,
        search=search,
        q=search,
        selected_category=category_id,
        selected_collection=collection,
        selected_collection_label=collection_labels.get(collection, ""),
        focus_product_id=focus_product_id,
        stock_filter=stock_filter,
        sort_filter=sort_filter,
        min_price=min_price,
        max_price=max_price,
        cart_total=round(cart_total, 2),
        all_in_stock=all_in_stock,
    )


@main_bp.route("/customer/cart/add", methods=["POST"])
@login_required("customer")
def cart_add():
    user_id = session.get("user_id")
    product_id = request.form.get("product_id")
    variation_id = request.form.get("variation_id")
    try:
        qty = int(request.form.get("quantity", 1))
    except (ValueError, TypeError):
        qty = 1
    if qty < 1:
        qty = 1

    conn = get_db()
    prod = conn.execute(
        "SELECT id, name, unit, price, stock_quantity FROM products WHERE id = ? AND is_active = 1",
        (product_id,)
    ).fetchone()
    if not prod:
        conn.close()
        flash("Product not found or currently unavailable.", "danger")
        return redirect(url_for("main.customer_catalog"))

    display_name = prod["name"]
    max_stock = prod["stock_quantity"]
    var_id_int = None

    if variation_id and str(variation_id).strip():
        try:
            var_id_int = int(variation_id)
        except (ValueError, TypeError):
            var_id_int = None

    if var_id_int:
        var_row = conn.execute(
            "SELECT id, variation_name, price, unit, stock_quantity FROM product_variations WHERE id = ? AND product_id = ? AND is_available = 1",
            (var_id_int, product_id)
        ).fetchone()
        if var_row:
            display_name = f"{prod['name']} ({var_row['variation_name']})"
            max_stock = var_row["stock_quantity"]
        else:
            var_id_int = None

    if max_stock <= 0:
        conn.close()
        flash(f"Sorry, {display_name} is currently out of stock.", "warning")
        return redirect(request.referrer or url_for("main.customer_catalog"))

    prod_id_int = int(prod["id"])

    # Check if item is already in user's cart in database
    if var_id_int:
        existing = conn.execute(
            "SELECT id, quantity FROM cart_items WHERE user_id = ? AND product_id = ? AND variation_id = ?",
            (user_id, prod_id_int, var_id_int)
        ).fetchone()
    else:
        existing = conn.execute(
            "SELECT id, quantity FROM cart_items WHERE user_id = ? AND product_id = ? AND variation_id IS NULL",
            (user_id, prod_id_int)
        ).fetchone()

    if existing:
        new_qty = existing["quantity"] + qty
        if max_stock > 0 and new_qty > max_stock:
            new_qty = max_stock
            flash(f"Updated {display_name} quantity in your cart to available stock ({max_stock}).", "warning")
        else:
            flash(f"Added {qty} item(s) to your cart: {display_name}.", "success")
        conn.execute(
            "UPDATE cart_items SET quantity = ?, updated_at = datetime('now', 'localtime') WHERE id = ?",
            (new_qty, existing["id"])
        )
    else:
        if max_stock > 0 and qty > max_stock:
            qty = max_stock
            flash(f"Added {qty} item(s) to your cart: {display_name} (adjusted to available stock).", "warning")
        else:
            flash(f"Added {qty} item(s) to your cart: {display_name}.", "success")
        conn.execute(
            "INSERT INTO cart_items (user_id, product_id, variation_id, quantity) VALUES (?, ?, ?, ?)",
            (user_id, product_id, var_id_int, qty)
        )

    conn.commit()
    conn.close()

    # Clear legacy session cart so database cart is single source of truth
    session.pop("cart", None)

    return redirect(request.referrer or url_for("main.customer_catalog"))


@main_bp.route("/customer/cart/update", methods=["POST"])
@login_required("customer")
def cart_update():
    user_id = session.get("user_id")
    cart_item_id = request.form.get("cart_item_id")
    try:
        qty = int(request.form.get("quantity", 0))
    except (ValueError, TypeError):
        qty = 0

    conn = get_db()
    item = None
    if cart_item_id and str(cart_item_id).isdigit():
        item = conn.execute(
            """
            SELECT ci.id, ci.user_id, ci.product_id, ci.variation_id, ci.quantity,
                   p.name AS product_name, p.stock_quantity AS product_stock, p.is_active,
                   pv.variation_name, pv.stock_quantity AS variation_stock
            FROM cart_items ci
            JOIN products p ON ci.product_id = p.id
            LEFT JOIN product_variations pv ON ci.variation_id = pv.id
            WHERE ci.id = ? AND ci.user_id = ?
            """,
            (int(cart_item_id), user_id)
        ).fetchone()

    # Fallback to cart_key (pid or pid:vid)
    if not item and request.form.get("cart_key"):
        cart_key = str(request.form.get("cart_key"))
        parts = cart_key.split(":")
        pid = int(parts[0]) if parts[0].isdigit() else 0
        vid = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else None
        if vid:
            item = conn.execute(
                """
                SELECT ci.id, ci.user_id, ci.product_id, ci.variation_id, ci.quantity,
                       p.name AS product_name, p.stock_quantity AS product_stock, p.is_active,
                       pv.variation_name, pv.stock_quantity AS variation_stock
                FROM cart_items ci
                JOIN products p ON ci.product_id = p.id
                LEFT JOIN product_variations pv ON ci.variation_id = pv.id
                WHERE ci.user_id = ? AND ci.product_id = ? AND ci.variation_id = ?
                """,
                (user_id, pid, vid)
            ).fetchone()
        elif pid:
            item = conn.execute(
                """
                SELECT ci.id, ci.user_id, ci.product_id, ci.variation_id, ci.quantity,
                       p.name AS product_name, p.stock_quantity AS product_stock, p.is_active,
                       pv.variation_name, pv.stock_quantity AS variation_stock
                FROM cart_items ci
                JOIN products p ON ci.product_id = p.id
                LEFT JOIN product_variations pv ON ci.variation_id = pv.id
                WHERE ci.user_id = ? AND ci.product_id = ? AND ci.variation_id IS NULL
                """,
                (user_id, pid)
            ).fetchone()

    if not item:
        conn.close()
        flash("Cart item not found.", "warning")
        return redirect(url_for("main.customer_cart"))

    item_name = f"{item['product_name']} ({item['variation_name']})" if item['variation_name'] else item['product_name']
    available_stock = item['variation_stock'] if item['variation_id'] else item['product_stock']
    available_stock = int(available_stock or 0)

    if qty <= 0:
        conn.execute("DELETE FROM cart_items WHERE id = ? AND user_id = ?", (item["id"], user_id))
        conn.commit()
        conn.close()
        session.pop("cart", None)
        flash(f"Removed {item_name} from your cart.", "info")
        return redirect(url_for("main.customer_cart"))

    if available_stock > 0 and qty > available_stock:
        qty = available_stock
        flash(f"Quantity for {item_name} adjusted to maximum available stock ({available_stock}).", "warning")
    else:
        flash("Cart updated.", "success")

    conn.execute(
        "UPDATE cart_items SET quantity = ?, updated_at = datetime('now', 'localtime') WHERE id = ? AND user_id = ?",
        (qty, item["id"], user_id)
    )
    conn.commit()
    conn.close()
    session.pop("cart", None)
    return redirect(url_for("main.customer_cart"))


@main_bp.route("/customer/cart/remove/<int:item_id>", methods=["POST"])
@login_required("customer")
def cart_remove(item_id):
    user_id = session.get("user_id")
    conn = get_db()
    cur = conn.cursor()
    cur.execute("DELETE FROM cart_items WHERE id = ? AND user_id = ?", (item_id, user_id))
    if cur.rowcount > 0:
        flash("Item removed from your shopping cart.", "info")
    else:
        flash("Cart item not found.", "warning")
    conn.commit()
    conn.close()
    session.pop("cart", None)
    return redirect(url_for("main.customer_cart"))


@main_bp.route("/customer/cart/clear", methods=["POST"])
@login_required("customer")
def cart_clear():
    user_id = session.get("user_id")
    conn = get_db()
    conn.execute("DELETE FROM cart_items WHERE user_id = ?", (user_id,))
    conn.commit()
    conn.close()
    session.pop("cart", None)
    flash("Your shopping cart has been cleared.", "info")
    return redirect(url_for("main.customer_cart"))


@main_bp.route("/api/shipping/quote", methods=["POST"])
@login_required("customer")
def api_shipping_quote():
    """Calculate real-time driving distance, suitable vehicle categories, and shipping fees for checkout."""
    user_id = session.get("user_id")
    payload = request.get_json(silent=True) or request.form or {}
    address = (payload.get("address") or "").strip()
    preferred_cat = (payload.get("vehicle_category") or "").strip().lower() or None

    conn = get_db()
    cart_data = get_customer_cart_details(
        conn,
        user_id,
        address_override=address or "Lipa City, Batangas",
        preferred_vehicle_category=preferred_cat,
    )
    conn.close()

    return jsonify({
        "ok": True,
        "subtotal": cart_data["subtotal"],
        "min_order_amount": cart_data["min_order_amount"],
        "meets_min_order": cart_data["meets_min_order"],
        "distance_km": cart_data["distance_km"],
        "total_weight_kg": cart_data["load_profile"]["total_weight_kg"],
        "can_schedule": cart_data["can_schedule"],
        "unschedulable_reason": cart_data["unschedulable_reason"],
        "suitable_methods": cart_data["suitable_methods"],
        "selected_method": cart_data["selected_method"],
        "delivery_fee": cart_data["delivery_fee"],
        "vat_amount": cart_data["vat_amount"],
        "total_amount": cart_data["total_amount"],
    })


@main_bp.route("/customer/checkout", methods=["GET", "POST"])
@login_required("customer")
def customer_checkout():
    user_id = session.get("user_id")
    if request.method == "POST":
        submitted_token = request.form.get("checkout_token")
        if submitted_token is not None:
            expected_token = session.get("checkout_token")
            if not expected_token or submitted_token != expected_token:
                flash("Your order was already submitted or your checkout session expired. Please check your orders.", "info")
                return redirect(url_for("main.customer_orders"))

    conn = get_db()
    user = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    default_addr = (user["address"] if user and user["address"] else "Lipa City, Batangas")

    requested_addr = request.form.get("delivery_address", "").strip() if request.method == "POST" else default_addr
    requested_cat = request.form.get("vehicle_category", "").strip().lower() if request.method == "POST" else None

    cart_data = get_customer_cart_details(
        conn,
        user_id,
        address_override=requested_addr or default_addr,
        preferred_vehicle_category=requested_cat or None,
    )
    cart_items = cart_data["items"]
    subtotal = cart_data["subtotal"]
    delivery_fee = cart_data["delivery_fee"]
    vat_amount = cart_data["vat_amount"]
    total_amount = cart_data["total_amount"]
    min_order_amount = cart_data["min_order_amount"]

    if not cart_items:
        conn.close()
        flash("Your shopping cart is empty. Browse our catalog and add construction materials to get started.", "warning")
        return redirect(url_for("main.customer_cart"))

    if cart_data.get("has_out_of_stock"):
        conn.close()
        flash("One or more items in your cart are currently out of stock. Please remove unavailable items before checking out.", "danger")
        return redirect(url_for("main.customer_cart"))

    # Strict ₱2,000 minimum online order requirement across ALL vehicle types (based on product subtotal before shipping)
    if not cart_data["meets_min_order"]:
        conn.close()
        flash(
            f"Minimum online order is ₱{min_order_amount:,.2f} (product subtotal before shipping fees) for all delivery vehicles, including motorcycle and truck delivery. Your current subtotal is ₱{subtotal:,.2f}.",
            "warning",
        )
        return redirect(url_for("main.customer_cart"))

    def _render_checkout():
        if not session.get("checkout_token"):
            session["checkout_token"] = uuid.uuid4().hex
        return render_template(
            "customer/checkout.html",
            cart_items=cart_items,
            subtotal=subtotal,
            delivery_fee=delivery_fee,
            vat_amount=vat_amount,
            total_amount=total_amount,
            user=user,
            min_order_amount=min_order_amount,
            load_profile=cart_data["load_profile"],
            distance_km=cart_data["distance_km"],
            suitable_methods=cart_data["suitable_methods"],
            selected_method=cart_data["selected_method"],
            can_schedule=cart_data["can_schedule"],
            unschedulable_reason=cart_data["unschedulable_reason"],
            ineligible_reasons=cart_data["delivery_eval"]["ineligible_reasons"],
            checkout_token=session["checkout_token"],
        )

    if request.method == "POST":
        recipient_name = request.form.get("recipient_name", "").strip()
        phone = request.form.get("phone", "").strip() or request.form.get("recipient_phone", "").strip()
        delivery_address = request.form.get("delivery_address", "").strip()
        special_instructions = request.form.get("special_instructions", "").strip()

        if not recipient_name or not delivery_address or not phone:
            flash("Please provide recipient name, contact phone number, and delivery address.", "warning")
            conn.close()
            return _render_checkout()

        is_phone_valid, clean_phone = validate_ph_phone(phone)
        if not is_phone_valid:
            flash("Please enter a valid Philippine mobile number (e.g., 09171234567 or +639171234567).", "warning")
            conn.close()
            return _render_checkout()
        phone = clean_phone

        # Validate vehicle eligibility & capacity for this order and destination
        suitable_keys = {m["category_key"] for m in cart_data["suitable_methods"]}
        if requested_cat and requested_cat not in suitable_keys:
            reject_why = cart_data["delivery_eval"]["ineligible_reasons"].get(
                requested_cat,
                "Selected vehicle category cannot accommodate this order.",
            )
            flash(f"Delivery Vehicle Restriction: {reject_why}", "danger")
            conn.close()
            return _render_checkout()

        if not cart_data["can_schedule"] or not cart_data["selected_method"]:
            flash(
                cart_data["unschedulable_reason"]
                or "This order cannot currently be scheduled for delivery because no suitable vehicle is available.",
                "danger",
            )
            conn.close()
            return _render_checkout()

        chosen_method = cart_data["selected_method"]
        chosen_category = chosen_method["category_key"]
        distance_info = cart_data["delivery_eval"]["distance_info"]
        delivery_fee = round(float(chosen_method["shipping_fee"]), 2)
        vat_amount = 0.00
        total_amount = round(subtotal + delivery_fee, 2)

        # Serialize concurrent checkout reservations & inventory deductions
        acquire_scheduling_lock(conn)

        # Automatic Delivery Availability & Suitable Vehicle Proposal
        proposed_slot = find_and_reserve_delivery_slot(
            conn,
            required_category=chosen_category,
            allowed_vehicle_ids=chosen_method["fitting_unit_ids"],
            load_profile=cart_data["load_profile"],
        )

        if proposed_slot:
            order_status = "awaiting_confirmation"
            schedule_status = "proposed"
            assigned_date = proposed_slot["assigned_date"]
            assigned_time_slot = proposed_slot["assigned_time_slot"]
            reservation_expires_at = proposed_slot["expires_at"]
            success_msg = (
                f"Your order has been submitted ({chosen_method['display_name']} · {distance_info['distance_km']:.2f} km)! "
                f"We automatically proposed the next available delivery schedule: "
                f"{assigned_date} ({assigned_time_slot}). Please review and accept this schedule within "
                f"{proposed_slot['timeout_hours']} hours to proceed to payment."
            )
            success_cat = "success"
        else:
            order_status = "pending_scheduling"
            schedule_status = "unassigned"
            assigned_date = None
            assigned_time_slot = None
            reservation_expires_at = None
            success_msg = (
                f"Your order has been submitted ({chosen_method['display_name']})! All immediate schedule windows for this vehicle class are currently booked. "
                "Our administrator will assign a delivery schedule as soon as capacity opens."
            )
            success_cat = "info"

        while True:
            order_code = f"#{random.randint(1053, 9999)}"
            if not conn.execute("SELECT id FROM orders WHERE order_code = ?", (order_code,)).fetchone():
                break

        try:
            cur = conn.cursor()
            cur.execute(
                """
                INSERT INTO orders (
                    order_code, customer_id, recipient_name, phone, delivery_address,
                    special_instructions, subtotal, delivery_fee, vat_amount, total_amount,
                    order_status, schedule_status, assigned_date, assigned_time_slot,
                    reservation_expires_at, stock_deducted, stock_restored,
                    vehicle_category, delivery_distance_km, total_weight_kg, dest_lat, dest_lng
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?, ?, ?, ?, ?)
                """,
                (
                    order_code,
                    user_id,
                    recipient_name,
                    phone,
                    delivery_address,
                    special_instructions,
                    subtotal,
                    delivery_fee,
                    vat_amount,
                    total_amount,
                    order_status,
                    schedule_status,
                    assigned_date,
                    assigned_time_slot,
                    reservation_expires_at,
                    chosen_category,
                    distance_info["distance_km"],
                    cart_data["load_profile"]["total_weight_kg"],
                    distance_info["dest_lat"],
                    distance_info["dest_lng"],
                ),
            )
            order_id = cur.lastrowid

            for item in cart_items:
                cur.execute(
                    """
                    INSERT INTO order_items (order_id, product_id, variation_id, variation_name, quantity, unit_price, subtotal)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (order_id, item["product_id"], item["variation_id"], item["variation_name"], item["quantity"], item["price"], item["line_total"]),
                )

            deduct_order_inventory(conn, order_id, actor_id=user_id, reason_prefix="Checkout")

            if proposed_slot:
                while True:
                    d_code = f"DLV-{datetime.now().strftime('%m%d')}-{random.randint(1000, 9999)}"
                    if not conn.execute("SELECT id FROM deliveries WHERE delivery_code = ?", (d_code,)).fetchone():
                        break
                cur.execute(
                    """
                    INSERT INTO deliveries (
                        delivery_code, order_id, driver_id, truck_id, delivery_window,
                        delivery_status, current_lat, current_lng, dest_lat, dest_lng,
                        estimated_distance_km, vehicle_category
                    ) VALUES (?, ?, ?, ?, ?, 'proposed', 13.9411, 121.1631, ?, ?, ?, ?)
                    """,
                    (
                        d_code,
                        order_id,
                        proposed_slot["driver_id"],
                        proposed_slot["truck_id"],
                        assigned_time_slot,
                        distance_info["dest_lat"],
                        distance_info["dest_lng"],
                        distance_info["distance_km"],
                        chosen_category,
                    ),
                )

            create_notification(
                conn,
                user_id,
                "Order Submitted Successfully",
                f"Order {order_code} ({chosen_method['display_name']}, ₱{total_amount:,.2f}) has been submitted.",
                "order",
                order_id,
            )
            if proposed_slot:
                create_notification(
                    conn,
                    user_id,
                    "Delivery Schedule Proposed",
                    f"Delivery schedule for order {order_code} has been proposed: {assigned_date} ({assigned_time_slot}). Please review and accept.",
                    "schedule",
                    order_id,
                )

            cur.execute("DELETE FROM cart_items WHERE user_id = ?", (user_id,))
            session.pop("cart", None)
            session.pop("checkout_token", None)

            conn.commit()
            conn.close()
            flash(success_msg, success_cat)
            return redirect(url_for("main.customer_order_confirmation", order_id=order_id))
        except ValueError as stock_err:
            conn.rollback()
            conn.close()
            flash(str(stock_err), "danger")
            return redirect(url_for("main.customer_cart"))

    conn.close()
    return _render_checkout()


@main_bp.route("/customer/orders/<int:order_id>/confirmation")
@login_required("customer")
def customer_order_confirmation(order_id):
    """Post-checkout confirmation view displaying submitted order details and waiting notice."""
    conn = get_db()
    expire_stale_reservations(conn)
    order = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    if not order:
        conn.close()
        flash("Order not found.", "danger")
        return redirect(url_for("main.customer_orders"))

    if session.get("role") != "admin" and order["customer_id"] != session["user_id"]:
        conn.close()
        flash("Unauthorized access to this order.", "danger")
        return redirect(url_for("main.customer_orders"))

    items = conn.execute(
        """
        SELECT oi.*, p.name, p.unit FROM order_items oi
        JOIN products p ON oi.product_id = p.id
        WHERE oi.order_id = ?
        """,
        (order_id,),
    ).fetchall()

    delivery = conn.execute(
        """
        SELECT d.*, u.name AS driver_name, t.truck_code, t.plate_number, t.vehicle_category AS fleet_category, t.vehicle_name
        FROM deliveries d
        LEFT JOIN users u ON d.driver_id = u.id
        LEFT JOIN trucks t ON d.truck_id = t.id
        WHERE d.order_id = ?
        """,
        (order_id,),
    ).fetchone()
    conn.close()

    return render_template(
        "customer/order_confirmation.html",
        order=order,
        items=items,
        delivery=delivery,
        vehicle_labels=VEHICLE_CATEGORY_LABELS,
    )


@main_bp.route("/customer/payment/<int:order_id>", methods=["GET", "POST"])
@login_required("customer")
def customer_payment(order_id):
    """Multi-step payment flow matching high-fidelity mockups.
    Enforces that payment cannot be accessed until schedule is approved by customer."""
    conn = get_db()
    expire_stale_reservations(conn)
    order = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    if not order:
        conn.close()
        flash("Order not found.", "danger")
        return redirect(url_for("main.customer_orders"))

    # Security check: only order owner or admin
    if session.get("role") != "admin" and order["customer_id"] != session["user_id"]:
        conn.close()
        flash("Unauthorized access to this order.", "danger")
        return redirect(url_for("main.customer_orders"))

    # Strict workflow check: payment is NOT available until admin assigned and customer accepted schedule
    if order["order_status"] in ("pending", "pending_scheduling", "for_scheduling", "awaiting_confirmation", "cancelled", "rejected"):
        conn.close()
        if order["order_status"] == "awaiting_confirmation":
            flash("Please review and accept your admin-assigned delivery schedule before proceeding to payment.", "warning")
            return redirect(url_for("main.customer_orders"))
        elif order["order_status"] in ("cancelled", "rejected"):
            flash("Payment cannot be processed for cancelled orders.", "danger")
            return redirect(url_for("main.customer_orders"))
        else:
            flash("Payment is not available yet. Please wait for an administrator to review your order and assign an available delivery schedule.", "warning")
            return redirect(url_for("main.customer_orders"))

    items = conn.execute(
        """
        SELECT oi.*, p.name, p.unit FROM order_items oi
        JOIN products p ON oi.product_id = p.id
        WHERE oi.order_id = ?
        """,
        (order_id,),
    ).fetchall()

    existing_payment = conn.execute("SELECT * FROM payments WHERE order_id = ?", (order_id,)).fetchone()

    # Step navigation: 1 (method select), 2 (details), 3 (confirmation), 4 (approved)
    step = request.args.get("step", type=int) or 1
    method = request.args.get("method", "") or (existing_payment["method"] if existing_payment else "cash")

    if request.method == "POST":
        action = request.form.get("action", "")
        method = request.form.get("method", method or "cash")

        if action == "to_details":
            conn.close()
            return redirect(url_for("main.customer_payment", order_id=order_id, step=2, method=method))

        elif action == "review_receipt":
            ref_val = (request.form.get("reference_number", "").strip() or request.form.get("reference_no", "").strip())
            if method == "qr" and len(ref_val) < 4:
                conn.close()
                flash("Please provide a valid QR payment reference number (at least 4 characters).", "warning")
                return redirect(url_for("main.customer_payment", order_id=order_id, step=2, method=method))

            # Pass details in session temporarily for preview
            session["payment_draft"] = {
                "order_id": order_id,
                "method": method,
                "payer_name": request.form.get("payer_name", "").strip() or order["recipient_name"],
                "mobile_number": request.form.get("mobile_number", "").strip() or order["phone"],
                "bank_used": request.form.get("bank_used", "").strip(),
                "reference_number": ref_val,
                "receipt_note": request.form.get("receipt_note", "").strip(),
                "payment_datetime": request.form.get("payment_datetime", "").strip() or datetime.now().strftime("%d %b %Y · %I:%M %p"),
                "amount": float(order["total_amount"]),
            }
            conn.close()
            return redirect(url_for("main.customer_payment", order_id=order_id, step=3, method=method))

        elif action == "confirm_payment":
            draft = session.pop("payment_draft", {})
            payer_name = draft.get("payer_name") or request.form.get("payer_name") or order["recipient_name"]
            bank_used = draft.get("bank_used") or request.form.get("bank_used", "")
            ref = (draft.get("reference_number") or request.form.get("reference_number") or request.form.get("reference_no", "")).strip()
            note = draft.get("receipt_note") or request.form.get("receipt_note", "")

            if method == "qr" and len(ref) < 4:
                conn.close()
                flash("A valid QR transaction reference number is required to submit online payment.", "danger")
                return redirect(url_for("main.customer_payment", order_id=order_id, step=2, method="qr"))

            if method == "cash":
                ref = ref or f"COD-{clean_order_code(order['order_code']).replace('#', '')}"
                new_payment_status = "pending"
                flash_msg = "Cash on Delivery arrangement confirmed! Awaiting administrator approval before release for delivery."
            else:
                new_payment_status = "pending_verification"
                flash_msg = "QR payment information submitted! Awaiting administrator verification before release for delivery."

            if existing_payment:
                conn.execute(
                    """
                    UPDATE payments
                    SET method=?, reference_number=?, receipt_note=?, payer_name=?, bank_used=?,
                        payment_status=?, paid_at=datetime('now','localtime'), rejection_reason=NULL
                    WHERE order_id=?
                    """,
                    (method, ref, note, payer_name, bank_used, new_payment_status, order_id),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO payments (order_id, method, reference_number, receipt_note, payer_name, bank_used, amount, payment_status)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (order_id, method, ref, note, payer_name, bank_used, order["total_amount"], new_payment_status),
                )

            conn.execute(
                """
                INSERT INTO payment_attempts (order_id, method, reference_number, payer_name, bank_used, receipt_note, amount, attempt_status)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (order_id, method, ref, payer_name, bank_used, note, order["total_amount"], new_payment_status),
            )

            # Move order status to pending_payment_verification
            conn.execute(
                """
                UPDATE orders
                SET order_status = 'pending_payment_verification',
                    rejection_reason = NULL
                WHERE id = ?
                """,
                (order_id,),
            )
            create_notification(
                conn,
                session["user_id"],
                "Payment Submitted",
                f"Payment for order {clean_order_code(order['order_code'])} ({method.upper()}) was submitted and is pending administrator verification.",
                "payment",
                order_id,
            )
            conn.commit()
            conn.close()
            flash(flash_msg, "success")
            return redirect(url_for("main.customer_payment", order_id=order_id, step=4, method=method))

    draft = session.get("payment_draft", {})
    conn.close()
    return render_template(
        "customer/payment.html",
        order=order,
        items=items,
        payment=existing_payment,
        draft=draft,
        step=step,
        method=method,
    )


@main_bp.route("/customer/orders")
@login_required("customer")
def customer_orders():
    conn = get_db()
    expire_stale_reservations(conn)
    orders = conn.execute(
        """
        SELECT o.*, p.method AS payment_method, p.payment_status, p.reference_number,
               p.rejection_reason AS payment_rejection_reason,
               d.delivery_status, d.delivery_code,
               t.truck_code, t.plate_number, t.capacity AS truck_capacity,
               u_drv.name AS driver_name, u_drv.phone AS driver_phone
        FROM orders o
        LEFT JOIN payments p ON o.id = p.order_id
        LEFT JOIN deliveries d ON o.id = d.order_id
        LEFT JOIN trucks t ON d.truck_id = t.id
        LEFT JOIN users u_drv ON d.driver_id = u_drv.id
        WHERE o.customer_id = ?
        ORDER BY o.id DESC
        """,
        (session["user_id"],),
    ).fetchall()
    conn.close()
    return render_template("customer/orders.html", orders=orders)


@main_bp.route("/customer/order/<int:order_id>/accept-schedule", methods=["POST"])
@login_required("customer")
def customer_accept_schedule(order_id):
    conn = get_db()
    expire_stale_reservations(conn)

    order = conn.execute(
        "SELECT * FROM orders WHERE id = ? AND customer_id = ?",
        (order_id, session["user_id"]),
    ).fetchone()

    if not order:
        conn.close()
        flash("Order not found.", "danger")
        return redirect(url_for("main.customer_orders"))

    # Backend validation: check if reservation has expired or order is not awaiting confirmation
    if order["order_status"] != "awaiting_confirmation":
        conn.close()
        if order["schedule_status"] == "expired":
            flash("Your proposed delivery schedule reservation has expired. Please check with administrator for an updated schedule.", "warning")
        else:
            flash(f"Order {clean_order_code(order['order_code'])} is not currently awaiting schedule confirmation.", "warning")
        return redirect(url_for("main.customer_orders"))

    if order["reservation_expires_at"]:
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if order["reservation_expires_at"] <= now_str:
            expire_stale_reservations(conn, force=True)
            conn.close()
            flash("Your schedule reservation has expired. The reserved delivery slot has been released.", "warning")
            return redirect(url_for("main.customer_orders"))

    conn.execute(
        """
        UPDATE orders
        SET order_status = 'schedule_confirmed',
            schedule_status = 'accepted',
            schedule_confirmed_at = datetime('now', 'localtime')
        WHERE id = ?
        """,
        (order_id,),
    )
    conn.execute(
        "UPDATE deliveries SET delivery_status = 'confirmed' WHERE order_id = ?",
        (order_id,),
    )
    create_notification(
        conn,
        session["user_id"],
        "Schedule Confirmed",
        f"You confirmed the delivery schedule for order {clean_order_code(order['order_code'])}. You may now proceed to payment.",
        "schedule",
        order_id,
    )
    conn.commit()
    conn.close()
    flash(
        f"Delivery schedule for {clean_order_code(order['order_code'])} confirmed ({order['assigned_date']}, {order['assigned_time_slot']})! Please choose your preferred payment method below.",
        "success",
    )
    return redirect(url_for("main.customer_payment", order_id=order_id, step=1))


@main_bp.route("/customer/order/<int:order_id>/cancel", methods=["POST"])
@login_required()
def customer_cancel_order(order_id):
    conn = get_db()
    is_admin = session.get("role") == "admin"
    if is_admin:
        order = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    else:
        order = conn.execute(
            "SELECT * FROM orders WHERE id = ? AND customer_id = ?",
            (order_id, session["user_id"]),
        ).fetchone()

    if not order:
        conn.close()
        flash("Order not found.", "danger")
        return redirect(url_for("main.customer_orders" if not is_admin else "main.admin_orders"))

    # Backend validation: cannot cancel if out for delivery, in transit, delivered, or already cancelled
    if order["order_status"] in ("out_for_delivery", "in_transit", "delivered", "cancelled"):
        conn.close()
        flash("This order has already progressed beyond the stage where cancellation is allowed.", "danger")
        return redirect(url_for("main.customer_orders" if not is_admin else "main.admin_orders"))

    cancellation_reason = request.form.get("cancellation_reason", "").strip() or "Cancelled by customer (schedule inconvenient or requested cancellation)"

    # 1. Update order status to 'cancelled'
    conn.execute(
        """
        UPDATE orders
        SET order_status = 'cancelled',
            schedule_status = 'cancelled',
            rejection_reason = ?
        WHERE id = ?
        """,
        (cancellation_reason, order_id),
    )

    # 2. Release assigned delivery resources (truck & driver) while preserving audit trail
    delivery = conn.execute("SELECT * FROM deliveries WHERE order_id = ?", (order_id,)).fetchone()
    if delivery:
        if delivery["truck_id"]:
            other_active = conn.execute(
                "SELECT COUNT(*) FROM deliveries WHERE truck_id = ? AND id != ? AND delivery_status IN ('assigned', 'authorized', 'loading', 'en_route')",
                (delivery["truck_id"], delivery["id"]),
            ).fetchone()[0]
            if other_active == 0:
                conn.execute("UPDATE trucks SET status = 'available' WHERE id = ?", (delivery["truck_id"],))
        conn.execute("UPDATE deliveries SET delivery_status = 'cancelled', tracking_active = 0 WHERE id = ?", (delivery["id"],))

    # 3. Restore inventory atomically if stock was previously deducted (including variations)
    restore_order_inventory(conn, order_id, actor_id=session.get("user_id"), reason="Customer Cancelled")

    # 4. Handle associated payment record cleanly
    payment = conn.execute("SELECT * FROM payments WHERE order_id = ?", (order_id,)).fetchone()
    if payment:
        now_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if payment["payment_status"] in ("verified", "paid"):
            conn.execute(
                "UPDATE payments SET receipt_note = COALESCE(receipt_note, '') || ? WHERE id = ?",
                (f" [FLAGGED FOR REFUND REVIEW: Order cancelled on {now_time}]", payment["id"]),
            )
        elif payment["payment_status"] in ("pending", "pending_verification", "payment_due", "unpaid"):
            conn.execute(
                "UPDATE payments SET payment_status = 'failed', receipt_note = COALESCE(receipt_note, '') || ? WHERE id = ?",
                (f" [Voided upon order cancellation on {now_time}]", payment["id"]),
            )

    create_notification(
        conn,
        order["customer_id"],
        "Order Cancelled",
        f"Order {clean_order_code(order['order_code'])} has been cancelled.",
        "order",
        order_id,
    )

    conn.commit()
    conn.close()
    flash(
        f"Order {clean_order_code(order['order_code'])} has been cancelled. Reserved truck, driver, and delivery resources have been released.",
        "info",
    )
    return redirect(url_for("main.customer_orders" if not is_admin else "main.admin_orders"))


@main_bp.route("/customer/orders/<int:order_id>/tracking")
@login_required("customer")
def customer_order_tracking(order_id):
    conn = get_db()
    expire_stale_reservations(conn)
    order = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    if not order:
        conn.close()
        flash("Order not found.", "danger")
        return redirect(url_for("main.customer_orders"))

    if session.get("role") != "admin" and order["customer_id"] != session["user_id"]:
        conn.close()
        flash("Unauthorized access to this order tracking.", "danger")
        return redirect(url_for("main.customer_orders"))

    items = conn.execute(
        """
        SELECT oi.*, p.name, p.unit FROM order_items oi
        JOIN products p ON oi.product_id = p.id
        WHERE oi.order_id = ?
        """,
        (order_id,),
    ).fetchall()
    payment = conn.execute("SELECT * FROM payments WHERE order_id = ?", (order_id,)).fetchone()
    delivery = conn.execute(
        """
        SELECT d.*, u.name AS driver_name, u.phone AS driver_phone,
               t.truck_code, t.plate_number
        FROM deliveries d
        LEFT JOIN users u ON d.driver_id = u.id
        LEFT JOIN trucks t ON d.truck_id = t.id
        WHERE d.order_id = ?
        """,
        (order_id,),
    ).fetchone()
    conn.close()

    return render_template(
        "customer/tracking.html",
        order=order,
        items=items,
        payment=payment,
        delivery=delivery,
    )


@main_bp.route("/customer/payment-history")
@login_required("customer")
def customer_payment_history():
    conn = get_db()
    payments = conn.execute(
        """
        SELECT p.*, o.order_code, o.created_at AS order_date, o.id AS order_id
        FROM payments p
        JOIN orders o ON p.order_id = o.id
        WHERE o.customer_id = ?
        ORDER BY p.id DESC
        """,
        (session["user_id"],),
    ).fetchall()
    conn.close()
    return render_template("customer/payment_history.html", payments=payments)


@main_bp.route("/customer/support", methods=["GET", "POST"])
@login_required("customer")
def customer_support():
    if request.method == "POST":
        subject = request.form.get("subject", "").strip() or "Customer Support Inquiry"
        order_ref = request.form.get("order_code", "").strip()
        message = request.form.get("message", "").strip()
        if not message:
            flash("Please enter your message or inquiry details before submitting.", "warning")
            return redirect(url_for("main.customer_support"))

        conn = get_db()
        cust = conn.execute("SELECT id, name, email FROM users WHERE id = ?", (session["user_id"],)).fetchone()
        admins = conn.execute("SELECT id FROM users WHERE role = 'admin' AND is_active = 1").fetchall()
        ref_str = f" (Order {order_ref})" if order_ref else ""
        for adm in admins:
            create_notification(
                conn,
                adm["id"],
                f"Support Inquiry: {subject}",
                f"From {cust['name']} ({cust['email']}){ref_str}: {message}",
                "general",
            )
        create_notification(
            conn,
            session["user_id"],
            "Support Request Received",
            f"We received your inquiry '{subject}'{ref_str}. Our Lipa depot team will assist you shortly.",
            "general",
        )
        conn.commit()
        conn.close()
        flash("Your inquiry has been submitted to RML Construction Supply support.", "success")
        return redirect(url_for("main.customer_support"))
    return render_template("customer/support.html")


def _fetch_invoice_context(order_id):
    """Fetch order, customer, items, payment, and delivery for an invoice, enforcing access control."""
    conn = get_db()
    expire_stale_reservations(conn)
    order = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    if not order:
        conn.close()
        return None, redirect(url_for("main.home")), "Order not found."

    user_role = session.get("role")
    if user_role not in ("admin", "staff") and order["customer_id"] != session.get("user_id"):
        conn.close()
        return None, redirect(url_for("main.customer_orders")), "Unauthorized access to this invoice."

    customer = conn.execute("SELECT * FROM users WHERE id = ?", (order["customer_id"],)).fetchone()
    items = conn.execute(
        """
        SELECT oi.*, p.name, p.unit, pv.variation_name
        FROM order_items oi
        JOIN products p ON oi.product_id = p.id
        LEFT JOIN product_variations pv ON oi.variation_id = pv.id
        WHERE oi.order_id = ?
        """,
        (order_id,),
    ).fetchall()
    payment = conn.execute("SELECT * FROM payments WHERE order_id = ?", (order_id,)).fetchone()
    delivery = conn.execute(
        """
        SELECT d.*, u.name AS driver_name, t.truck_code, t.plate_number
        FROM deliveries d
        LEFT JOIN users u ON d.driver_id = u.id
        LEFT JOIN trucks t ON d.truck_id = t.id
        WHERE d.order_id = ?
        """,
        (order_id,),
    ).fetchone()
    conn.close()

    back_url = (
        url_for("main.admin_payments", tab="all")
        if user_role in ("admin", "staff")
        else url_for("main.customer_orders")
    )
    return {
        "order": order,
        "customer": customer,
        "items": items,
        "payment": payment,
        "delivery": delivery,
        "back_url": back_url,
    }, None, None


@main_bp.route("/order/<int:order_id>/invoice")
@login_required()
def order_invoice(order_id):
    """Generate and display clean printable tax invoice for an order."""
    ctx, err_resp, err_msg = _fetch_invoice_context(order_id)
    if err_resp:
        flash(err_msg, "danger")
        return err_resp

    return render_template("order_invoice.html", **ctx)


@main_bp.route("/order/<int:order_id>/invoice/pdf")
@login_required()
def order_invoice_pdf(order_id):
    """Generate and download a real PDF tax invoice / official receipt for an order."""
    ctx, err_resp, err_msg = _fetch_invoice_context(order_id)
    if err_resp:
        flash(err_msg, "danger")
        return err_resp

    from fpdf import FPDF

    order = ctx["order"]
    items = ctx["items"]
    payment = ctx["payment"]
    delivery = ctx["delivery"]
    code = clean_order_code(order["order_code"])

    def safe_txt(val):
        return str(val or "").encode("latin-1", "replace").decode("latin-1")

    pdf = FPDF(orientation="P", unit="mm", format="A4")
    pdf.set_auto_page_break(auto=True, margin=15)
    pdf.add_page()

    # Header
    pdf.set_font("Helvetica", "B", 16)
    pdf.cell(110, 8, "RML Construction Supply", ln=0)
    pdf.set_font("Helvetica", "B", 15)
    pdf.cell(0, 8, "TAX INVOICE / RECEIPT", ln=1, align="R")

    pdf.set_font("Helvetica", "", 9)
    pdf.set_text_color(90, 95, 105)
    pdf.cell(110, 5, "Purok 6, Brgy. Antipolo del Sur, Lipa City, Batangas 4217", ln=0)
    pdf.set_font("Helvetica", "B", 11)
    pdf.set_text_color(200, 50, 39)
    pdf.cell(0, 5, safe_txt(code), ln=1, align="R")

    pdf.set_font("Helvetica", "", 9)
    pdf.set_text_color(90, 95, 105)
    pdf.cell(110, 5, "Hotline: 0917 555 0140 | Email: logistics@rml.example", ln=0)
    pdf.cell(0, 5, f"Date: {safe_txt(order['created_at'])}", ln=1, align="R")
    pdf.ln(4)
    pdf.set_draw_color(220, 224, 230)
    pdf.line(10, pdf.get_y(), 200, pdf.get_y())
    pdf.ln(5)

    # Billed & Delivery details
    pdf.set_text_color(20, 34, 53)
    y_top = pdf.get_y()
    pdf.set_font("Helvetica", "B", 9)
    pdf.cell(95, 5, "BILLED & DELIVERED TO:", ln=1)
    pdf.set_font("Helvetica", "B", 10)
    pdf.cell(95, 5, safe_txt(order["recipient_name"]), ln=1)
    pdf.set_font("Helvetica", "", 9)
    pdf.cell(95, 5, safe_txt(order["phone"]), ln=1)
    pdf.multi_cell(95, 4.5, safe_txt(order["delivery_address"]))
    y_left_end = pdf.get_y()

    pdf.set_xy(110, y_top)
    pdf.set_font("Helvetica", "B", 9)
    pdf.cell(90, 5, "DELIVERY INFORMATION:", ln=1, align="R")
    pdf.set_x(110)
    pdf.set_font("Helvetica", "", 9)
    deliv_date = order["assigned_date"] or order["preferred_date"] or "To be assigned"
    deliv_slot = order["assigned_time_slot"] or order["delivery_slot"] or "Standard Slot"
    pdf.cell(90, 5, f"Delivery Date: {safe_txt(deliv_date)}", ln=1, align="R")
    pdf.set_x(110)
    pdf.cell(90, 5, f"Time Slot: {safe_txt(deliv_slot)}", ln=1, align="R")
    pdf.set_x(110)
    pdf.cell(90, 5, f"Order Status: {safe_txt(order['order_status']).upper()}", ln=1, align="R")
    if delivery and delivery["truck_code"]:
        pdf.set_x(110)
        pdf.cell(90, 5, f"Truck: {safe_txt(delivery['truck_code'])} ({safe_txt(delivery['plate_number'])})", ln=1, align="R")
    y_right_end = pdf.get_y()

    pdf.set_y(max(y_left_end, y_right_end) + 5)

    # Items Table Header
    pdf.set_fill_color(241, 243, 246)
    pdf.set_font("Helvetica", "B", 9)
    pdf.cell(10, 8, "#", border=1, fill=True, align="C")
    pdf.cell(88, 8, "Material Description", border=1, fill=True)
    pdf.cell(30, 8, "Qty", border=1, fill=True, align="C")
    pdf.cell(30, 8, "Unit Price", border=1, fill=True, align="R")
    pdf.cell(32, 8, "Subtotal", border=1, fill=True, align="R", ln=1)

    pdf.set_font("Helvetica", "", 9)
    for idx, item in enumerate(items, start=1):
        desc = item["name"]
        if item["variation_name"]:
            desc = f"{desc} ({item['variation_name']})"
        pdf.cell(10, 7, str(idx), border=1, align="C")
        pdf.cell(88, 7, safe_txt(desc)[:46], border=1)
        pdf.cell(30, 7, safe_txt(f"{item['quantity']} {item['unit']}"), border=1, align="C")
        pdf.cell(30, 7, f"PHP {float(item['unit_price']):,.2f}", border=1, align="R")
        pdf.cell(32, 7, f"PHP {float(item['subtotal']):,.2f}", border=1, align="R", ln=1)

    pdf.ln(5)

    # Totals
    for lbl, val, bold in [
        ("Subtotal:", f"PHP {float(order['subtotal']):,.2f}", False),
        ("Delivery & Logistics Fee:", f"PHP {float(order['delivery_fee']):,.2f}", False),
        ("Total Amount Due:", f"PHP {float(order['total_amount']):,.2f}", True),
    ]:
        pdf.set_x(115)
        pdf.set_font("Helvetica", "B" if bold else "", 10 if bold else 9)
        pdf.cell(48, 6, lbl, align="L")
        pdf.cell(37, 6, val, align="R", ln=1)

    pdf.ln(5)

    # Payment Summary
    pdf.set_fill_color(248, 249, 250)
    pdf.set_font("Helvetica", "B", 9)
    pdf.cell(0, 6, "PAYMENT INFORMATION", border="LTR", fill=True, ln=1)
    pdf.set_font("Helvetica", "", 9)
    p_method = (payment["method"].upper() if payment and payment["method"] else "NOT SELECTED")
    p_status = (payment["payment_status"].title() if payment and payment["payment_status"] else "Pending")
    p_ref = f" | Ref: {payment['reference_number']}" if (payment and payment["reference_number"]) else ""
    pdf.cell(0, 6, safe_txt(f"Method: {p_method}{p_ref} | Status: {p_status}"), border="LBR", fill=True, ln=1)

    pdf.ln(8)
    pdf.set_font("Helvetica", "I", 8)
    pdf.set_text_color(110, 115, 125)
    pdf.cell(0, 5, "Thank you for your business with RML Construction Supply.", align="C", ln=1)

    pdf_bytes = bytes(pdf.output())
    buf = io.BytesIO(pdf_bytes)
    buf.seek(0)
    filename = f"RML-Invoice-{code}.pdf".replace(" ", "_")
    return send_file(buf, mimetype="application/pdf", as_attachment=True, download_name=filename)

