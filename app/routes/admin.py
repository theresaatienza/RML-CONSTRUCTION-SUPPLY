import csv
from datetime import datetime, timedelta
import io
import random
from flask import Response, flash, redirect, render_template, request, session, url_for
from werkzeug.security import generate_password_hash

from app.models import (
    get_db,
    create_notification,
    sync_product_from_variations,
    deduct_order_inventory,
    restore_order_inventory,
)
from app.routes import main_bp
from app.services import (
    RML_DEPOT_ADDRESS,
    RML_DEPOT_LAT,
    RML_DEPOT_LNG,
    RML_DEPOT_NAME,
    VEHICLE_CATEGORY_LABELS,
    check_slot_and_resource_conflict,
    check_vehicle_fits_load,
    expire_stale_reservations,
    find_and_reserve_delivery_slot,
    get_delivery_setting,
    get_min_online_order_amount,
    get_order_load_profile_from_db,
    get_payment_settings,
    get_vehicle_types,
    is_gps_stale,
    process_and_encode_qr_upload,
    QR_REMOVED_SENTINEL,
    resolve_delivery_coords,
    save_delivery_setting,
    validate_gcash_info,
)
from app.utils import (
    clean_order_code,
    log_access_event,
    login_required,
    normalize_image_url,
    validate_email_format,
    validate_image_url_input,
    validate_ph_phone,
)


@main_bp.route("/admin/deliveries/<int:delivery_id>/tracking")
@login_required("admin")
def admin_delivery_live_tracking(delivery_id):
    """Dedicated full-page Live Delivery Route & GPS Tracking console for Administrator."""
    conn = get_db()
    deliv = conn.execute(
        """
        SELECT d.*,
               u.name AS driver_name, u.phone AS driver_phone,
               t.truck_code, t.plate_number, t.capacity AS truck_capacity,
               o.id AS order_id, o.order_code, o.order_status, o.recipient_name,
               o.phone AS recipient_phone, o.delivery_address, o.special_instructions,
               o.assigned_date, o.assigned_time_slot, o.total_amount
        FROM deliveries d
        JOIN orders o ON d.order_id = o.id
        LEFT JOIN users u ON d.driver_id = u.id
        LEFT JOIN trucks t ON d.truck_id = t.id
        WHERE d.id = ?
        """,
        (delivery_id,),
    ).fetchone()

    if not deliv:
        conn.close()
        flash("Delivery record not found.", "danger")
        return redirect(url_for("main.admin_deliveries"))

    # Resolve destination coordinates
    dest_lat = deliv["dest_lat"]
    dest_lng = deliv["dest_lng"]
    if not dest_lat or not dest_lng:
        dest_lat, dest_lng = resolve_delivery_coords(deliv["delivery_address"])
        conn.execute("UPDATE deliveries SET dest_lat = ?, dest_lng = ? WHERE id = ?", (dest_lat, dest_lng, delivery_id))
        conn.execute("UPDATE orders SET dest_lat = ?, dest_lng = ? WHERE id = ?", (dest_lat, dest_lng, deliv["order_id"]))
        conn.commit()

    # Retrieve all active deliveries for quick switcher
    active_deliveries = conn.execute(
        """
        SELECT d.id, d.delivery_code, d.delivery_status, o.order_code, o.recipient_name, t.truck_code
        FROM deliveries d
        JOIN orders o ON d.order_id = o.id
        LEFT JOIN trucks t ON d.truck_id = t.id
        ORDER BY d.id DESC
        """
    ).fetchall()

    # Retrieve latest breadcrumbs
    breadcrumbs = conn.execute(
        """
        SELECT latitude, longitude, accuracy, recorded_at
        FROM delivery_locations
        WHERE delivery_id = ?
        ORDER BY id DESC
        LIMIT 15
        """,
        (delivery_id,),
    ).fetchall()

    items = conn.execute(
        """
        SELECT oi.*, p.name AS product_name, p.unit
        FROM order_items oi
        JOIN products p ON oi.product_id = p.id
        WHERE oi.order_id = ?
        """,
        (deliv["order_id"],),
    ).fetchall()
    conn.close()

    is_stale = is_gps_stale(deliv["last_gps_update"], deliv["delivery_status"])

    return render_template(
        "admin/delivery_live_tracking.html",
        delivery=deliv,
        active_deliveries=active_deliveries,
        breadcrumbs=breadcrumbs,
        items=items,
        is_stale=is_stale,
        depot_lat=RML_DEPOT_LAT,
        depot_lng=RML_DEPOT_LNG,
        depot_name=RML_DEPOT_NAME,
        depot_address=RML_DEPOT_ADDRESS,
        dest_lat=dest_lat,
        dest_lng=dest_lng,
    )


@main_bp.route("/admin/dashboard")
@login_required("admin")
def admin_dashboard():
    conn = get_db()
    expire_stale_reservations(conn)
    total_orders = conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
    total_products = conn.execute("SELECT COUNT(*) FROM products WHERE is_active = 1").fetchone()[0]
    total_customers = conn.execute("SELECT COUNT(*) FROM users WHERE role = 'customer' AND is_active = 1").fetchone()[0]
    total_revenue = conn.execute(
        """
        SELECT COALESCE(SUM(o.total_amount), 0)
        FROM orders o
        JOIN payments p ON p.order_id = o.id
        WHERE o.order_status NOT IN ('cancelled', 'rejected')
          AND p.payment_status IN ('verified', 'paid')
        """
    ).fetchone()[0]
    pending_orders = conn.execute(
        f"""
        SELECT COUNT(*)
        FROM orders o
        LEFT JOIN payments p ON o.id = p.order_id
        LEFT JOIN deliveries d ON o.id = d.order_id
        WHERE ({_STAGE_CASE_SQL}) = 'for_scheduling'
        """
    ).fetchone()[0]
    low_stock = conn.execute(
        "SELECT COUNT(*) FROM products WHERE is_active = 1 AND stock_quantity <= low_stock_threshold"
    ).fetchone()[0]
    in_progress_deliveries = conn.execute(
        """
        SELECT COUNT(*)
        FROM deliveries d
        JOIN orders o ON d.order_id = o.id
        WHERE o.order_status NOT IN ('cancelled', 'rejected', 'delivered')
          AND d.delivery_status IN ('assigned', 'confirmed', 'authorized', 'loading', 'en_route')
        """
    ).fetchone()[0]
    stock_in = conn.execute("SELECT COALESCE(SUM(quantity), 0) FROM inventory_logs WHERE movement_type = 'stock_in'").fetchone()[0]
    stock_out = conn.execute("SELECT COALESCE(SUM(quantity), 0) FROM inventory_logs WHERE movement_type = 'stock_out'").fetchone()[0]
    payments_count = conn.execute("SELECT COUNT(*) FROM payments").fetchone()[0]
    ready_dispatch = conn.execute(
        "SELECT COUNT(*) FROM orders WHERE order_status IN ('for_scheduling', 'approved', 'awaiting_confirmation', 'schedule_confirmed', 'scheduled')"
    ).fetchone()[0]
    pending_payment_verifications = conn.execute(
        """
        SELECT COUNT(*)
        FROM payments p
        JOIN orders o ON p.order_id = o.id
        WHERE o.order_status NOT IN ('cancelled', 'rejected')
          AND p.payment_status IN ('pending', 'pending_verification')
        """
    ).fetchone()[0]

    # Order Status Distribution matching Admin Orders 7 workflow stages
    stage_dist_rows = conn.execute(
        f"""
        SELECT ({_STAGE_CASE_SQL}) AS stage, COUNT(*) AS cnt
        FROM orders o
        LEFT JOIN payments p ON o.id = p.order_id
        LEFT JOIN deliveries d ON o.id = d.order_id
        GROUP BY stage
        """
    ).fetchall()
    stage_dist_map = {r["stage"]: int(r["cnt"] or 0) for r in stage_dist_rows}
    stage_specs = [
        ("payment_verification", "Payment Verification", "#D97706", url_for("main.admin_orders", tab="payment_verification")),
        ("confirmed", "Confirmed Orders", "#475569", url_for("main.admin_orders", tab="confirmed")),
        ("for_scheduling", "For Scheduling", "#0284C7", url_for("main.admin_orders", tab="for_scheduling")),
        ("ready_for_dispatch", "Ready for Dispatch", "#16A34A", url_for("main.admin_orders", tab="ready_for_dispatch")),
        ("in_transit", "In Transit", "#2563EB", url_for("main.admin_orders", tab="in_transit")),
        ("completed", "Completed", "#059669", url_for("main.admin_orders", tab="completed")),
        ("cancelled", "Cancelled", "#DC2626", url_for("main.admin_orders", tab="cancelled")),
    ]
    order_distribution = []
    for key, label, color, link in stage_specs:
        cnt = stage_dist_map.get(key, 0)
        pct = round((cnt / total_orders) * 100, 1) if total_orders > 0 else 0.0
        order_distribution.append(
            {
                "key": key,
                "label": label,
                "count": cnt,
                "pct": pct,
                "color": color,
                "url": link,
            }
        )

    # Low-stock inventory alerts (active products at or below threshold)
    low_stock_items = conn.execute(
        """
        SELECT p.id, p.name, p.unit, p.stock_quantity, p.low_stock_threshold, c.name AS category_name
        FROM products p
        LEFT JOIN categories c ON p.category_id = c.id
        WHERE p.is_active = 1 AND p.stock_quantity <= p.low_stock_threshold
        ORDER BY CASE WHEN p.stock_quantity <= 0 THEN 0 ELSE 1 END ASC, p.stock_quantity ASC, p.name ASC
        LIMIT 6
        """
    ).fetchall()

    # Delivery & Fleet activity overview
    deliv_status_rows = conn.execute(
        """
        SELECT d.delivery_status, COUNT(*) AS cnt
        FROM deliveries d
        JOIN orders o ON d.order_id = o.id
        WHERE o.order_status NOT IN ('cancelled', 'rejected')
        GROUP BY d.delivery_status
        """
    ).fetchall()
    deliv_counts = {r["delivery_status"]: int(r["cnt"] or 0) for r in deliv_status_rows}
    delivery_summary = {
        "queued_or_ready": deliv_counts.get("authorized", 0) + deliv_counts.get("loading", 0) + deliv_counts.get("assigned", 0) + deliv_counts.get("confirmed", 0) + deliv_counts.get("proposed", 0),
        "en_route": deliv_counts.get("en_route", 0),
        "delivered": deliv_counts.get("delivered", 0),
    }

    fleet_rows = conn.execute("SELECT status, COUNT(*) AS cnt FROM trucks GROUP BY status").fetchall()
    fleet_map = {r["status"]: int(r["cnt"] or 0) for r in fleet_rows}
    fleet_summary = {
        "available": fleet_map.get("available", 0),
        "in_transit": fleet_map.get("in_transit", 0),
        "maintenance": fleet_map.get("maintenance", 0),
        "total": sum(fleet_map.values()),
    }

    recent_deliveries = conn.execute(
        """
        SELECT d.*, o.order_code, o.delivery_address, o.assigned_date,
               t.truck_code, t.vehicle_category, u.name AS driver_name
        FROM deliveries d
        JOIN orders o ON d.order_id = o.id
        LEFT JOIN trucks t ON d.truck_id = t.id
        LEFT JOIN users u ON d.driver_id = u.id
        ORDER BY d.id DESC LIMIT 5
        """
    ).fetchall()

    conn.close()

    return render_template(
        "admin/dashboard.html",
        total_orders=total_orders,
        total_products=total_products,
        total_customers=total_customers,
        total_revenue=total_revenue,
        pending_orders=pending_orders,
        low_stock=low_stock,
        in_progress_deliveries=in_progress_deliveries,
        stock_in=stock_in,
        stock_out=stock_out,
        payments_count=payments_count,
        ready_dispatch=ready_dispatch,
        pending_receipts=pending_payment_verifications,
        pending_payment_verifications=pending_payment_verifications,
        order_distribution=order_distribution,
        low_stock_items=low_stock_items,
        delivery_summary=delivery_summary,
        fleet_summary=fleet_summary,
        recent_deliveries=recent_deliveries,
        vehicle_labels=VEHICLE_CATEGORY_LABELS,
    )


_STAGE_CASE_SQL = """
CASE
    WHEN o.order_status IN ('cancelled', 'rejected') THEN 'cancelled'
    WHEN o.order_status = 'delivered' THEN 'completed'
    WHEN o.order_status IN ('out_for_delivery', 'in_transit')
         OR COALESCE(d.delivery_status, '') IN ('en_route', 'out_for_delivery') THEN 'in_transit'
    WHEN COALESCE(p.payment_status, '') IN ('pending', 'pending_verification') THEN 'payment_verification'
    WHEN o.order_status IN ('ready_for_dispatch', 'scheduled')
         OR (o.order_status = 'payment_verified'
             AND COALESCE(o.stock_deducted, 0) = 1
             AND o.assigned_date IS NOT NULL
             AND COALESCE(d.truck_id, 0) > 0
             AND COALESCE(d.driver_id, 0) > 0) THEN 'ready_for_dispatch'
    WHEN o.order_status IN ('pending_scheduling', 'for_scheduling')
         OR (o.order_status IN ('payment_verified', 'approved', 'preparing')
             AND COALESCE(o.stock_deducted, 0) = 1
             AND (o.assigned_date IS NULL OR COALESCE(d.truck_id, 0) = 0 OR COALESCE(d.driver_id, 0) = 0)) THEN 'for_scheduling'
    ELSE 'confirmed'
END
"""

_LEGACY_TAB_MAP = {
    "payment_verification": "payment_verification",
    "confirmed": "confirmed",
    "awaiting_confirmation": "confirmed",
    "pending": "for_scheduling",
    "pending_scheduling": "for_scheduling",
    "for_scheduling": "for_scheduling",
    "ready_authorization": "ready_for_dispatch",
    "ready_for_dispatch": "ready_for_dispatch",
    "ready": "ready_for_dispatch",
    "scheduled": "ready_for_dispatch",
    "in_transit": "in_transit",
    "dispatched": "in_transit",
    "completed": "completed",
    "delivered": "completed",
    "cancelled": "cancelled",
    "rejected": "cancelled",
    "all": "all",
}


@main_bp.route("/admin/orders")
@login_required("admin")
def admin_orders():
    raw_tab = request.args.get("tab", "all").strip().lower()
    tab = _LEGACY_TAB_MAP.get(raw_tab, "all")
    conn = get_db()
    expire_stale_reservations(conn)

    base_sql = f"""
        SELECT o.*, u.name AS customer_name, u.phone AS customer_phone,
               p.id AS payment_id, p.method AS payment_method, p.payment_status,
               p.reference_number AS payment_ref, p.payer_name AS payment_payer_name,
               p.bank_used AS payment_bank_used, p.receipt_note AS payment_receipt_note,
               p.proof_file AS payment_proof_file, p.paid_at AS payment_paid_at,
               p.verified_at AS payment_verified_at,
               p.rejection_reason AS payment_rejection_reason,
               u_auth.name AS authorized_by_name,
               ({_STAGE_CASE_SQL}) AS workflow_stage,
               (
                   SELECT MIN(CASE WHEN COALESCE(pv.stock_quantity, pr.stock_quantity) >= oi.quantity THEN 1 ELSE 0 END)
                   FROM order_items oi
                   JOIN products pr ON oi.product_id = pr.id
                   LEFT JOIN product_variations pv ON oi.variation_id = pv.id
                   WHERE oi.order_id = o.id
               ) AS all_in_stock
        FROM orders o
        JOIN users u ON o.customer_id = u.id
        LEFT JOIN payments p ON o.id = p.order_id
        LEFT JOIN deliveries d ON o.id = d.order_id
        LEFT JOIN users u_auth ON o.authorized_by = u_auth.id
    """
    if tab != "all":
        where = f" WHERE ({_STAGE_CASE_SQL}) = ?"
        params = (tab,)
    else:
        where = ""
        params = ()

    orders = conn.execute(
        base_sql + where + " ORDER BY o.id DESC",
        params,
    ).fetchall()

    stage_rows = conn.execute(
        f"""
        SELECT ({_STAGE_CASE_SQL}) AS stage, COUNT(*) AS cnt
        FROM orders o
        LEFT JOIN payments p ON o.id = p.order_id
        LEFT JOIN deliveries d ON o.id = d.order_id
        GROUP BY stage
        """
    ).fetchall()
    counts = {
        "payment_verification": 0,
        "confirmed": 0,
        "for_scheduling": 0,
        "ready_for_dispatch": 0,
        "in_transit": 0,
        "completed": 0,
        "cancelled": 0,
        "all": 0,
    }
    for row in stage_rows:
        st = row["stage"]
        cnt = int(row["cnt"] or 0)
        if st in counts:
            counts[st] = cnt
        counts["all"] += cnt

    items_by_order = {}
    all_items = conn.execute(
        """
        SELECT oi.*, p.name, COALESCE(pv.unit, p.unit) AS unit,
               COALESCE(pv.stock_quantity, p.stock_quantity) AS stock_quantity,
               o.stock_deducted,
               CASE
                   WHEN o.stock_deducted = 1 THEN 1
                   WHEN COALESCE(pv.stock_quantity, p.stock_quantity) >= oi.quantity THEN 1
                   ELSE 0
               END AS is_available,
               CASE
                   WHEN o.stock_deducted = 1 THEN COALESCE(pv.stock_quantity, p.stock_quantity)
                   ELSE MAX(0, COALESCE(pv.stock_quantity, p.stock_quantity) - oi.quantity)
               END AS remaining_after
        FROM order_items oi
        JOIN orders o ON oi.order_id = o.id
        JOIN products p ON oi.product_id = p.id
        LEFT JOIN product_variations pv ON oi.variation_id = pv.id
        """
    ).fetchall()
    for item in all_items:
        items_by_order.setdefault(item["order_id"], []).append(item)

    trucks = conn.execute("SELECT * FROM trucks ORDER BY truck_code").fetchall()
    drivers = conn.execute("SELECT * FROM users WHERE role = 'driver' AND is_active = 1 ORDER BY name").fetchall()

    deliv_rows = conn.execute(
        """
        SELECT d.*, t.truck_code, t.plate_number, t.capacity AS truck_capacity, t.vehicle_category AS truck_category,
               u.name AS driver_name, u.phone AS driver_phone
        FROM deliveries d
        LEFT JOIN trucks t ON d.truck_id = t.id
        LEFT JOIN users u ON d.driver_id = u.id
        """
    ).fetchall()
    deliveries_by_order = {d["order_id"]: d for d in deliv_rows}

    existing_schedules = conn.execute(
        """
        SELECT o.id, o.order_code, o.assigned_date, o.assigned_time_slot, o.order_status,
               t.truck_code, t.plate_number, u.name AS driver_name
        FROM orders o
        JOIN deliveries d ON o.id = d.order_id
        LEFT JOIN trucks t ON d.truck_id = t.id
        LEFT JOIN users u ON d.driver_id = u.id
        WHERE o.order_status IN ('awaiting_confirmation', 'schedule_confirmed', 'pending_payment_verification', 'payment_verified', 'ready_for_dispatch', 'scheduled', 'out_for_delivery', 'in_transit')
          AND o.assigned_date IS NOT NULL
        ORDER BY o.assigned_date ASC, o.assigned_time_slot ASC
        """
    ).fetchall()

    conn.close()
    return render_template(
        "admin/orders.html",
        orders=orders,
        tab=tab,
        counts=counts,
        items_by_order=items_by_order,
        trucks=trucks,
        drivers=drivers,
        deliveries_by_order=deliveries_by_order,
        existing_schedules=existing_schedules,
        vehicle_labels=VEHICLE_CATEGORY_LABELS,
    )


@main_bp.route("/admin/orders/<int:order_id>/assign-schedule", methods=["POST"])
@login_required("admin")
def admin_order_assign_schedule(order_id):
    assigned_date = request.form.get("assigned_date", "").strip()
    assigned_time_slot = request.form.get("assigned_time_slot", "").strip()
    try:
        truck_id = int(request.form.get("truck_id", 0))
        driver_id = int(request.form.get("driver_id", 0))
    except (ValueError, TypeError):
        truck_id = 0
        driver_id = 0

    approval_notes = request.form.get("approval_notes", "").strip()

    if not assigned_date or not assigned_time_slot or not truck_id or not driver_id:
        flash("Please provide delivery date, time slot, truck, and driver.", "warning")
        return redirect(url_for("main.admin_orders", tab="for_scheduling"))

    conn = get_db()
    order = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    if not order:
        conn.close()
        flash("Order not found.", "danger")
        return redirect(url_for("main.admin_orders"))

    if order["order_status"] in ("cancelled", "rejected", "delivered", "out_for_delivery", "in_transit"):
        conn.close()
        flash(f"Cannot assign schedule to an order in '{order['order_status'].replace('_', ' ')}' status.", "danger")
        return redirect(url_for("main.admin_orders"))

    truck_row = conn.execute("SELECT * FROM trucks WHERE id = ?", (truck_id,)).fetchone()
    driver_row = conn.execute("SELECT * FROM users WHERE id = ? AND role = 'driver' AND is_active = 1", (driver_id,)).fetchone()
    if not truck_row or truck_row["status"] == "maintenance":
        conn.close()
        flash("Selected delivery vehicle is unavailable or currently under maintenance.", "danger")
        return redirect(url_for("main.admin_orders", tab="for_scheduling"))
    if not driver_row:
        conn.close()
        flash("Selected driver is invalid or currently suspended.", "danger")
        return redirect(url_for("main.admin_orders", tab="for_scheduling"))

    # CAPACITY & MOTORCYCLE RESTRICTION CHECK: Ensure chosen vehicle can carry the order
    load_profile = get_order_load_profile_from_db(conn, order_id)
    fits, fit_reason = check_vehicle_fits_load(truck_row, load_profile)
    if not fits:
        conn.close()
        flash(f"Vehicle Capacity Restriction ({truck_row['truck_code']}): {fit_reason}", "danger")
        return redirect(url_for("main.admin_orders", tab="for_scheduling"))

    # CONFLICT CHECK: Is this truck or driver already assigned to another order on the same date and time slot?
    conflict = conn.execute(
        """
        SELECT o.order_code, o.assigned_date, o.assigned_time_slot,
               t.truck_code, t.plate_number, u.name AS driver_name,
               (d.truck_id = ?) AS truck_conflict,
               (d.driver_id = ?) AS driver_conflict
        FROM deliveries d
        JOIN orders o ON d.order_id = o.id
        LEFT JOIN trucks t ON d.truck_id = t.id
        LEFT JOIN users u ON d.driver_id = u.id
        WHERE o.id != ?
          AND o.order_status IN ('awaiting_confirmation', 'schedule_confirmed', 'pending_payment_verification', 'payment_verified', 'ready_for_dispatch', 'scheduled', 'out_for_delivery', 'in_transit')
          AND o.assigned_date = ?
          AND o.assigned_time_slot = ?
          AND (d.truck_id = ? OR d.driver_id = ?)
        """,
        (truck_id, driver_id, order_id, assigned_date, assigned_time_slot, truck_id, driver_id),
    ).fetchone()

    if conflict:
        conn.close()
        conflict_msg = []
        if conflict["truck_conflict"]:
            conflict_msg.append(f"Truck {conflict['truck_code']} ({conflict['plate_number']})")
        if conflict["driver_conflict"]:
            conflict_msg.append(f"Driver {conflict['driver_name']}")
        reason = " and ".join(conflict_msg)
        flash(
            f"Scheduling Conflict: {reason} is already booked for Order {clean_order_code(conflict['order_code'])} on {assigned_date} ({assigned_time_slot}). Please select a different truck, driver, or time slot.",
            "danger",
        )
        return redirect(url_for("main.admin_orders", tab="for_scheduling"))

    # Deduct stock ONLY if not already deducted at checkout
    try:
        deduct_order_inventory(conn, order_id, actor_id=session["user_id"], reason_prefix="Approved & Scheduled")
    except ValueError as stock_err:
        conn.rollback()
        conn.close()
        flash(str(stock_err), "danger")
        return redirect(url_for("main.admin_orders", tab="for_scheduling"))

    payment_row = conn.execute("SELECT payment_status FROM payments WHERE order_id = ?", (order_id,)).fetchone()
    payment_cleared = bool(
        payment_row and payment_row["payment_status"] in ("verified", "paid", "payment_due")
    )

    if payment_cleared or order["order_status"] == "payment_verified":
        new_order_status = "payment_verified"
        new_schedule_status = "accepted"
        new_deliv_status = "confirmed"
        expires_at = None
        target_tab = "ready_for_dispatch"
        notif_title = "Delivery Schedule Assigned"
        notif_body = (
            f"Admin assigned a delivery schedule for order {clean_order_code(order['order_code'])}: "
            f"{assigned_date} ({assigned_time_slot}). Your order is ready for dispatch authorization."
        )
        flash_text = (
            f"Delivery schedule for {clean_order_code(order['order_code'])} assigned ({assigned_date}, {assigned_time_slot}). "
            "Order moved to Ready for Dispatch."
        )
    else:
        timeout_h = int(get_delivery_setting(conn, "reservation_timeout_hours", 24) or 24)
        expires_at = (datetime.now() + timedelta(hours=timeout_h)).strftime("%Y-%m-%d %H:%M:%S")
        new_order_status = "awaiting_confirmation"
        new_schedule_status = "proposed"
        new_deliv_status = "assigned"
        target_tab = "confirmed"
        notif_title = "Delivery Schedule Proposed"
        notif_body = (
            f"Admin assigned a delivery schedule for order {clean_order_code(order['order_code'])}: "
            f"{assigned_date} ({assigned_time_slot}). Please review and accept."
        )
        flash_text = (
            f"Delivery schedule for {clean_order_code(order['order_code'])} assigned ({assigned_date}, {assigned_time_slot}). "
            "Customer notified to confirm schedule."
        )

    conn.execute(
        """
        UPDATE orders
        SET assigned_date = ?,
            assigned_time_slot = ?,
            preferred_date = ?,
            delivery_slot = ?,
            order_status = ?,
            schedule_status = ?,
            reservation_expires_at = ?,
            vehicle_category = COALESCE(?, vehicle_category),
            approval_notes = COALESCE(NULLIF(?, ''), approval_notes)
        WHERE id = ?
        """,
        (
            assigned_date,
            assigned_time_slot,
            assigned_date,
            assigned_time_slot,
            new_order_status,
            new_schedule_status,
            expires_at,
            truck_row["vehicle_category"],
            approval_notes,
            order_id,
        ),
    )

    existing_deliv = conn.execute("SELECT id FROM deliveries WHERE order_id = ?", (order_id,)).fetchone()
    if existing_deliv:
        conn.execute(
            """
            UPDATE deliveries
            SET driver_id = ?, truck_id = ?, delivery_window = ?, delivery_status = ?, vehicle_category = ?
            WHERE order_id = ?
            """,
            (driver_id, truck_id, assigned_time_slot, new_deliv_status, truck_row["vehicle_category"], order_id),
        )
    else:
        while True:
            d_code = f"DLV-{datetime.now().strftime('%m%d')}-{random.randint(1000, 9999)}"
            if not conn.execute("SELECT id FROM deliveries WHERE delivery_code = ?", (d_code,)).fetchone():
                break
        conn.execute(
            """
            INSERT INTO deliveries (delivery_code, order_id, driver_id, truck_id, delivery_window, delivery_status, current_lat, current_lng, vehicle_category)
            VALUES (?, ?, ?, ?, ?, ?, 13.9411, 121.1631, ?)
            """,
            (d_code, order_id, driver_id, truck_id, assigned_time_slot, new_deliv_status, truck_row["vehicle_category"]),
        )

    create_notification(
        conn,
        order["customer_id"],
        notif_title,
        notif_body,
        "schedule",
        order_id,
    )

    conn.commit()
    conn.close()
    flash(flash_text, "success")
    return redirect(url_for("main.admin_orders", tab=target_tab))


@main_bp.route("/admin/orders/<int:order_id>/decision", methods=["POST"])
@login_required("admin")
def admin_order_decision(order_id):
    decision = request.form.get("decision")
    reason = request.form.get("rejection_reason", "").strip()
    approval_notes = request.form.get("approval_notes", "").strip()
    conn = get_db()

    order = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    if not order:
        conn.close()
        flash("Order not found.", "danger")
        return redirect(url_for("main.admin_orders"))

    if decision == "approve":
        if order["order_status"] in ("cancelled", "rejected", "delivered", "out_for_delivery", "in_transit"):
            conn.close()
            flash(f"Cannot confirm an order in '{order['order_status']}' status.", "warning")
            return redirect(url_for("main.admin_orders", tab="confirmed"))
        try:
            deduct_order_inventory(conn, order_id, actor_id=session["user_id"], reason_prefix="Confirmed")
        except ValueError as stock_err:
            conn.rollback()
            conn.close()
            flash(str(stock_err), "danger")
            return redirect(url_for("main.admin_orders", tab="confirmed"))

        deliv_row = conn.execute("SELECT truck_id, driver_id FROM deliveries WHERE order_id = ?", (order_id,)).fetchone()
        has_full_schedule = bool(order["assigned_date"] and deliv_row and deliv_row["truck_id"] and deliv_row["driver_id"])
        if order["order_status"] == "payment_verified":
            next_tab = "ready_for_dispatch" if has_full_schedule else "for_scheduling"
            if approval_notes:
                conn.execute("UPDATE orders SET approval_notes = ? WHERE id = ?", (approval_notes, order_id))
        else:
            conn.execute(
                "UPDATE orders SET order_status = 'for_scheduling', approval_notes = COALESCE(NULLIF(?, ''), approval_notes) WHERE id = ?",
                (approval_notes, order_id),
            )
            next_tab = "for_scheduling"
        create_notification(
            conn,
            order["customer_id"],
            "Order Confirmed",
            f"Order {clean_order_code(order['order_code'])} passed stock validation and is ready for delivery scheduling.",
            "order",
            order_id,
        )
        flash(f"Order {clean_order_code(order['order_code'])} confirmed and stock reserved.", "success")
        conn.commit()
        conn.close()
        return redirect(url_for("main.admin_orders", tab=next_tab))

    elif decision == "reject":
        if order["order_status"] in ("out_for_delivery", "in_transit", "delivered", "cancelled", "rejected"):
            conn.close()
            flash("Order cannot be rejected in its current status.", "danger")
            return redirect(url_for("main.admin_orders", tab="cancelled"))

        rej_reason = reason or "Rejected upon admin review"
        conn.execute(
            "UPDATE orders SET order_status = 'cancelled', schedule_status = 'cancelled', rejection_reason = ? WHERE id = ?",
            (rej_reason, order_id),
        )
        delivery = conn.execute("SELECT * FROM deliveries WHERE order_id = ?", (order_id,)).fetchone()
        if delivery:
            conn.execute("UPDATE deliveries SET delivery_status = 'cancelled', tracking_active = 0 WHERE id = ?", (delivery["id"],))
        restore_order_inventory(conn, order_id, actor_id=session["user_id"], reason="Admin Rejected")
        create_notification(
            conn,
            order["customer_id"],
            "Order Rejected",
            f"Order {clean_order_code(order['order_code'])} was declined: {rej_reason}.",
            "order",
            order_id,
        )
        flash(f"Order {clean_order_code(order['order_code'])} rejected and reserved inventory restored.", "warning")
        conn.commit()
        conn.close()
        return redirect(url_for("main.admin_orders", tab="cancelled"))

    conn.commit()
    conn.close()
    return redirect(url_for("main.admin_orders"))


@main_bp.route("/admin/orders/<int:order_id>/authorize-delivery", methods=["POST"])
@login_required("admin")
def admin_order_authorize_delivery(order_id):
    """Admin delivery authorization gate: Ensures payment verified & schedule accepted before driver release."""
    conn = get_db()
    order = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    if not order:
        conn.close()
        flash("Order not found.", "danger")
        return redirect(url_for("main.admin_orders"))

    payment = conn.execute("SELECT * FROM payments WHERE order_id = ?", (order_id,)).fetchone()
    delivery = conn.execute("SELECT * FROM deliveries WHERE order_id = ?", (order_id,)).fetchone()

    # Rule 1: Delivery schedule must have been confirmed / accepted
    if not order["assigned_date"] or order["schedule_status"] != "accepted":
        conn.close()
        flash(f"Cannot authorize delivery: Delivery schedule for {clean_order_code(order['order_code'])} has not been confirmed by customer.", "warning")
        return redirect(url_for("main.admin_orders", tab="for_scheduling"))

    # Rule 2: Delivery assignment (truck and driver) must exist and remain valid
    if not delivery or not delivery["driver_id"] or not delivery["truck_id"]:
        conn.close()
        flash(f"Cannot authorize delivery: No vehicle and driver assigned to {clean_order_code(order['order_code'])}. Please assign logistics first.", "warning")
        return redirect(url_for("main.admin_orders", tab="for_scheduling"))

    truck_row = conn.execute("SELECT * FROM trucks WHERE id = ?", (delivery["truck_id"],)).fetchone()
    driver_row = conn.execute("SELECT id FROM users WHERE id = ? AND role = 'driver' AND is_active = 1", (delivery["driver_id"],)).fetchone()
    if not truck_row or truck_row["status"] == "maintenance":
        conn.close()
        flash("Cannot authorize dispatch: Assigned vehicle is unavailable or under maintenance.", "danger")
        return redirect(url_for("main.admin_orders", tab="for_scheduling"))
    if not driver_row:
        conn.close()
        flash("Cannot authorize dispatch: Assigned driver is unavailable or suspended.", "danger")
        return redirect(url_for("main.admin_orders", tab="for_scheduling"))

    load_profile = get_order_load_profile_from_db(conn, order_id)
    fits, fit_reason = check_vehicle_fits_load(truck_row, load_profile)
    if not fits:
        conn.close()
        flash(f"Cannot authorize dispatch ({truck_row['truck_code']}): {fit_reason}", "danger")
        return redirect(url_for("main.admin_orders", tab="for_scheduling"))

    # Rule 3: Validate/ensure inventory reserved
    try:
        deduct_order_inventory(conn, order_id, actor_id=session["user_id"], reason_prefix="Dispatch")
    except ValueError as stock_err:
        conn.rollback()
        conn.close()
        flash(f"Cannot authorize dispatch: {stock_err}", "danger")
        return redirect(url_for("main.admin_orders", tab="confirmed"))

    # Rule 4: Payment must be verified (or COD arrangement approved)
    if not payment:
        conn.close()
        flash(f"Cannot authorize delivery: No payment record found for {clean_order_code(order['order_code'])}.", "danger")
        return redirect(url_for("main.admin_orders", tab="payment_verification"))

    if payment["method"] == "qr" and payment["payment_status"] not in ("verified", "paid"):
        conn.close()
        flash(f"Cannot authorize delivery: QR Payment for {clean_order_code(order['order_code'])} has not been verified yet. Admin must confirm payment receipt first.", "danger")
        return redirect(url_for("main.admin_payments", tab="awaiting"))

    if payment["method"] == "cash" and order["order_status"] not in ("payment_verified", "ready_for_dispatch") and payment["payment_status"] not in ("payment_due", "verified", "paid"):
        conn.close()
        flash(f"Cannot authorize delivery: Cash on Delivery arrangement for {clean_order_code(order['order_code'])} has not been approved yet.", "warning")
        return redirect(url_for("main.admin_payments", tab="awaiting"))

    # Prevent duplicate authorization
    if order["order_status"] == "ready_for_dispatch" and delivery["delivery_status"] == "authorized":
        conn.close()
        flash(f"Order {clean_order_code(order['order_code'])} is already authorized for dispatch.", "info")
        return redirect(url_for("main.admin_orders", tab="ready_for_dispatch"))

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        """
        UPDATE orders
        SET order_status = 'ready_for_dispatch',
            authorized_by = ?,
            authorized_at = ?
        WHERE id = ?
        """,
        (session["user_id"], now_str, order_id),
    )
    conn.execute(
        """
        UPDATE deliveries
        SET delivery_status = 'authorized',
            authorized_by = ?,
            authorized_at = ?
        WHERE id = ?
        """,
        (session["user_id"], now_str, delivery["id"]),
    )
    create_notification(
        conn,
        order["customer_id"],
        "Ready for Dispatch",
        f"Order {clean_order_code(order['order_code'])} has been authorized for delivery. Assigned truck is preparing for dispatch.",
        "delivery",
        order_id,
    )
    conn.commit()
    conn.close()
    flash(f"Order {clean_order_code(order['order_code'])} authorized for delivery! The assigned driver has been released to begin dispatch.", "success")
    return redirect(url_for("main.admin_orders", tab="ready_for_dispatch"))


@main_bp.route("/admin/orders/<int:order_id>/cancel", methods=["POST"])
@login_required("admin")
def admin_order_cancel(order_id):
    """Admin-controlled cancellation for eligible orders prior to road dispatch."""
    conn = get_db()
    order = conn.execute(
        """
        SELECT o.*, u.name AS customer_name, u.email AS customer_email
        FROM orders o
        JOIN users u ON o.customer_id = u.id
        WHERE o.id = ?
        """,
        (order_id,),
    ).fetchone()

    if not order:
        conn.close()
        flash("Order not found.", "danger")
        return redirect(url_for("main.admin_orders"))

    # Eligibility Validation: Do not allow ordinary cancellation for dispatched or completed orders
    INELIGIBLE_STATUSES = ("out_for_delivery", "in_transit", "delivered", "cancelled", "rejected")
    if order["order_status"] in INELIGIBLE_STATUSES:
        conn.close()
        flash(
            f"Order {clean_order_code(order['order_code'])} cannot be cancelled because its status is '{order['order_status'].replace('_', ' ')}'. "
            "Dispatched orders must undergo the formal delivery exception or return workflow.",
            "danger",
        )
        return redirect(url_for("main.admin_orders"))

    # Extract cancellation reason and notes
    reason_category = request.form.get("reason_category", "").strip() or "Business decision"
    cancellation_notes = request.form.get("cancellation_notes", "").strip()
    if cancellation_notes:
        full_reason = f"{reason_category}: {cancellation_notes}"
    else:
        full_reason = reason_category

    now_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    admin_id = session.get("user_id")
    admin_name = session.get("user_name", "Admin")

    # 1. Update Order Status and store responsible admin + cancellation timestamp
    conn.execute(
        """
        UPDATE orders
        SET order_status = 'cancelled',
            schedule_status = 'cancelled',
            rejection_reason = ?,
            approval_notes = COALESCE(approval_notes, '') || ?,
            authorized_by = ?,
            authorized_at = ?
        WHERE id = ?
        """,
        (
            full_reason,
            f" [Cancelled by Admin {admin_name} on {now_time}: {full_reason}]",
            admin_id,
            now_time,
            order_id,
        ),
    )

    # 2. Release assigned delivery and truck resources
    delivery = conn.execute("SELECT * FROM deliveries WHERE order_id = ?", (order_id,)).fetchone()
    if delivery:
        if delivery["truck_id"]:
            other_active = conn.execute(
                "SELECT COUNT(*) FROM deliveries WHERE truck_id = ? AND id != ? AND delivery_status IN ('assigned', 'loading', 'en_route')",
                (delivery["truck_id"], delivery["id"]),
            ).fetchone()[0]
            if other_active == 0:
                conn.execute("UPDATE trucks SET status = 'available' WHERE id = ?", (delivery["truck_id"],))
        # Keep delivery record retained with status 'cancelled'
        conn.execute("UPDATE deliveries SET delivery_status = 'cancelled' WHERE id = ?", (delivery["id"],))

    # 3. Inventory Stock Restoration:
    # Ensure stock is restored only if previously deducted and never restored twice
    restore_order_inventory(
        conn,
        order_id,
        actor_id=admin_id,
        reason=f"Admin Cancelled: {reason_category}",
    )

    # 4. Payment Handling:
    # Keep payment status separate from order status.
    payment = conn.execute("SELECT * FROM payments WHERE order_id = ?", (order_id,)).fetchone()
    payment_notice = ""
    if payment:
        if payment["payment_status"] in ("verified", "paid"):
            # Flag verified payments for financial refund review without marking as refunded
            flag_note = f" [FLAGGED FOR REFUND REVIEW: Order cancelled by admin on {now_time}. Reason: {reason_category}]"
            conn.execute(
                "UPDATE payments SET receipt_note = COALESCE(receipt_note, '') || ? WHERE id = ?",
                (flag_note, payment["id"]),
            )
            payment_notice = " Notice: This order had a verified payment. It has been flagged for financial refund review."
        elif payment["payment_status"] == "pending_verification":
            void_note = f" [QR Verification Voided: Order cancelled by admin on {now_time}. Reason: {reason_category}]"
            conn.execute(
                "UPDATE payments SET receipt_note = COALESCE(receipt_note, '') || ? WHERE id = ?",
                (void_note, payment["id"]),
            )
            payment_notice = " Notice: Pending QR payment verification has been voided."
        elif payment["payment_status"] in ("pending", "payment_due", "unpaid"):
            unpaid_note = f" [Order cancelled by admin: Payment collection voided on {now_time}]"
            conn.execute(
                "UPDATE payments SET receipt_note = COALESCE(receipt_note, '') || ? WHERE id = ?",
                (unpaid_note, payment["id"]),
            )

    # 5. Customer Notification via existing notification system
    create_notification(
        conn,
        order["customer_id"],
        "Order Cancelled",
        f"Your order {clean_order_code(order['order_code'])} was cancelled by administration. Reason: {full_reason}.",
        "order",
        order_id,
    )

    conn.commit()
    conn.close()

    flash(
        f"Order {clean_order_code(order['order_code'])} has been successfully cancelled. Customer notified and stock restored.{payment_notice}",
        "warning",
    )
    return redirect(url_for("main.admin_orders", tab="all"))


@main_bp.route("/admin/inventory", methods=["GET", "POST"])
@login_required("admin")
def admin_inventory():
    conn = get_db()
    actor_id = session.get("user_id")

    if request.method == "POST":
        action = request.form.get("action")

        if action == "add_category":
            cat_name = (request.form.get("category_name") or request.form.get("name") or "").strip()
            cat_desc = (request.form.get("category_description") or request.form.get("description") or "").strip()
            if not cat_name or len(cat_name) < 2:
                flash("Category name must be at least 2 characters.", "warning")
            else:
                dup = conn.execute("SELECT id FROM categories WHERE LOWER(name) = LOWER(?)", (cat_name,)).fetchone()
                if dup:
                    flash(f"Category '{cat_name}' already exists.", "danger")
                else:
                    conn.execute("INSERT INTO categories (name, description) VALUES (?, ?)", (cat_name, cat_desc))
                    conn.commit()
                    flash(f"Category '{cat_name}' created successfully.", "success")

        elif action == "update_category":
            try:
                cat_id = int(request.form.get("category_id", 0))
            except (ValueError, TypeError):
                cat_id = 0
            cat_name = (request.form.get("category_name") or request.form.get("name") or "").strip()
            cat_desc = (request.form.get("category_description") or request.form.get("description") or "").strip()
            if not cat_id or not cat_name:
                flash("Category ID and name are required.", "warning")
            else:
                dup = conn.execute(
                    "SELECT id FROM categories WHERE LOWER(name) = LOWER(?) AND id != ?",
                    (cat_name, cat_id),
                ).fetchone()
                if dup:
                    flash(f"Another category named '{cat_name}' already exists.", "danger")
                else:
                    conn.execute("UPDATE categories SET name = ?, description = ? WHERE id = ?", (cat_name, cat_desc, cat_id))
                    conn.commit()
                    flash(f"Category '{cat_name}' updated successfully.", "success")

        elif action == "delete_category":
            try:
                cat_id = int(request.form.get("category_id", 0))
            except (ValueError, TypeError):
                cat_id = 0
            cat_row = conn.execute("SELECT * FROM categories WHERE id = ?", (cat_id,)).fetchone()
            if not cat_row:
                flash("Category not found.", "danger")
            else:
                linked_count = conn.execute("SELECT COUNT(*) FROM products WHERE category_id = ?", (cat_id,)).fetchone()[0]
                if linked_count > 0:
                    flash(
                        f"Cannot delete category '{cat_row['name']}' because {linked_count} product(s) are assigned to it. Reassign those products first.",
                        "danger",
                    )
                else:
                    conn.execute("DELETE FROM categories WHERE id = ?", (cat_id,))
                    conn.commit()
                    flash(f"Category '{cat_row['name']}' deleted.", "info")

        elif action == "add_product":
            name = request.form.get("name", "").strip()
            description = request.form.get("description", "").strip()
            unit = request.form.get("unit", "pc").strip()
            try:
                category_id = int(request.form.get("category_id", 0))
                price = float(request.form.get("price", 0))
                stock_quantity = int(request.form.get("stock_quantity", 0))
                low_stock_threshold = int(request.form.get("low_stock_threshold", 20))
                weight_kg = max(0.01, float(request.form.get("weight_kg") or 1.0))
                length_cm = max(1.0, float(request.form.get("length_cm") or 25.0))
                width_cm = max(1.0, float(request.form.get("width_cm") or 20.0))
                height_cm = max(1.0, float(request.form.get("height_cm") or 15.0))
            except (ValueError, TypeError):
                conn.close()
                flash("Invalid numeric values for category, price, stock, or dimensions.", "danger")
                return redirect(url_for("main.admin_inventory"))
            requires_truck = 1 if request.form.get("requires_truck") in ("1", "on", "true") else 0

            cat_ok = conn.execute("SELECT id FROM categories WHERE id = ?", (category_id,)).fetchone()
            dup_prod = conn.execute("SELECT id FROM products WHERE LOWER(name) = LOWER(?) AND is_active = 1", (name,)).fetchone()
            if not name or not unit or not cat_ok:
                flash("Product name, valid category, and unit are required.", "warning")
            elif price <= 0:
                flash("Product price must be greater than ₱0.00.", "danger")
            elif stock_quantity < 0 or low_stock_threshold < 0:
                flash("Stock quantity and low-stock threshold cannot be negative.", "danger")
            elif dup_prod:
                flash(f"An active product named '{name}' already exists.", "danger")
            else:
                raw_img = request.form.get("image_url", "").strip()
                img_ok, img_res = validate_image_url_input(raw_img)
                if not img_ok:
                    conn.close()
                    flash(img_res, "danger")
                    return redirect(url_for("main.admin_inventory"))
                image_url = img_res
                cur = conn.cursor()
                cur.execute(
                    """
                    INSERT INTO products (
                        category_id, name, description, unit, price, stock_quantity,
                        low_stock_threshold, image_url, is_active,
                        weight_kg, length_cm, width_cm, height_cm, requires_truck
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?)
                    """,
                    (
                        category_id, name, description, unit, price, stock_quantity,
                        low_stock_threshold, image_url,
                        weight_kg, length_cm, width_cm, height_cm, requires_truck,
                    ),
                )
                new_pid = cur.lastrowid
                if stock_quantity > 0:
                    cur.execute(
                        "INSERT INTO inventory_logs (product_id, movement_type, quantity, remarks, created_by) VALUES (?, 'stock_in', ?, ?, ?)",
                        (new_pid, stock_quantity, f"Initial stock on product creation ({name})", actor_id),
                    )
                conn.commit()
                flash(f"Product '{name}' added successfully.", "success")

        elif action == "update_product":
            try:
                product_id = int(request.form.get("product_id", 0))
                category_id = int(request.form.get("category_id", 0))
                price = float(request.form.get("price", 0))
                stock_quantity = int(request.form.get("stock_quantity", 0))
                low_stock_threshold = int(request.form.get("low_stock_threshold", 20))
            except (ValueError, TypeError):
                conn.close()
                flash("Invalid numeric values provided for product update.", "danger")
                return redirect(url_for("main.admin_inventory"))

            name = request.form.get("name", "").strip()
            description = request.form.get("description", "").strip()
            unit = request.form.get("unit", "pc").strip()
            has_img_field = "image_url" in request.form
            raw_img = request.form.get("image_url", "").strip()
            if has_img_field:
                img_ok, img_res = validate_image_url_input(raw_img)
                if not img_ok:
                    conn.close()
                    flash(img_res, "danger")
                    return redirect(url_for("main.admin_inventory"))
                image_url = img_res
            else:
                image_url = ""

            old_prod = conn.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
            cat_ok = conn.execute("SELECT id FROM categories WHERE id = ?", (category_id,)).fetchone()
            if not old_prod or not name or not unit or not cat_ok:
                flash("Valid product, name, category, and unit are required.", "warning")
            elif price <= 0:
                flash("Product price must be greater than ₱0.00.", "danger")
            elif stock_quantity < 0 or low_stock_threshold < 0:
                flash("Stock quantity and low-stock threshold cannot be negative.", "danger")
            else:
                try:
                    weight_kg = max(0.01, float(request.form.get("weight_kg") if request.form.get("weight_kg") is not None else (old_prod["weight_kg"] or 1.0)))
                    length_cm = max(1.0, float(request.form.get("length_cm") if request.form.get("length_cm") is not None else (old_prod["length_cm"] or 25.0)))
                    width_cm = max(1.0, float(request.form.get("width_cm") if request.form.get("width_cm") is not None else (old_prod["width_cm"] or 20.0)))
                    height_cm = max(1.0, float(request.form.get("height_cm") if request.form.get("height_cm") is not None else (old_prod["height_cm"] or 15.0)))
                except (ValueError, TypeError):
                    weight_kg = float(old_prod["weight_kg"] or 1.0)
                    length_cm = float(old_prod["length_cm"] or 25.0)
                    width_cm = float(old_prod["width_cm"] or 20.0)
                    height_cm = float(old_prod["height_cm"] or 15.0)

                if "requires_truck_present" in request.form or "requires_truck" in request.form:
                    requires_truck = 1 if request.form.get("requires_truck") in ("1", "on", "true") else 0
                else:
                    requires_truck = int(old_prod["requires_truck"] or 0)

                if image_url:
                    conn.execute(
                        """
                        UPDATE products
                        SET category_id=?, name=?, description=?, unit=?, price=?, stock_quantity=?, low_stock_threshold=?, image_url=?,
                            weight_kg=?, length_cm=?, width_cm=?, height_cm=?, requires_truck=?
                        WHERE id=?
                        """,
                        (
                            category_id, name, description, unit, price, stock_quantity, low_stock_threshold, image_url,
                            weight_kg, length_cm, width_cm, height_cm, requires_truck, product_id,
                        ),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE products
                        SET category_id=?, name=?, description=?, unit=?, price=?, stock_quantity=?, low_stock_threshold=?,
                            weight_kg=?, length_cm=?, width_cm=?, height_cm=?, requires_truck=?
                        WHERE id=?
                        """,
                        (
                            category_id, name, description, unit, price, stock_quantity, low_stock_threshold,
                            weight_kg, length_cm, width_cm, height_cm, requires_truck, product_id,
                        ),
                    )

                has_vars = conn.execute(
                    "SELECT COUNT(*) FROM product_variations WHERE product_id = ? AND is_available = 1",
                    (product_id,),
                ).fetchone()[0]
                if has_vars > 0:
                    sync_product_from_variations(conn, product_id)
                elif stock_quantity != int(old_prod["stock_quantity"] or 0):
                    delta = stock_quantity - int(old_prod["stock_quantity"] or 0)
                    conn.execute(
                        "INSERT INTO inventory_logs (product_id, movement_type, quantity, remarks, created_by) VALUES (?, 'adjustment', ?, ?, ?)",
                        (product_id, abs(delta), f"Direct stock adjustment ({old_prod['stock_quantity']} -> {stock_quantity})", actor_id),
                    )
                conn.commit()
                flash(f"Product '{name}' updated successfully.", "success")

        elif action in ("archive_product", "delete_product"):
            try:
                product_id = int(request.form.get("product_id", 0))
            except (ValueError, TypeError):
                product_id = 0
            prod_row = conn.execute("SELECT id, name FROM products WHERE id = ?", (product_id,)).fetchone()
            if prod_row:
                conn.execute("UPDATE products SET is_active = 0 WHERE id = ?", (product_id,))
                conn.execute("DELETE FROM cart_items WHERE product_id = ?", (product_id,))
                conn.commit()
                flash(f"Product '{prod_row['name']}' archived and hidden from customer catalog.", "info")

        elif action == "restore_product":
            try:
                product_id = int(request.form.get("product_id", 0))
            except (ValueError, TypeError):
                product_id = 0
            prod_row = conn.execute("SELECT id, name FROM products WHERE id = ?", (product_id,)).fetchone()
            if prod_row:
                conn.execute("UPDATE products SET is_active = 1 WHERE id = ?", (product_id,))
                sync_product_from_variations(conn, product_id)
                conn.commit()
                flash(f"Product '{prod_row['name']}' restored to active catalog.", "success")

        elif action == "add_variation":
            try:
                product_id = int(request.form.get("product_id", 0))
                price = float(request.form.get("price", 0))
                stock_quantity = int(request.form.get("stock_quantity", 50))
            except (ValueError, TypeError):
                conn.close()
                flash("Invalid variation price or stock quantity.", "danger")
                return redirect(url_for("main.admin_inventory"))

            variation_name = request.form.get("variation_name", "").strip()
            unit = request.form.get("unit", "").strip()
            if not product_id or not variation_name:
                flash("Variation name is required.", "warning")
            elif price <= 0 or stock_quantity < 0:
                flash("Variation price must be greater than ₱0.00 and stock cannot be negative.", "danger")
            else:
                conn.execute(
                    """
                    INSERT INTO product_variations (product_id, variation_name, price, unit, stock_quantity, is_available)
                    VALUES (?, ?, ?, ?, ?, 1)
                    """,
                    (product_id, variation_name, price, unit, stock_quantity),
                )
                sync_product_from_variations(conn, product_id)
                if stock_quantity > 0:
                    conn.execute(
                        "INSERT INTO inventory_logs (product_id, movement_type, quantity, remarks, created_by) VALUES (?, 'stock_in', ?, ?, ?)",
                        (product_id, stock_quantity, f"Added variation '{variation_name}' initial stock", actor_id),
                    )
                conn.commit()
                flash(f"Variation '{variation_name}' added and product stock synchronized.", "success")

        elif action == "update_variation":
            try:
                variation_id = int(request.form.get("variation_id", 0))
                price = float(request.form.get("price", 0))
                stock_quantity = int(request.form.get("stock_quantity", 0))
                is_available = int(request.form.get("is_available", 1))
            except (ValueError, TypeError):
                conn.close()
                flash("Invalid numeric values for variation update.", "danger")
                return redirect(url_for("main.admin_inventory"))

            variation_name = request.form.get("variation_name", "").strip()
            unit = request.form.get("unit", "").strip()
            old_var = conn.execute("SELECT * FROM product_variations WHERE id = ?", (variation_id,)).fetchone()
            if not old_var or not variation_name:
                flash("Variation not found or name is empty.", "warning")
            elif price <= 0 or stock_quantity < 0:
                flash("Variation price must be greater than ₱0.00 and stock cannot be negative.", "danger")
            else:
                conn.execute(
                    """
                    UPDATE product_variations
                    SET variation_name = ?, price = ?, unit = ?, stock_quantity = ?, is_available = ?
                    WHERE id = ?
                    """,
                    (variation_name, price, unit, stock_quantity, is_available, variation_id),
                )
                sync_product_from_variations(conn, old_var["product_id"])
                delta = stock_quantity - int(old_var["stock_quantity"] or 0)
                if delta != 0:
                    conn.execute(
                        "INSERT INTO inventory_logs (product_id, movement_type, quantity, remarks, created_by) VALUES (?, 'adjustment', ?, ?, ?)",
                        (old_var["product_id"], abs(delta), f"Variation '{variation_name}' stock updated ({old_var['stock_quantity']} -> {stock_quantity})", actor_id),
                    )
                conn.commit()
                flash(f"Variation '{variation_name}' updated successfully.", "success")

        elif action == "delete_variation":
            try:
                variation_id = int(request.form.get("variation_id", 0))
            except (ValueError, TypeError):
                variation_id = 0
            old_var = conn.execute("SELECT * FROM product_variations WHERE id = ?", (variation_id,)).fetchone()
            if old_var:
                conn.execute("UPDATE product_variations SET is_available = 0 WHERE id = ?", (variation_id,))
                conn.execute("DELETE FROM cart_items WHERE variation_id = ?", (variation_id,))
                sync_product_from_variations(conn, old_var["product_id"])
                conn.commit()
                flash(f"Variation '{old_var['variation_name']}' deactivated.", "info")

        elif action == "stock_movement":
            try:
                product_id = int(request.form.get("product_id", 0))
                quantity = int(request.form.get("quantity", 0))
            except (ValueError, TypeError):
                product_id = 0
                quantity = 0
            raw_var_id = request.form.get("variation_id", "").strip()
            variation_id = int(raw_var_id) if raw_var_id.isdigit() else None
            movement_type = request.form.get("movement_type", "stock_in").strip()
            supplier_ref = request.form.get("reference", "").strip()
            remarks_text = request.form.get("remarks", "").strip()

            prod_row = conn.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
            if not prod_row or movement_type not in ("stock_in", "stock_out", "adjustment"):
                flash("Invalid product or movement type.", "danger")
            elif movement_type in ("stock_in", "stock_out") and quantity <= 0:
                flash("Movement quantity must be at least 1.", "warning")
            elif movement_type == "adjustment" and quantity < 0:
                flash("Adjusted stock level cannot be negative.", "danger")
            else:
                active_vars = conn.execute(
                    "SELECT * FROM product_variations WHERE product_id = ? AND is_available = 1 ORDER BY id ASC",
                    (product_id,),
                ).fetchall()
                target_var = None
                if variation_id:
                    target_var = conn.execute(
                        "SELECT * FROM product_variations WHERE id = ? AND product_id = ? AND is_available = 1",
                        (variation_id, product_id),
                    ).fetchone()
                elif active_vars:
                    target_var = active_vars[0]

                cur_stock = int(target_var["stock_quantity"] if target_var else prod_row["stock_quantity"])
                if movement_type == "stock_out" and quantity > cur_stock:
                    label = f"{prod_row['name']} ({target_var['variation_name']})" if target_var else prod_row["name"]
                    flash(f"Insufficient stock for Stock-Out on {label}: current stock is {cur_stock}, requested {quantity}.", "danger")
                else:
                    if target_var:
                        if movement_type == "stock_in":
                            new_v_stock = cur_stock + quantity
                            log_qty = quantity
                        elif movement_type == "stock_out":
                            new_v_stock = cur_stock - quantity
                            log_qty = quantity
                        else:
                            new_v_stock = quantity
                            log_qty = abs(new_v_stock - cur_stock)
                        conn.execute("UPDATE product_variations SET stock_quantity = ? WHERE id = ?", (new_v_stock, target_var["id"]))
                        sync_product_from_variations(conn, product_id)
                        var_tag = f" [{target_var['variation_name']}]"
                    else:
                        if movement_type == "stock_in":
                            new_p_stock = cur_stock + quantity
                            log_qty = quantity
                        elif movement_type == "stock_out":
                            new_p_stock = cur_stock - quantity
                            log_qty = quantity
                        else:
                            new_p_stock = quantity
                            log_qty = abs(new_p_stock - cur_stock)
                        conn.execute("UPDATE products SET stock_quantity = ? WHERE id = ?", (new_p_stock, product_id))
                        var_tag = ""

                    full_remarks = f"{supplier_ref} · {remarks_text}{var_tag}" if supplier_ref else f"{remarks_text}{var_tag}"
                    conn.execute(
                        "INSERT INTO inventory_logs (product_id, movement_type, quantity, remarks, created_by) VALUES (?, ?, ?, ?, ?)",
                        (product_id, movement_type, max(1, log_qty) if log_qty else 0, full_remarks, actor_id),
                    )
                    conn.commit()
                    flash("Stock movement recorded and inventory synchronized.", "success")

        conn.close()
        return redirect(url_for("main.admin_inventory"))

    q_filter = request.args.get("q", "").strip()
    cat_filter = request.args.get("category", "").strip()
    status_filter = request.args.get("status", "active").strip().lower()

    prod_sql = "SELECT p.*, c.name AS category_name FROM products p JOIN categories c ON p.category_id = c.id WHERE 1=1"
    prod_params = []
    if status_filter == "archived":
        prod_sql += " AND p.is_active = 0"
    else:
        prod_sql += " AND p.is_active = 1"
        if status_filter == "lowstock":
            prod_sql += " AND p.stock_quantity > 0 AND p.stock_quantity <= p.low_stock_threshold"
        elif status_filter == "outofstock":
            prod_sql += " AND p.stock_quantity <= 0"
        elif status_filter == "instock":
            prod_sql += " AND p.stock_quantity > p.low_stock_threshold"

    if q_filter:
        prod_sql += " AND (p.name LIKE ? OR p.description LIKE ? OR c.name LIKE ?)"
        prod_params.extend([f"%{q_filter}%", f"%{q_filter}%", f"%{q_filter}%"])
    if cat_filter and cat_filter.isdigit():
        prod_sql += " AND p.category_id = ?"
        prod_params.append(int(cat_filter))
    prod_sql += " ORDER BY p.id"

    products = [dict(p) for p in conn.execute(prod_sql, prod_params).fetchall()]
    all_active_products = [dict(p) for p in conn.execute(
        "SELECT p.*, c.name AS category_name FROM products p JOIN categories c ON p.category_id = c.id WHERE p.is_active = 1 ORDER BY p.name"
    ).fetchall()]

    all_variations = [dict(v) for v in conn.execute(
        "SELECT * FROM product_variations WHERE is_available = 1 ORDER BY price ASC"
    ).fetchall()]
    vars_by_product = {}
    for v in all_variations:
        vars_by_product.setdefault(v["product_id"], []).append(v)
    for p in products:
        p["variations"] = vars_by_product.get(p["id"], [])
    for p in all_active_products:
        p["variations"] = vars_by_product.get(p["id"], [])

    categories = conn.execute(
        """
        SELECT c.*,
               (SELECT COUNT(*) FROM products p WHERE p.category_id = c.id AND p.is_active = 1) AS active_product_count,
               (SELECT COUNT(*) FROM products p WHERE p.category_id = c.id) AS total_product_count
        FROM categories c
        ORDER BY c.name
        """
    ).fetchall()
    low_stock_count = conn.execute("SELECT COUNT(*) FROM products WHERE stock_quantity <= low_stock_threshold AND is_active = 1").fetchone()[0]
    out_of_stock_count = conn.execute("SELECT COUNT(*) FROM products WHERE stock_quantity <= 0 AND is_active = 1").fetchone()[0]
    logs = conn.execute(
        """
        SELECT l.*, p.name AS product_name, u.name AS staff_name
        FROM inventory_logs l
        JOIN products p ON l.product_id = p.id
        LEFT JOIN users u ON l.created_by = u.id
        ORDER BY l.id DESC LIMIT 25
        """
    ).fetchall()
    conn.close()

    return render_template(
        "admin/inventory.html",
        products=products,
        all_active_products=all_active_products,
        categories=categories,
        low_stock_count=low_stock_count,
        out_of_stock_count=out_of_stock_count,
        logs=logs,
        q_filter=q_filter,
        cat_filter=cat_filter,
        status_filter=status_filter,
    )


@main_bp.route("/admin/deliveries", methods=["GET", "POST"])
@login_required("admin")
def admin_deliveries():
    conn = get_db()
    expire_stale_reservations(conn)

    if request.method == "POST":
        form_action = request.form.get("action", "assign_delivery").strip()

        if form_action == "update_vehicle_rates":
            cat_key = request.form.get("category_key", "").strip().lower()
            try:
                base_fee = max(0.0, float(request.form.get("base_fee", 0)))
                per_km_rate = max(0.0, float(request.form.get("per_km_rate", 0)))
                additional_charge = max(0.0, float(request.form.get("additional_charge", 0)))
                max_distance_km = max(1.0, float(request.form.get("max_distance_km", 50)))
                default_max_weight_kg = max(1.0, float(request.form.get("default_max_weight_kg", 20)))
            except (ValueError, TypeError):
                conn.close()
                flash("Invalid numeric rate or capacity configuration.", "danger")
                return redirect(url_for("main.admin_deliveries"))

            is_active = 1 if request.form.get("is_active") in ("1", "on", "true") else 0
            if cat_key:
                conn.execute(
                    """
                    UPDATE vehicle_types
                    SET base_fee = ?, per_km_rate = ?, additional_charge = ?,
                        max_distance_km = ?, default_max_weight_kg = ?, is_active = ?
                    WHERE category_key = ?
                    """,
                    (base_fee, per_km_rate, additional_charge, max_distance_km, default_max_weight_kg, is_active, cat_key),
                )
                conn.commit()
                flash(f"Updated shipping rates & rules for {VEHICLE_CATEGORY_LABELS.get(cat_key, cat_key)}.", "success")
            conn.close()
            return redirect(url_for("main.admin_deliveries"))

        elif form_action == "update_vehicle":
            try:
                truck_id = int(request.form.get("truck_id", 0))
                max_weight_kg = max(1.0, float(request.form.get("max_weight_kg", 20)))
                max_length_cm = max(10.0, float(request.form.get("max_length_cm", 50)))
                max_width_cm = max(10.0, float(request.form.get("max_width_cm", 40)))
                max_height_cm = max(10.0, float(request.form.get("max_height_cm", 40)))
            except (ValueError, TypeError):
                conn.close()
                flash("Invalid vehicle capacity dimensions provided.", "danger")
                return redirect(url_for("main.admin_deliveries"))

            v_cat = request.form.get("vehicle_category", "heavy_truck").strip().lower()
            if v_cat not in VEHICLE_CATEGORY_LABELS:
                v_cat = "heavy_truck"
            v_name = request.form.get("vehicle_name", "").strip()
            v_status = request.form.get("status", "available").strip()
            if v_status not in ("available", "in_transit", "maintenance"):
                v_status = "available"
            cap_label = request.form.get("capacity", "").strip() or f"{VEHICLE_CATEGORY_LABELS.get(v_cat)} ({max_weight_kg:,.0f} kg)"
            max_vol = round(max_length_cm * max_width_cm * max_height_cm, 2)

            if truck_id:
                conn.execute(
                    """
                    UPDATE trucks
                    SET vehicle_category = ?, vehicle_name = ?, capacity = ?, status = ?,
                        max_weight_kg = ?, max_length_cm = ?, max_width_cm = ?, max_height_cm = ?, max_volume_cm3 = ?
                    WHERE id = ?
                    """,
                    (v_cat, v_name, cap_label, v_status, max_weight_kg, max_length_cm, max_width_cm, max_height_cm, max_vol, truck_id),
                )
                conn.commit()
                flash("Fleet vehicle capacity & status updated.", "success")
            conn.close()
            return redirect(url_for("main.admin_deliveries"))

        elif form_action == "add_vehicle":
            truck_code = request.form.get("truck_code", "").strip().upper()
            plate_number = request.form.get("plate_number", "").strip().upper()
            v_cat = request.form.get("vehicle_category", "motorcycle").strip().lower()
            v_name = request.form.get("vehicle_name", "").strip()
            if v_cat not in VEHICLE_CATEGORY_LABELS:
                v_cat = "motorcycle"
            try:
                max_weight_kg = max(1.0, float(request.form.get("max_weight_kg", 20)))
                max_length_cm = max(10.0, float(request.form.get("max_length_cm", 50)))
                max_width_cm = max(10.0, float(request.form.get("max_width_cm", 40)))
                max_height_cm = max(10.0, float(request.form.get("max_height_cm", 40)))
            except (ValueError, TypeError):
                conn.close()
                flash("Invalid numeric capacity values for new vehicle.", "danger")
                return redirect(url_for("main.admin_deliveries"))

            if not truck_code or not plate_number:
                conn.close()
                flash("Vehicle code and plate number are required.", "warning")
                return redirect(url_for("main.admin_deliveries"))

            dup = conn.execute(
                "SELECT id FROM trucks WHERE UPPER(truck_code) = ? OR UPPER(plate_number) = ?",
                (truck_code, plate_number),
            ).fetchone()
            if dup:
                conn.close()
                flash("A fleet vehicle with that code or plate number already exists.", "danger")
                return redirect(url_for("main.admin_deliveries"))

            cap_label = request.form.get("capacity", "").strip() or f"{VEHICLE_CATEGORY_LABELS.get(v_cat)} ({max_weight_kg:,.0f} kg)"
            max_vol = round(max_length_cm * max_width_cm * max_height_cm, 2)
            conn.execute(
                """
                INSERT INTO trucks (
                    truck_code, plate_number, capacity, status,
                    vehicle_category, vehicle_name, max_weight_kg,
                    max_length_cm, max_width_cm, max_height_cm, max_volume_cm3
                ) VALUES (?, ?, ?, 'available', ?, ?, ?, ?, ?, ?, ?)
                """,
                (truck_code, plate_number, cap_label, v_cat, v_name, max_weight_kg, max_length_cm, max_width_cm, max_height_cm, max_vol),
            )
            conn.commit()
            flash(f"Added {VEHICLE_CATEGORY_LABELS.get(v_cat, v_cat)} {truck_code} ({plate_number}) to fleet.", "success")
            conn.close()
            return redirect(url_for("main.admin_deliveries"))

        elif form_action == "emergency_reassign":
            try:
                delivery_id = int(request.form.get("delivery_id", 0))
                driver_id = int(request.form.get("driver_id", 0))
                truck_id = int(request.form.get("truck_id", 0))
            except (ValueError, TypeError):
                delivery_id = driver_id = truck_id = 0
            reason = request.form.get("reason", "").strip()
            reason_detail = request.form.get("reason_detail", "").strip()

            if not delivery_id or not driver_id or not truck_id or not reason:
                conn.close()
                flash("Driver, vehicle, and emergency reassignment reason are required.", "warning")
                return redirect(url_for("main.admin_deliveries"))

            deliv = conn.execute(
                """
                SELECT d.*, o.order_code, o.customer_id, o.order_status, o.assigned_date, o.assigned_time_slot
                FROM deliveries d
                JOIN orders o ON d.order_id = o.id
                WHERE d.id = ?
                """,
                (delivery_id,),
            ).fetchone()
            if not deliv or deliv["delivery_status"] in ("delivered", "cancelled") or deliv["order_status"] in ("delivered", "cancelled", "rejected"):
                conn.close()
                flash("Cannot reassign a completed or cancelled delivery.", "danger")
                return redirect(url_for("main.admin_deliveries"))

            truck_row = conn.execute("SELECT * FROM trucks WHERE id = ?", (truck_id,)).fetchone()
            driver_row = conn.execute("SELECT * FROM users WHERE id = ? AND role = 'driver' AND is_active = 1", (driver_id,)).fetchone()
            if not truck_row or truck_row["status"] == "maintenance":
                conn.close()
                flash("Selected replacement vehicle is unavailable or under maintenance.", "danger")
                return redirect(url_for("main.admin_deliveries"))
            if not driver_row:
                conn.close()
                flash("Selected replacement driver is unavailable or inactive.", "danger")
                return redirect(url_for("main.admin_deliveries"))

            load_profile = get_order_load_profile_from_db(conn, deliv["order_id"])
            fits, fit_reason = check_vehicle_fits_load(truck_row, load_profile)
            if not fits:
                conn.close()
                flash(f"Vehicle Capacity Restriction ({truck_row['truck_code']}): {fit_reason}", "danger")
                return redirect(url_for("main.admin_deliveries"))

            conflict_msg = check_slot_and_resource_conflict(
                conn,
                deliv["order_id"],
                deliv["assigned_date"],
                deliv["assigned_time_slot"],
                truck_id,
                driver_id,
            )
            if conflict_msg:
                conn.close()
                flash(f"Reassignment Conflict: {conflict_msg}", "danger")
                return redirect(url_for("main.admin_deliveries"))

            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            full_reason = f"{reason}" + (f" - {reason_detail}" if reason_detail else "")
            note_entry = f"[REASSIGNED {now_str}] {full_reason} -> {driver_row['name']} / {truck_row['truck_code']}"
            existing_notes = (deliv["delivery_notes"] or "").strip()
            updated_notes = f"{existing_notes}\n{note_entry}".strip() if existing_notes else note_entry

            conn.execute(
                "UPDATE deliveries SET driver_id = ?, truck_id = ?, vehicle_category = ?, delivery_notes = ? WHERE id = ?",
                (driver_id, truck_id, truck_row["vehicle_category"], updated_notes, delivery_id),
            )
            create_notification(
                conn,
                deliv["customer_id"],
                "Delivery Fleet Updated",
                f"Driver/vehicle for order {clean_order_code(deliv['order_code'])} was reassigned ({reason}) to {driver_row['name']} ({truck_row['truck_code']}).",
                "delivery",
                deliv["order_id"],
            )
            conn.commit()
            conn.close()
            flash(f"Emergency reassignment saved for {deliv['delivery_code']}: {driver_row['name']} ({truck_row['truck_code']}).", "success")
            return redirect(url_for("main.admin_deliveries"))

        try:
            order_id = int(request.form.get("order_id", 0))
            driver_id = int(request.form.get("driver_id", 0))
            truck_id = int(request.form.get("truck_id", 0))
        except (ValueError, TypeError):
            order_id = driver_id = truck_id = 0

        assigned_date = request.form.get("assigned_date", "").strip() or datetime.now().strftime("%Y-%m-%d")
        assigned_time_slot = request.form.get("assigned_time_slot", "").strip() or request.form.get("delivery_window", "Morning (08:00 - 12:00)").strip()

        if not order_id or not driver_id or not truck_id:
            flash("Please select an order, driver, and vehicle.", "warning")
            conn.close()
            return redirect(url_for("main.admin_deliveries"))

        order = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        if not order:
            conn.close()
            flash("Order not found.", "danger")
            return redirect(url_for("main.admin_deliveries"))

        if order["order_status"] in ("cancelled", "rejected", "delivered", "out_for_delivery", "in_transit"):
            conn.close()
            flash(f"Cannot schedule delivery for order {clean_order_code(order['order_code'])} in '{order['order_status'].replace('_', ' ')}' status.", "danger")
            return redirect(url_for("main.admin_deliveries"))

        truck_row = conn.execute("SELECT * FROM trucks WHERE id = ?", (truck_id,)).fetchone()
        driver_row = conn.execute("SELECT * FROM users WHERE id = ? AND role = 'driver' AND is_active = 1", (driver_id,)).fetchone()
        if not truck_row or truck_row["status"] == "maintenance":
            conn.close()
            flash("Selected vehicle is unavailable or currently in maintenance.", "danger")
            return redirect(url_for("main.admin_deliveries"))
        if not driver_row:
            conn.close()
            flash("Selected driver is invalid or currently suspended.", "danger")
            return redirect(url_for("main.admin_deliveries"))

        # CAPACITY & MOTORCYCLE RESTRICTION CHECK: Block undersized vehicles or motorcycles for heavy/oversized items
        load_profile = get_order_load_profile_from_db(conn, order_id)
        fits, fit_reason = check_vehicle_fits_load(truck_row, load_profile)
        if not fits:
            conn.close()
            flash(f"Vehicle Capacity Restriction ({truck_row['truck_code']}): {fit_reason}", "danger")
            return redirect(url_for("main.admin_deliveries"))

        # CONFLICT CHECK: Does truck or driver have overlapping delivery on assigned_date & time slot?
        conflict_msg = check_slot_and_resource_conflict(
            conn,
            order_id,
            assigned_date,
            assigned_time_slot,
            truck_id,
            driver_id,
        )
        if conflict_msg:
            conn.close()
            flash(f"Scheduling Conflict: {conflict_msg} Please select an alternate vehicle, driver, or time slot.", "danger")
            return redirect(url_for("main.admin_deliveries"))

        try:
            deduct_order_inventory(conn, order_id, actor_id=session["user_id"], reason_prefix="Scheduled")
        except ValueError as stock_err:
            conn.rollback()
            conn.close()
            flash(str(stock_err), "danger")
            return redirect(url_for("main.admin_deliveries"))

        existing = conn.execute("SELECT id, delivery_status FROM deliveries WHERE order_id = ?", (order_id,)).fetchone()
        next_deliv_status = "authorized" if order["order_status"] == "ready_for_dispatch" else "assigned"
        if existing:
            conn.execute(
                "UPDATE deliveries SET driver_id=?, truck_id=?, delivery_window=?, delivery_status=?, vehicle_category=? WHERE order_id=?",
                (driver_id, truck_id, assigned_time_slot, next_deliv_status, truck_row["vehicle_category"], order_id),
            )
        else:
            while True:
                d_code = f"DLV-{datetime.now().strftime('%m%d')}-{random.randint(1000, 9999)}"
                if not conn.execute("SELECT id FROM deliveries WHERE delivery_code = ?", (d_code,)).fetchone():
                    break
            conn.execute(
                """
                INSERT INTO deliveries (delivery_code, order_id, driver_id, truck_id, delivery_window, delivery_status, current_lat, current_lng, vehicle_category)
                VALUES (?, ?, ?, ?, ?, ?, 13.9411, 121.1631, ?)
                """,
                (d_code, order_id, driver_id, truck_id, assigned_time_slot, next_deliv_status, truck_row["vehicle_category"]),
            )

        if order["order_status"] in ("payment_verified", "ready_for_dispatch", "pending_payment_verification", "schedule_confirmed", "scheduled") and order["schedule_status"] == "accepted":
            new_status = order["order_status"]
            new_sched_status = "accepted"
        else:
            new_status = "awaiting_confirmation"
            new_sched_status = "proposed"

        timeout_h = int(get_delivery_setting(conn, "reservation_timeout_hours", 24) or 24)
        expires_at = (datetime.now() + timedelta(hours=timeout_h)).strftime("%Y-%m-%d %H:%M:%S") if new_status == "awaiting_confirmation" else order["reservation_expires_at"]

        conn.execute(
            """
            UPDATE orders
            SET assigned_date = ?,
                assigned_time_slot = ?,
                preferred_date = ?,
                delivery_slot = ?,
                order_status = ?,
                schedule_status = ?,
                reservation_expires_at = ?,
                vehicle_category = COALESCE(?, vehicle_category)
            WHERE id = ?
            """,
            (assigned_date, assigned_time_slot, assigned_date, assigned_time_slot, new_status, new_sched_status, expires_at, truck_row["vehicle_category"], order_id),
        )
        create_notification(
            conn,
            order["customer_id"],
            "Delivery Schedule Assigned",
            f"Delivery logistics for order {clean_order_code(order['order_code'])} scheduled for {assigned_date} ({assigned_time_slot}).",
            "schedule",
            order_id,
        )
        conn.commit()
        flash(f"Delivery scheduled for {assigned_date} ({assigned_time_slot})! Order status: {new_status.replace('_', ' ').title()}.", "success")
        conn.close()
        return redirect(url_for("main.admin_deliveries"))

    counts = {
        "for_scheduling": conn.execute("SELECT COUNT(*) FROM orders WHERE order_status IN ('for_scheduling', 'approved')").fetchone()[0],
        "awaiting_confirmation": conn.execute("SELECT COUNT(*) FROM orders WHERE order_status = 'awaiting_confirmation'").fetchone()[0],
        "scheduled": conn.execute("SELECT COUNT(*) FROM orders WHERE order_status IN ('scheduled', 'schedule_confirmed')").fetchone()[0],
        "en_route": conn.execute("SELECT COUNT(*) FROM deliveries WHERE delivery_status = 'en_route'").fetchone()[0],
        "delivered": conn.execute("SELECT COUNT(*) FROM deliveries WHERE delivery_status = 'delivered'").fetchone()[0],
        "assigned": conn.execute("SELECT COUNT(*) FROM deliveries WHERE delivery_status IN ('assigned', 'loading')").fetchone()[0],
        "queued": conn.execute("SELECT COUNT(*) FROM orders WHERE order_status IN ('for_scheduling', 'approved')").fetchone()[0],
    }

    ready_orders = conn.execute(
        """
        SELECT o.*, u.name AS customer_name
        FROM orders o
        JOIN users u ON o.customer_id = u.id
        WHERE o.order_status IN ('pending', 'pending_scheduling', 'for_scheduling', 'approved', 'awaiting_confirmation', 'schedule_confirmed', 'scheduled')
        ORDER BY o.id DESC
        """
    ).fetchall()

    drivers = conn.execute("SELECT * FROM users WHERE role='driver' AND is_active=1 ORDER BY name").fetchall()
    trucks = conn.execute("SELECT * FROM trucks ORDER BY max_weight_kg ASC, truck_code ASC").fetchall()
    vehicle_types = get_vehicle_types(conn, active_only=False)
    min_order_amount = get_min_online_order_amount(conn)
    view_filter = request.args.get("view", "confirmed").strip().lower()
    if view_filter not in ("confirmed", "proposed", "exceptions", "completed", "all"):
        view_filter = "confirmed"

    all_deliveries = conn.execute(
        """
        SELECT d.*, o.order_code, o.recipient_name, o.delivery_address, o.assigned_date, o.assigned_time_slot, o.order_status,
               o.reservation_expires_at, o.schedule_status,
               o.vehicle_category AS order_vehicle_category, o.delivery_distance_km, o.total_weight_kg,
               u.name AS driver_name, t.truck_code, t.plate_number, t.vehicle_category AS fleet_category, t.vehicle_name,
               p.payment_status, p.method AS payment_method
        FROM deliveries d
        JOIN orders o ON d.order_id = o.id
        LEFT JOIN payments p ON o.id = p.order_id
        LEFT JOIN users u ON d.driver_id = u.id
        LEFT JOIN trucks t ON d.truck_id = t.id
        ORDER BY d.id DESC
        """
    ).fetchall()

    raw_unassigned = conn.execute(
        """
        SELECT o.*, u.name AS customer_name, p.method AS payment_method, p.payment_status
        FROM orders o
        JOIN users u ON o.customer_id = u.id
        LEFT JOIN payments p ON p.order_id = o.id
        LEFT JOIN deliveries d ON d.order_id = o.id AND d.delivery_status != 'cancelled'
        WHERE o.order_status IN ('pending', 'pending_scheduling', 'for_scheduling', 'approved')
          AND (o.assigned_date IS NULL OR d.id IS NULL)
        ORDER BY o.id DESC
        """
    ).fetchall()
    conn.close()

    assignment_exceptions = []
    for o in raw_unassigned:
        item = dict(o)
        if o["schedule_status"] == "expired":
            item["failure_reason"] = "24-hour schedule reservation expired without customer confirmation."
        elif o["approval_notes"]:
            item["failure_reason"] = o["approval_notes"]
        elif o["order_status"] == "approved" and not o["assigned_date"]:
            item["failure_reason"] = "Approved order has no delivery schedule, vehicle, or driver assigned yet."
        else:
            item["failure_reason"] = "Automatic assignment could not reserve an open slot, matching vehicle, or active driver."
        assignment_exceptions.append(item)

    confirmed_statuses = ("confirmed", "assigned", "authorized", "ready_for_dispatch", "loading", "en_route")
    tab_counts = {
        "confirmed": sum(1 for d in all_deliveries if d["delivery_status"] in confirmed_statuses and d["order_status"] not in ("cancelled", "rejected")),
        "proposed": sum(1 for d in all_deliveries if d["delivery_status"] == "proposed" and d["order_status"] not in ("cancelled", "rejected")),
        "completed": sum(1 for d in all_deliveries if d["delivery_status"] == "delivered"),
        "all": len(all_deliveries),
    }

    if view_filter == "confirmed":
        deliveries = [d for d in all_deliveries if d["delivery_status"] in confirmed_statuses and d["order_status"] not in ("cancelled", "rejected")]
    elif view_filter == "proposed":
        deliveries = [d for d in all_deliveries if d["delivery_status"] == "proposed" and d["order_status"] not in ("cancelled", "rejected")]
    elif view_filter == "completed":
        deliveries = [d for d in all_deliveries if d["delivery_status"] == "delivered"]
    else:
        deliveries = all_deliveries

    return render_template(
        "admin/deliveries.html",
        counts=counts,
        tab_counts=tab_counts,
        view_filter=view_filter,
        ready_orders=ready_orders,
        assignment_exceptions=assignment_exceptions,
        drivers=drivers,
        trucks=trucks,
        deliveries=deliveries,
        all_deliveries=all_deliveries,
        vehicle_types=vehicle_types,
        vehicle_labels=VEHICLE_CATEGORY_LABELS,
        min_order_amount=min_order_amount,
    )


@main_bp.route("/admin/delivery-availability", methods=["GET", "POST"])
@login_required("admin")
def admin_delivery_availability():
    """Admin delivery schedule availability and capacity management."""
    conn = get_db()
    expire_stale_reservations(conn)

    if request.method == "POST":
        action = request.form.get("action", "").strip()

        if action == "update_settings":
            try:
                timeout_h = max(1, int(request.form.get("reservation_timeout_hours", 24)))
                pay_timeout_h = max(0, int(request.form.get("payment_timeout_hours", 48)))
                cap = max(1, int(request.form.get("default_slot_capacity", 3)))
                lead = max(0, int(request.form.get("lead_time_days", 1)))
                horizon = max(1, int(request.form.get("horizon_days", 14)))
            except (ValueError, TypeError):
                timeout_h, pay_timeout_h, cap, lead, horizon = 24, 48, 3, 1, 14

            settings_to_save = [
                ("reservation_timeout_hours", str(timeout_h)),
                ("payment_timeout_hours", str(pay_timeout_h)),
                ("default_slot_capacity", str(cap)),
                ("lead_time_days", str(lead)),
                ("horizon_days", str(horizon)),
            ]
            for k, v in settings_to_save:
                conn.execute(
                    """
                    INSERT INTO delivery_settings (setting_key, setting_value)
                    VALUES (?, ?)
                    ON CONFLICT(setting_key) DO UPDATE SET setting_value = excluded.setting_value
                    """,
                    (k, v),
                )
            conn.commit()
            flash("Delivery availability settings updated successfully.", "success")
            conn.close()
            return redirect(url_for("main.admin_delivery_availability"))

        elif action == "toggle_slot":
            delivery_date = request.form.get("delivery_date", "").strip()
            time_slot = request.form.get("time_slot", "").strip()
            if delivery_date and time_slot:
                row = conn.execute(
                    "SELECT is_available, max_capacity FROM delivery_availability WHERE delivery_date = ? AND time_slot = ?",
                    (delivery_date, time_slot),
                ).fetchone()
                default_cap = int(get_delivery_setting(conn, "default_slot_capacity", 3))
                if row:
                    new_avail = 0 if row["is_available"] == 1 else 1
                else:
                    new_avail = 0
                if new_avail == 0:
                    existing_bookings = conn.execute(
                        """
                        SELECT COUNT(*) FROM orders
                        WHERE assigned_date = ? AND assigned_time_slot = ?
                          AND order_status NOT IN ('cancelled', 'rejected', 'delivered')
                        """,
                        (delivery_date, time_slot),
                    ).fetchone()[0]
                    if existing_bookings > 0:
                        conn.close()
                        flash(
                            f"Cannot block {delivery_date} ({time_slot}): {existing_bookings} active booking(s) already exist in this window.",
                            "danger",
                        )
                        return redirect(url_for("main.admin_delivery_availability"))
                if row:
                    conn.execute(
                        "UPDATE delivery_availability SET is_available = ? WHERE delivery_date = ? AND time_slot = ?",
                        (new_avail, delivery_date, time_slot),
                    )
                else:
                    conn.execute(
                        """
                        INSERT INTO delivery_availability (delivery_date, time_slot, max_capacity, is_available, notes)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (delivery_date, time_slot, default_cap, new_avail, "Manually blocked"),
                    )
                conn.commit()
                status_str = "Enabled" if new_avail == 1 else "Blocked / Blackout"
                flash(f"Slot {delivery_date} {time_slot} is now {status_str}.", "success")
            conn.close()
            return redirect(url_for("main.admin_delivery_availability"))

        elif action == "update_slot":
            delivery_date = request.form.get("delivery_date", "").strip()
            time_slot = request.form.get("time_slot", "").strip()
            try:
                max_capacity = max(1, int(request.form.get("max_capacity", 3)))
            except (ValueError, TypeError):
                max_capacity = 3
            is_available = 1 if request.form.get("is_available") in ("1", "on", "true") else 0
            notes = request.form.get("notes", "").strip()

            if delivery_date and time_slot:
                existing_bookings = conn.execute(
                    """
                    SELECT COUNT(*) FROM orders
                    WHERE assigned_date = ? AND assigned_time_slot = ?
                      AND order_status NOT IN ('cancelled', 'rejected', 'delivered')
                    """,
                    (delivery_date, time_slot),
                ).fetchone()[0]
                if not is_available and existing_bookings > 0:
                    conn.close()
                    flash(
                        f"Cannot block {delivery_date} ({time_slot}): {existing_bookings} active booking(s) already exist in this window.",
                        "danger",
                    )
                    return redirect(url_for("main.admin_delivery_availability"))
                if max_capacity < existing_bookings:
                    conn.close()
                    flash(
                        f"Cannot reduce capacity to {max_capacity}: {existing_bookings} active booking(s) already exist in {delivery_date} ({time_slot}).",
                        "danger",
                    )
                    return redirect(url_for("main.admin_delivery_availability"))
                conn.execute(
                    """
                    INSERT INTO delivery_availability (delivery_date, time_slot, max_capacity, is_available, notes)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(delivery_date, time_slot) DO UPDATE SET
                        max_capacity = excluded.max_capacity,
                        is_available = excluded.is_available,
                        notes = excluded.notes
                    """,
                    (delivery_date, time_slot, max_capacity, is_available, notes),
                )
                conn.commit()
                flash(f"Updated capacity & availability for {delivery_date} ({time_slot}).", "success")
            conn.close()
            return redirect(url_for("main.admin_delivery_availability"))

        elif action == "bulk_generate":
            operational_fleet = conn.execute(
                "SELECT id, vehicle_category FROM trucks WHERE status != 'maintenance'"
            ).fetchall()
            fleet_count = max(1, len(operational_fleet))
            try:
                days_ahead = max(1, int(request.form.get("days_ahead", 14)))
                default_cap = max(1, int(request.form.get("default_capacity", fleet_count)))
            except (ValueError, TypeError):
                days_ahead, default_cap = 14, fleet_count
            sync_existing = request.form.get("sync_existing") in ("1", "on", "true")

            today_d = datetime.now().date()
            std_slots = ["Morning (08:00 - 12:00)", "Afternoon (13:00 - 17:00)"]
            for i in range(1, days_ahead + 1):
                day_target = today_d + timedelta(days=i)
                day_str = day_target.strftime("%Y-%m-%d")
                is_avail = 0 if day_target.weekday() == 6 else 1
                day_note = "Sunday - Closed" if day_target.weekday() == 6 else None
                for s_name in std_slots:
                    if sync_existing:
                        conn.execute(
                            """
                            INSERT INTO delivery_availability (delivery_date, time_slot, max_capacity, is_available, notes)
                            VALUES (?, ?, ?, ?, ?)
                            ON CONFLICT(delivery_date, time_slot) DO UPDATE SET
                                max_capacity = excluded.max_capacity
                            """,
                            (day_str, s_name, default_cap, is_avail, day_note),
                        )
                    else:
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO delivery_availability (delivery_date, time_slot, max_capacity, is_available, notes)
                            VALUES (?, ?, ?, ?, ?)
                            """,
                            (day_str, s_name, default_cap, is_avail, day_note),
                        )
            conn.commit()
            flash(
                f"Populated delivery schedule availability for the next {days_ahead} days using {default_cap} registered fleet vehicle capacity.",
                "success",
            )
            conn.close()
            return redirect(url_for("main.admin_delivery_availability"))

        elif action == "toggle_truck":
            try:
                truck_id = int(request.form.get("truck_id", 0))
            except (ValueError, TypeError):
                truck_id = 0
            new_status = request.form.get("status", "available").strip()
            if truck_id and new_status in ("available", "maintenance"):
                if new_status == "maintenance":
                    active_assigned = conn.execute(
                        """
                        SELECT COUNT(*) FROM deliveries d
                        JOIN orders o ON d.order_id = o.id
                        WHERE d.truck_id = ?
                          AND o.order_status NOT IN ('cancelled', 'rejected', 'delivered')
                          AND d.delivery_status NOT IN ('cancelled', 'delivered')
                        """,
                        (truck_id,),
                    ).fetchone()[0]
                    if active_assigned > 0:
                        conn.close()
                        flash(
                            f"Cannot set vehicle to Maintenance: {active_assigned} active delivery assignment(s) still use this vehicle. Reassign them first.",
                            "danger",
                        )
                        return redirect(url_for("main.admin_delivery_availability"))
                elif new_status == "available":
                    en_route_assigned = conn.execute(
                        "SELECT COUNT(*) FROM deliveries WHERE truck_id = ? AND delivery_status IN ('loading', 'en_route')",
                        (truck_id,),
                    ).fetchone()[0]
                    if en_route_assigned > 0:
                        conn.close()
                        flash(
                            "Cannot mark vehicle Available while it is actively loading or en route on a delivery.",
                            "danger",
                        )
                        return redirect(url_for("main.admin_delivery_availability"))
                conn.execute("UPDATE trucks SET status = ? WHERE id = ?", (new_status, truck_id))
                conn.commit()
                flash(f"Vehicle status updated to {new_status.title()}.", "success")
            conn.close()
            return redirect(url_for("main.admin_delivery_availability"))

        elif action == "toggle_driver":
            try:
                driver_id = int(request.form.get("driver_id", 0))
                is_active = int(request.form.get("is_active", 1))
            except (ValueError, TypeError):
                driver_id = 0
                is_active = 1
            if driver_id:
                conn.execute("UPDATE users SET is_active = ? WHERE id = ? AND role = 'driver'", (is_active, driver_id))
                conn.commit()
                flash("Driver availability updated.", "success")
            conn.close()
            return redirect(url_for("main.admin_delivery_availability"))

    # GET: Prepare settings, metrics, and schedule matrix
    settings = {
        "reservation_timeout_hours": int(get_delivery_setting(conn, "reservation_timeout_hours", 24)),
        "payment_timeout_hours": int(get_delivery_setting(conn, "payment_timeout_hours", 48)),
        "default_slot_capacity": int(get_delivery_setting(conn, "default_slot_capacity", 3)),
        "lead_time_days": int(get_delivery_setting(conn, "lead_time_days", 1)),
        "horizon_days": int(get_delivery_setting(conn, "horizon_days", 14)),
    }

    horizon = settings["horizon_days"]
    lead_time = settings["lead_time_days"]
    default_capacity = settings["default_slot_capacity"]
    today = datetime.now().date()
    std_slots = ["Morning (08:00 - 12:00)", "Afternoon (13:00 - 17:00)"]

    trucks = conn.execute("SELECT * FROM trucks ORDER BY max_weight_kg ASC, truck_code ASC").fetchall()
    drivers = conn.execute("SELECT * FROM users WHERE role = 'driver' ORDER BY name").fetchall()
    operational_trucks = [t for t in trucks if t["status"] != "maintenance"]
    active_drivers_list = [d for d in drivers if d["is_active"] == 1]

    avail_rows = conn.execute("SELECT * FROM delivery_availability").fetchall()
    avail_map = {(r["delivery_date"], r["time_slot"]): r for r in avail_rows}

    active_orders = conn.execute(
        """
        SELECT o.id, o.order_code, o.assigned_date, o.assigned_time_slot, o.order_status, o.total_amount,
               u.name AS customer_name,
               d.truck_id, d.driver_id, t.truck_code, t.plate_number, t.vehicle_category, u_drv.name AS driver_name
        FROM orders o
        JOIN users u ON o.customer_id = u.id
        LEFT JOIN deliveries d ON o.id = d.order_id AND d.delivery_status NOT IN ('cancelled', 'delivered')
        LEFT JOIN trucks t ON d.truck_id = t.id
        LEFT JOIN users u_drv ON d.driver_id = u_drv.id
        WHERE o.order_status NOT IN ('cancelled', 'rejected', 'delivered')
          AND o.assigned_date IS NOT NULL
        ORDER BY o.assigned_date, o.assigned_time_slot
        """
    ).fetchall()

    bookings_map = {}
    for ord_row in active_orders:
        key = (ord_row["assigned_date"], ord_row["assigned_time_slot"])
        bookings_map.setdefault(key, []).append(ord_row)

    schedule_calendar = []
    total_slots = 0
    available_slots_count = 0
    booked_slots_count = 0
    blackout_slots_count = 0
    fleet_total_active = len(operational_trucks)

    for i in range(0, horizon + lead_time):
        day_d = today + timedelta(days=i)
        day_str = day_d.strftime("%Y-%m-%d")
        day_name = day_d.strftime("%A")
        is_lead_day = (i < lead_time)

        for slot_name in std_slots:
            total_slots += 1
            cfg = avail_map.get((day_str, slot_name))
            if cfg:
                is_available = bool(cfg["is_available"])
                max_capacity = cfg["max_capacity"]
                notes = cfg["notes"] or ""
            else:
                is_available = False if day_d.weekday() == 6 else True
                max_capacity = fleet_total_active or default_capacity
                notes = "Sunday - Closed" if day_d.weekday() == 6 else ""

            bookings = bookings_map.get((day_str, slot_name), [])
            booked_count = len(bookings)
            booked_truck_ids = {b["truck_id"] for b in bookings if b["truck_id"]}
            booked_driver_ids = {b["driver_id"] for b in bookings if b["driver_id"]}

            free_by_cat = {"motorcycle": 0, "pickup": 0, "l300": 0, "heavy_truck": 0}
            for t in operational_trucks:
                if t["id"] not in booked_truck_ids:
                    cat_k = (t["vehicle_category"] or "heavy_truck").lower()
                    free_by_cat[cat_k] = free_by_cat.get(cat_k, 0) + 1
            free_vehicles_count = sum(free_by_cat.values())
            free_drivers_count = max(0, len(active_drivers_list) - len(booked_driver_ids))

            if not is_available:
                remaining = 0
                status = "unavailable"
                blackout_slots_count += 1
            else:
                remaining = max(0, min(max_capacity - booked_count, free_vehicles_count, free_drivers_count))
                if remaining == 0:
                    status = "full"
                    booked_slots_count += 1
                else:
                    status = "available"
                    available_slots_count += 1

            if "(" in slot_name and slot_name.endswith(")"):
                shift_title, shift_hours = slot_name.split("(", 1)
                shift_title = f"{shift_title.strip()} Shift"
                shift_hours = shift_hours[:-1].strip()
            else:
                shift_title = slot_name
                shift_hours = ""

            schedule_calendar.append({
                "date": day_str,
                "formatted_date": day_d.strftime("%B %d, %Y"),
                "day_name": day_name,
                "time_slot": slot_name,
                "shift_title": shift_title,
                "shift_hours": shift_hours,
                "is_available": is_available,
                "max_capacity": max_capacity,
                "booked_count": booked_count,
                "remaining": remaining,
                "free_by_cat": free_by_cat,
                "free_vehicles_count": free_vehicles_count,
                "free_drivers_count": free_drivers_count,
                "notes": notes,
                "status": status,
                "is_lead_day": is_lead_day,
                "bookings": bookings,
            })

    vehicle_types = get_vehicle_types(conn, active_only=False)
    min_order_amount = get_min_online_order_amount(conn)
    conn.close()

    metrics = {
        "horizon_days": horizon,
        "total_slots": total_slots,
        "available_slots": available_slots_count,
        "full_slots": booked_slots_count,
        "blackout_slots": blackout_slots_count,
        "active_trucks": fleet_total_active,
        "total_trucks": len(trucks),
        "active_motorcycles": sum(1 for t in operational_trucks if (t["vehicle_category"] or "") == "motorcycle"),
        "total_motorcycles": sum(1 for t in trucks if (t["vehicle_category"] or "") == "motorcycle"),
        "active_pickups": sum(1 for t in operational_trucks if (t["vehicle_category"] or "") == "pickup"),
        "active_l300": sum(1 for t in operational_trucks if (t["vehicle_category"] or "") == "l300"),
        "active_heavy_trucks": sum(1 for t in operational_trucks if (t["vehicle_category"] or "heavy_truck") == "heavy_truck"),
        "active_four_wheel": sum(1 for t in operational_trucks if (t["vehicle_category"] or "heavy_truck") != "motorcycle"),
        "total_four_wheel": sum(1 for t in trucks if (t["vehicle_category"] or "heavy_truck") != "motorcycle"),
        "active_drivers": len(active_drivers_list),
        "total_drivers": len(drivers),
    }

    return render_template(
        "admin/delivery_availability.html",
        settings=settings,
        metrics=metrics,
        calendar=schedule_calendar,
        trucks=trucks,
        drivers=drivers,
        vehicle_types=vehicle_types,
        vehicle_labels=VEHICLE_CATEGORY_LABELS,
        min_order_amount=min_order_amount,
    )


@main_bp.route("/admin/customers")
@login_required("admin")
def admin_customers():
    q_search = request.args.get("q", "").strip()
    status_f = request.args.get("status", "all").strip().lower()
    conn = get_db()

    sql = """
        SELECT u.*,
               COUNT(o.id) AS total_orders,
               COUNT(o.id) AS order_count,
               COALESCE(SUM(CASE WHEN o.order_status NOT IN ('cancelled', 'rejected') THEN o.total_amount ELSE 0 END), 0) AS total_spent
        FROM users u
        LEFT JOIN orders o ON u.id = o.customer_id
        WHERE u.role = 'customer'
    """
    params = []
    if q_search:
        sql += " AND (u.name LIKE ? OR u.email LIKE ? OR u.phone LIKE ? OR u.address LIKE ?)"
        params.extend([f"%{q_search}%", f"%{q_search}%", f"%{q_search}%", f"%{q_search}%"])
    if status_f == "active":
        sql += " AND u.is_active = 1"
    elif status_f == "suspended":
        sql += " AND u.is_active = 0"
    sql += " GROUP BY u.id ORDER BY u.id DESC"

    customers = conn.execute(sql, params).fetchall()
    conn.close()
    return render_template("admin/customers.html", customers=customers, q_search=q_search, status_filter=status_f)


@main_bp.route("/admin/payments", methods=["GET", "POST"])
@login_required("admin")
def admin_payments():
    conn = get_db()

    if request.method == "POST":
        action = request.form.get("action", "")

        if action in ("confirm_payment", "verify_status"):
            payment_id = int(request.form.get("payment_id", 0))
            p_row = conn.execute(
                "SELECT p.*, o.order_code, o.customer_id, o.order_status FROM payments p JOIN orders o ON p.order_id = o.id WHERE p.id = ?",
                (payment_id,),
            ).fetchone()
            if not p_row:
                conn.close()
                flash("Payment record not found.", "danger")
                return redirect(url_for("main.admin_payments"))
            if p_row["order_status"] in ("cancelled", "rejected"):
                conn.close()
                flash("Cannot verify payment for a cancelled order.", "danger")
                return redirect(url_for("main.admin_payments"))

            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            if p_row["method"] == "cash":
                # Special COD Handling: approve arrangement without marking Paid before collection
                conn.execute(
                    """
                    UPDATE payments
                    SET payment_status = 'payment_due',
                        verified_by = ?,
                        verified_at = ?,
                        rejection_reason = NULL
                    WHERE id = ?
                    """,
                    (session["user_id"], now_str, payment_id),
                )
                if p_row["order_status"] in ("schedule_confirmed", "scheduled", "pending_payment", "pending_payment_verification", "payment_rejected"):
                    conn.execute(
                        "UPDATE orders SET order_status = 'payment_verified', rejection_reason = NULL WHERE id = ?",
                        (p_row["order_id"],),
                    )
                create_notification(
                    conn,
                    p_row["customer_id"],
                    "COD Arrangement Approved",
                    f"Cash on Delivery arrangement for order {clean_order_code(p_row['order_code'])} has been approved. Preparing warehouse dispatch.",
                    "payment",
                    p_row["order_id"],
                )
                conn.execute(
                    "UPDATE payment_attempts SET attempt_status = 'payment_due', reviewed_by = ?, reviewed_at = ? WHERE order_id = ? AND attempt_status IN ('pending', 'pending_verification', 'submitted')",
                    (session["user_id"], now_str, p_row["order_id"]),
                )
                flash(f"Cash on Delivery arrangement for Order {clean_order_code(p_row['order_code'])} approved! Order is now eligible for delivery authorization.", "success")
            else:
                # Online QR: verify actual receipt of payment
                conn.execute(
                    """
                    UPDATE payments
                    SET payment_status = 'verified',
                        verified_by = ?,
                        verified_at = ?,
                        paid_at = ?,
                        rejection_reason = NULL
                    WHERE id = ?
                    """,
                    (session["user_id"], now_str, now_str, payment_id),
                )
                if p_row["order_status"] in ("schedule_confirmed", "scheduled", "pending_payment", "pending_payment_verification", "payment_rejected"):
                    conn.execute(
                        "UPDATE orders SET order_status = 'payment_verified', rejection_reason = NULL WHERE id = ?",
                        (p_row["order_id"],),
                    )
                conn.execute(
                    "UPDATE payment_attempts SET attempt_status = 'verified', reviewed_by = ?, reviewed_at = ? WHERE order_id = ? AND attempt_status IN ('pending', 'pending_verification', 'submitted')",
                    (session["user_id"], now_str, p_row["order_id"]),
                )
                create_notification(
                    conn,
                    p_row["customer_id"],
                    "Payment Verified",
                    f"Online QR payment for order {clean_order_code(p_row['order_code'])} has been verified and confirmed.",
                    "payment",
                    p_row["order_id"],
                )
                flash(f"QR Payment for Order {clean_order_code(p_row['order_code'])} successfully verified and confirmed! Order is now eligible for delivery authorization.", "success")

            conn.commit()

        elif action == "reject_payment":
            payment_id = int(request.form.get("payment_id", 0))
            rejection_reason = request.form.get("rejection_reason", "").strip()
            if not rejection_reason:
                conn.close()
                flash("Please provide a rejection reason so the customer can correct the payment.", "warning")
                return redirect(url_for("main.admin_payments"))

            p_row = conn.execute(
                "SELECT p.*, o.order_code, o.customer_id, o.order_status FROM payments p JOIN orders o ON p.order_id = o.id WHERE p.id = ?",
                (payment_id,),
            ).fetchone()
            if not p_row:
                conn.close()
                flash("Payment record not found.", "danger")
                return redirect(url_for("main.admin_payments"))

            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            conn.execute(
                """
                UPDATE payments
                SET payment_status = 'rejected',
                    rejection_reason = ?,
                    verified_by = ?,
                    verified_at = ?
                WHERE id = ?
                """,
                (rejection_reason, session["user_id"], now_str, payment_id),
            )
            if p_row["order_status"] not in ("cancelled", "rejected", "delivered", "out_for_delivery"):
                conn.execute(
                    """
                    UPDATE orders
                    SET order_status = 'payment_rejected',
                        rejection_reason = ?
                    WHERE id = ?
                    """,
                    (rejection_reason, p_row["order_id"]),
                )
            conn.execute(
                "UPDATE payment_attempts SET attempt_status = 'rejected', rejection_reason = ?, reviewed_by = ?, reviewed_at = ? WHERE order_id = ? AND attempt_status IN ('pending', 'pending_verification', 'submitted')",
                (rejection_reason, session["user_id"], now_str, p_row["order_id"]),
            )
            create_notification(
                conn,
                p_row["customer_id"],
                "Payment Requires Attention",
                f"Payment for order {clean_order_code(p_row['order_code'])} could not be verified: {rejection_reason}. Please review and resubmit.",
                "payment",
                p_row["order_id"],
            )
            conn.commit()
            flash(f"Payment for Order {clean_order_code(p_row['order_code'])} rejected with reason: '{rejection_reason}'. Customer notified to resubmit.", "info")

        elif action == "refund_payment":
            payment_id = int(request.form.get("payment_id", 0))
            refund_note = request.form.get("refund_note", "").strip() or "Refund processed by administration"
            p_row = conn.execute(
                "SELECT p.*, o.order_code, o.customer_id, o.order_status FROM payments p JOIN orders o ON p.order_id = o.id WHERE p.id = ?",
                (payment_id,),
            ).fetchone()
            if not p_row:
                flash("Payment record not found.", "danger")
            elif p_row["payment_status"] not in ("verified", "paid"):
                flash("Only verified or paid transactions can be marked as Refunded.", "warning")
            else:
                now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                conn.execute(
                    """
                    UPDATE payments
                    SET payment_status = 'refunded',
                        verified_by = ?,
                        verified_at = ?,
                        receipt_note = COALESCE(receipt_note, '') || ?
                    WHERE id = ?
                    """,
                    (session["user_id"], now_str, f" [REFUNDED on {now_str}: {refund_note}]", payment_id),
                )
                create_notification(
                    conn,
                    p_row["customer_id"],
                    "Payment Refunded",
                    f"Payment of ₱{p_row['amount']:,.2f} for order {clean_order_code(p_row['order_code'])} has been marked as Refunded ({refund_note}).",
                    "payment",
                    p_row["order_id"],
                )
                conn.commit()
                flash(f"Payment for Order {clean_order_code(p_row['order_code'])} marked as Refunded.", "info")

        elif action == "record_cod_collected":
            payment_id = int(request.form.get("payment_id", 0))
            p_row = conn.execute(
                "SELECT p.*, o.order_code, o.customer_id, o.order_status FROM payments p JOIN orders o ON p.order_id = o.id WHERE p.id = ?",
                (payment_id,),
            ).fetchone()
            if p_row:
                now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                conn.execute(
                    """
                    UPDATE payments
                    SET payment_status = 'paid',
                        paid_at = ?,
                        collected_at = COALESCE(collected_at, ?),
                        collected_by = COALESCE(collected_by, ?),
                        verified_by = ?,
                        verified_at = ?
                    WHERE id = ?
                    """,
                    (now_str, now_str, session["user_id"], session["user_id"], now_str, payment_id),
                )
                if p_row["order_status"] in ("schedule_confirmed", "scheduled", "pending_payment", "pending_payment_verification", "payment_rejected"):
                    conn.execute(
                        "UPDATE orders SET order_status = 'payment_verified', rejection_reason = NULL WHERE id = ?",
                        (p_row["order_id"],),
                    )
                create_notification(
                    conn,
                    p_row["customer_id"],
                    "COD Payment Confirmed",
                    f"Cash on Delivery payment for order {clean_order_code(p_row['order_code'])} has been recorded as Paid.",
                    "payment",
                    p_row["order_id"],
                )
                conn.commit()
                flash(f"Cash on Delivery collection for Order {clean_order_code(p_row['order_code'])} officially confirmed as Paid.", "success")

        elif action == "record_payment":
            try:
                order_id = int(request.form.get("order_id", 0))
                amount = float(request.form.get("amount", 0))
            except (ValueError, TypeError):
                order_id = 0
                amount = 0.0
            method = request.form.get("method", "cash")
            ref = request.form.get("reference_number", "").strip() or request.form.get("reference_no", "").strip()
            status = request.form.get("status", "verified")
            notes = request.form.get("notes", "").strip()

            ord_row = conn.execute("SELECT id, customer_id, order_code, order_status, total_amount FROM orders WHERE id = ?", (order_id,)).fetchone()
            if not ord_row or amount <= 0 or method not in ("cash", "qr") or status not in ("pending", "pending_verification", "verified", "rejected", "failed", "refunded", "payment_due", "paid"):
                conn.close()
                flash("Please select a valid order, positive payment amount, and valid status.", "danger")
                return redirect(url_for("main.admin_payments"))

            existing = conn.execute("SELECT id FROM payments WHERE order_id = ?", (order_id,)).fetchone()
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            collected_by = session["user_id"] if (method == "cash" and status == "paid") else None
            collected_at = now_str if (method == "cash" and status == "paid") else None
            if existing:
                conn.execute(
                    """
                    UPDATE payments
                    SET method=?, reference_number=?, payment_status=?, receipt_note=?, amount=?, verified_by=?, verified_at=?,
                        collected_by=COALESCE(collected_by, ?), collected_at=COALESCE(collected_at, ?)
                    WHERE order_id=?
                    """,
                    (method, ref, status, notes, amount, session["user_id"], now_str, collected_by, collected_at, order_id),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO payments (order_id, method, reference_number, payment_status, receipt_note, amount, verified_by, verified_at, collected_by, collected_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (order_id, method, ref, status, notes, amount, session["user_id"], now_str, collected_by, collected_at),
                )

            if ord_row["order_status"] in ("schedule_confirmed", "scheduled", "pending_payment", "pending_payment_verification", "payment_rejected"):
                if status in ("verified", "paid") or (method == "cash" and status == "payment_due"):
                    conn.execute(
                        "UPDATE orders SET order_status = 'payment_verified', rejection_reason = NULL WHERE id = ?",
                        (order_id,),
                    )
                    create_notification(
                        conn,
                        ord_row["customer_id"],
                        "Payment Verified",
                        f"Payment for order {clean_order_code(ord_row['order_code'])} has been verified and confirmed. Ready for warehouse dispatch.",
                        "payment",
                        order_id,
                    )
                elif status == "rejected":
                    conn.execute(
                        "UPDATE orders SET order_status = 'payment_rejected' WHERE id = ?",
                        (order_id,),
                    )
            conn.commit()
            flash("Payment and receipt successfully recorded.", "success")

        elif action == "save_payment_policies":
            allow_partial = "1" if request.form.get("allow_partial_payment") in ("1", "on", "true") else "0"
            show_qr = "1" if request.form.get("show_qr_on_receipts") in ("1", "on", "true") else "0"
            save_delivery_setting(conn, "payment_allow_partial", allow_partial)
            save_delivery_setting(conn, "payment_show_qr_on_receipts", show_qr)
            conn.commit()
            conn.close()
            flash("Payment policies saved successfully.", "success")
            return redirect(url_for("main.admin_payments", section="settings"))

        elif action == "save_gcash_info":
            acct_name = request.form.get("gcash_account_name", "")
            acct_num = request.form.get("gcash_number", "")
            ok_gc, err_gc, clean_name, clean_num = validate_gcash_info(acct_name, acct_num)
            if not ok_gc:
                conn.close()
                flash(err_gc, "danger")
                return redirect(url_for("main.admin_payments", section="settings"))
            save_delivery_setting(conn, "payment_gcash_account_name", clean_name)
            save_delivery_setting(conn, "payment_gcash_number", clean_num)
            conn.commit()
            conn.close()
            flash("GCash account information updated successfully.", "success")
            return redirect(url_for("main.admin_payments", section="settings"))

        elif action == "upload_qr_image":
            qr_file = request.files.get("qr_image")
            ok_qr, qr_res = process_and_encode_qr_upload(qr_file)
            if not ok_qr:
                conn.close()
                flash(qr_res, "danger")
                return redirect(url_for("main.admin_payments", section="settings"))
            save_delivery_setting(conn, "payment_qr_image_url", qr_res)
            conn.commit()
            conn.close()
            flash("Payment QR code uploaded and updated successfully.", "success")
            return redirect(url_for("main.admin_payments", section="settings"))

        elif action == "remove_qr_image":
            save_delivery_setting(conn, "payment_qr_image_url", QR_REMOVED_SENTINEL)
            conn.commit()
            conn.close()
            flash("Payment QR code image removed.", "info")
            return redirect(url_for("main.admin_payments", section="settings"))

        elif action == "toggle_payment_method":
            method_key = request.form.get("method_key", "").strip().lower()
            cur_cfg = get_payment_settings(conn)
            if method_key == "cash":
                new_val = "0" if cur_cfg["cash_enabled"] else "1"
                if new_val == "0" and not cur_cfg["qr_enabled"]:
                    conn.close()
                    flash("At least one payment method must remain enabled for customers.", "warning")
                    return redirect(url_for("main.admin_payments", section="settings"))
                save_delivery_setting(conn, "payment_method_cash_enabled", new_val)
                lbl = "Cash on Delivery"
                state_lbl = "enabled" if new_val == "1" else "disabled"
            elif method_key == "qr":
                new_val = "0" if cur_cfg["qr_enabled"] else "1"
                if new_val == "0" and not cur_cfg["cash_enabled"]:
                    conn.close()
                    flash("At least one payment method must remain enabled for customers.", "warning")
                    return redirect(url_for("main.admin_payments", section="settings"))
                save_delivery_setting(conn, "payment_method_qr_enabled", new_val)
                lbl = "GCash / Online QR"
                state_lbl = "enabled" if new_val == "1" else "disabled"
            else:
                conn.close()
                flash("Unsupported payment method.", "danger")
                return redirect(url_for("main.admin_payments", section="settings"))
            conn.commit()
            conn.close()
            flash(f"{lbl} payment method is now {state_lbl}.", "success")
            return redirect(url_for("main.admin_payments", section="settings"))

        conn.close()
        return redirect(url_for("main.admin_payments"))

    section = request.args.get("section", "transactions").strip().lower()
    if section not in ("transactions", "settings"):
        section = "transactions"
    tab = request.args.get("tab", "awaiting")
    base_sql = """
        SELECT p.*, p.reference_number, o.order_code, o.recipient_name, o.phone AS customer_phone, o.delivery_address,
               o.total_amount AS order_total, o.order_status, o.assigned_date, o.assigned_time_slot,
               u_ver.name AS verified_by_name,
               d.id AS delivery_id, d.delivery_code, d.delivery_status,
               u_driver.name AS assigned_driver_name,
               u_col.name AS collected_by_driver_name,
               t.truck_code, t.plate_number
        FROM payments p
        JOIN orders o ON p.order_id = o.id
        LEFT JOIN deliveries d ON o.id = d.order_id
        LEFT JOIN users u_driver ON d.driver_id = u_driver.id
        LEFT JOIN users u_col ON p.collected_by = u_col.id
        LEFT JOIN users u_ver ON p.verified_by = u_ver.id
        LEFT JOIN trucks t ON d.truck_id = t.id
    """
    if tab == "awaiting":
        where = " WHERE o.order_status NOT IN ('cancelled', 'rejected') AND p.payment_status IN ('pending', 'pending_verification')"
    elif tab == "cod_due":
        where = " WHERE o.order_status NOT IN ('cancelled', 'rejected') AND p.method = 'cash' AND p.payment_status = 'payment_due'"
    elif tab == "verified":
        where = " WHERE p.payment_status IN ('verified', 'paid')"
    elif tab == "rejected":
        where = " WHERE p.payment_status IN ('rejected', 'failed', 'refunded') OR o.order_status = 'payment_rejected'"
    else:
        where = ""

    payments = conn.execute(base_sql + where + " ORDER BY p.id DESC").fetchall()

    counts = {
        "awaiting": conn.execute(
            """
            SELECT COUNT(*) FROM payments p
            JOIN orders o ON p.order_id = o.id
            WHERE o.order_status NOT IN ('cancelled', 'rejected')
              AND p.payment_status IN ('pending', 'pending_verification')
            """
        ).fetchone()[0],
        "cod_due": conn.execute(
            """
            SELECT COUNT(*) FROM payments p
            JOIN orders o ON p.order_id = o.id
            WHERE o.order_status NOT IN ('cancelled', 'rejected')
              AND p.method = 'cash'
              AND p.payment_status = 'payment_due'
            """
        ).fetchone()[0],
        "verified": conn.execute(
            """
            SELECT COUNT(*) FROM payments p
            JOIN orders o ON p.order_id = o.id
            WHERE p.payment_status IN ('verified', 'paid')
            """
        ).fetchone()[0],
        "rejected": conn.execute(
            """
            SELECT COUNT(*) FROM payments p
            JOIN orders o ON p.order_id = o.id
            WHERE p.payment_status IN ('rejected', 'failed', 'refunded') OR o.order_status = 'payment_rejected'
            """
        ).fetchone()[0],
        "all": conn.execute("SELECT COUNT(*) FROM payments").fetchone()[0],
    }

    all_orders = conn.execute(
        """
        SELECT o.id, o.order_code, o.recipient_name, o.total_amount, p.payment_status
        FROM orders o
        LEFT JOIN payments p ON o.id = p.order_id
        ORDER BY o.id DESC
        """
    ).fetchall()

    payment_settings = get_payment_settings(conn)
    conn.close()
    return render_template(
        "admin/payments.html",
        payments=payments,
        all_orders=all_orders,
        tab=tab,
        section=section,
        counts=counts,
        payment_settings=payment_settings,
    )


@main_bp.route("/admin/reports")
@login_required("admin")
def admin_reports():
    from app.services.reports_service import build_operational_reports

    conn = get_db()
    try:
        report = build_operational_reports(conn, request.args)
    except Exception:
        conn.close()
        flash("Unable to load operational reports right now. Please verify your filter parameters and try again.", "danger")
        return redirect(url_for("main.admin_dashboard"))
    conn.close()

    f = report["filters"]
    return render_template(
        "admin/reports.html",
        report=report,
        filters=f,
        kpis=report["kpis"],
        start_date=f["start_date"],
        end_date=f["end_date"],
    )


@main_bp.route("/admin/reports/export")
@login_required("admin")
def admin_reports_export():
    """Download Excel (.xls) or CSV export of filtered operational reports."""
    from app.services.reports_service import build_operational_reports, build_excel_workbook_xml

    export_fmt = (request.args.get("format") or "csv").strip().lower()
    conn = get_db()
    report = build_operational_reports(conn, request.args)
    conn.close()

    ts_tag = datetime.now().strftime("%Y%m%d_%H%M%S")
    if export_fmt in ("excel", "xls", "xlsx"):
        xml_body = build_excel_workbook_xml(report)
        filename = f"rml_operational_report_{ts_tag}.xls"
        return Response(
            xml_body,
            mimetype="application/vnd.ms-excel",
            headers={"Content-Disposition": f"attachment; filename={filename}"},
        )

    out = io.StringIO()
    writer = csv.writer(out)
    f = report["filters"]
    writer.writerow(["RML Construction Supply - Operational Reports Export"])
    writer.writerow(["Reporting Period", f["period_label"]])
    writer.writerow(["Generated At", datetime.now().strftime("%Y-%m-%d %H:%M:%S")])
    product_name = next(
        (p["name"] for p in report["products_dropdown"] if str(p["id"]) == f["product_id"]),
        "All Products",
    )
    category_name = next(
        (c["name"] for c in report["categories_dropdown"] if str(c["id"]) == f["category_id"]),
        "All Categories",
    )
    kpis = report["kpis"]
    writer.writerow(["Product Filter", product_name])
    writer.writerow(["Product Category Filter", category_name])
    writer.writerow([])
    writer.writerow(["KPI Metric", "Value"])
    writer.writerow(["Total Orders", kpis["total_orders"]])
    writer.writerow(["Pending Orders", report["pending_orders"]])
    writer.writerow(["Total Revenue (PHP)", f"{kpis['total_revenue']:.2f}"])
    writer.writerow(["Completed Orders", kpis["completed_orders"]])
    writer.writerow(["Average Order Value (PHP)", f"{kpis['avg_order_value']:.2f}"])
    writer.writerow(["Total Units Sold", kpis["total_units_sold"]])
    writer.writerow(["New Customers", report["customer_mix"]["new"]])
    writer.writerow(["Returning Customers", report["customer_mix"]["repeat"]])
    writer.writerow(["Customer Retention Rate (%)", f"{kpis['retention_rate']:.1f}"])
    writer.writerow(["Cancelled / Rejected Orders", kpis["cancelled_orders"]])
    writer.writerow([
        "Retention Basis",
        "Repeat customers with at least two non-cancelled orders divided by unique purchasing customers in the selected filters.",
    ])
    writer.writerow([])
    writer.writerow([
        "Order Code", "Customer", "Recipient", "Date Placed",
        "Order Status", "Payment Method", "Payment Status",
        "Subtotal (PHP)", "Delivery Fee (PHP)", "VAT (PHP)", "Total Amount (PHP)",
    ])
    for r in report["orders"]:
        writer.writerow([
            clean_order_code(r["order_code"]),
            r["customer_name"],
            r["recipient_name"],
            r["created_at"],
            r["order_status"],
            r["payment_method"] or "unselected",
            r["payment_status"] or "unpaid",
            f"{float(r['subtotal'] or 0):.2f}",
            f"{float(r['delivery_fee'] or 0):.2f}",
            f"{float(r['vat_amount'] or 0):.2f}",
            f"{float(r['total_amount'] or 0):.2f}",
        ])

    filename = f"rml_operations_report_{ts_tag}.csv"
    return Response(
        out.getvalue(),
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


@main_bp.route("/admin/access", methods=["GET", "POST"])
@login_required("admin")
def admin_access():
    conn = get_db()
    current_admin_id = session.get("user_id")
    current_admin_name = session.get("user_name", "Admin")

    if request.method == "POST":
        action = request.form.get("action")
        target_tab = request.form.get("target_tab", "accounts")

        if action == "add_staff":
            name = request.form.get("name", "").strip()
            role = request.form.get("role", "driver")
            staff_id = request.form.get("staff_id", "").strip()
            email = request.form.get("email", "").strip().lower()
            phone = request.form.get("phone", "").strip()
            password = request.form.get("password", "").strip()

            if role not in ("admin", "driver", "staff"):
                role = "driver"

            if not name or not email or not password or len(password) < 6:
                flash("Full name, email address, and a password of at least 6 characters are required.", "warning")
            elif not validate_email_format(email):
                flash("Please enter a valid email address.", "danger")
            else:
                if phone:
                    ok_ph, clean_ph = validate_ph_phone(phone)
                    if not ok_ph:
                        flash("Please enter a valid Philippine mobile number (e.g., 09171234567).", "warning")
                        conn.close()
                        return redirect(url_for("main.admin_access", tab="accounts"))
                    phone = clean_ph

                if not staff_id:
                    prefix = "RML-ADM" if role == "admin" else "RML-DRV"
                    while True:
                        cand = f"{prefix}-{random.randint(100, 999)}"
                        if not conn.execute("SELECT id FROM users WHERE staff_id = ?", (cand,)).fetchone():
                            staff_id = cand
                            break

                # Ensure unique staff_id and email
                existing = conn.execute("SELECT id FROM users WHERE staff_id = ? OR LOWER(email) = ?", (staff_id, email)).fetchone()
                if existing:
                    flash(f"Staff ID '{staff_id}' or Email '{email}' is already in use.", "danger")
                else:
                    conn.execute(
                        "INSERT INTO users (staff_id, name, email, phone, password_hash, role, is_active, is_verified) VALUES (?, ?, ?, ?, ?, ?, 1, 1)",
                        (staff_id, name, email, phone, generate_password_hash(password), role),
                    )
                    conn.commit()
                    new_u = conn.execute("SELECT * FROM users WHERE staff_id = ?", (staff_id,)).fetchone()
                    log_access_event(
                        conn,
                        "Staff Account Created",
                        new_u,
                        current_admin_id,
                        current_admin_name,
                        f"Created {role.title()} account '{name}' ({staff_id}) with temporary password.",
                    )
                    conn.commit()
                    flash(f"Created {role.title()} account for {name} ({staff_id}) successfully.", "success")
                    target_tab = "accounts"

        elif action == "edit_user":
            try:
                uid = int(request.form.get("user_id", 0))
            except (ValueError, TypeError):
                uid = 0
            name = request.form.get("name", "").strip()
            email = request.form.get("email", "").strip().lower()
            phone = request.form.get("phone", "").strip()
            address = request.form.get("address", "").strip()
            staff_id = request.form.get("staff_id", "").strip()
            new_password = request.form.get("new_password", "").strip()

            u = conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
            if not u:
                flash("User account not found.", "danger")
            elif not name or not email or not validate_email_format(email):
                flash("Valid name and email address are required.", "warning")
            else:
                if phone:
                    ok_ph, clean_ph = validate_ph_phone(phone)
                    if not ok_ph:
                        flash("Please enter a valid Philippine mobile number (e.g., 09171234567).", "warning")
                        conn.close()
                        return redirect(url_for("main.admin_access", tab="accounts"))
                    phone = clean_ph

                dup_email = conn.execute("SELECT id FROM users WHERE LOWER(email) = ? AND id != ?", (email, uid)).fetchone()
                dup_staff = (
                    conn.execute("SELECT id FROM users WHERE staff_id = ? AND id != ?", (staff_id, uid)).fetchone()
                    if staff_id else None
                )
                if dup_email:
                    flash(f"Email '{email}' is already assigned to another account.", "danger")
                elif dup_staff:
                    flash(f"Staff ID '{staff_id}' is already assigned to another account.", "danger")
                elif new_password and len(new_password) < 6:
                    flash("New password must be at least 6 characters.", "warning")
                else:
                    effective_staff_id = staff_id if u["role"] in ("admin", "driver", "staff") and staff_id else u["staff_id"]
                    if new_password:
                        conn.execute(
                            "UPDATE users SET name = ?, email = ?, phone = ?, address = ?, staff_id = ?, password_hash = ?, failed_login_attempts = 0, locked_until = NULL WHERE id = ?",
                            (name, email, phone, address, effective_staff_id, generate_password_hash(new_password), uid),
                        )
                    else:
                        conn.execute(
                            "UPDATE users SET name = ?, email = ?, phone = ?, address = ?, staff_id = ? WHERE id = ?",
                            (name, email, phone, address, effective_staff_id, uid),
                        )
                    if uid == current_admin_id:
                        session["user_name"] = name
                    conn.commit()
                    log_access_event(
                        conn,
                        "Account Updated",
                        u,
                        current_admin_id,
                        current_admin_name,
                        f"Updated account details for '{name}' ({email})" + (" including password reset." if new_password else "."),
                    )
                    conn.commit()
                    flash(f"Account information for '{name}' updated successfully.", "success")
            target_tab = "accounts"

        elif action == "update_role":
            uid = int(request.form.get("user_id", 0))
            new_role = request.form.get("role", "driver")

            # Self-demotion protection: prevent admins from locking themselves out
            if uid == current_admin_id and new_role != "admin":
                flash("Protection active: Administrators cannot remove their own administrative privileges.", "danger")
                target_tab = "roles"
            elif new_role not in ("admin", "driver", "staff"):
                flash("Invalid role selection.", "danger")
                target_tab = "roles"
            else:
                u = conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
                if u:
                    old_role = u["role"]
                    if old_role != new_role:
                        conn.execute("UPDATE users SET role = ? WHERE id = ?", (new_role, uid))
                        conn.commit()
                        log_access_event(
                            conn,
                            "Role Updated",
                            u,
                            current_admin_id,
                            current_admin_name,
                            f"Role changed from {old_role.title()} to {new_role.title()}.",
                        )
                        conn.commit()
                        flash(f"Role for {u['name']} successfully changed to {new_role.title()}.", "success")
                    else:
                        flash(f"{u['name']} is already assigned the {new_role.title()} role.", "info")
                else:
                    flash("User account not found.", "danger")
                target_tab = "roles"

        elif action == "toggle_active":
            uid = int(request.form.get("user_id", 0))
            explicit_status = request.form.get("status")  # Optional: 'active' or 'suspended'

            # Self-lockout protection: prevent administrator from suspending their own active session
            if uid == current_admin_id:
                flash("Protection active: You cannot suspend your own active administrator account.", "danger")
                target_tab = "accounts"
            else:
                u = conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
                if u:
                    if explicit_status == "suspended":
                        new_status = 0
                    elif explicit_status == "active":
                        new_status = 1
                    else:
                        new_status = 0 if u["is_active"] == 1 else 1

                    conn.execute("UPDATE users SET is_active = ? WHERE id = ?", (new_status, uid))
                    conn.commit()

                    status_label = "Active" if new_status == 1 else "Suspended"
                    action_name = "Account Activated" if new_status == 1 else "Account Suspended"
                    log_access_event(
                        conn,
                        action_name,
                        u,
                        current_admin_id,
                        current_admin_name,
                        f"Account status set to {status_label} by administrator.",
                    )
                    conn.commit()
                    flash(f"Account for {u['name']} is now {status_label}.", "success" if new_status == 1 else "warning")
                else:
                    flash("User account not found.", "danger")
                target_tab = "accounts"

        conn.close()
        return redirect(url_for("main.admin_access", tab=target_tab))

    # GET Request: Fetch users and compute stats
    active_tab = request.args.get("tab", "accounts")
    search_q = request.args.get("search", "").strip()
    role_f = request.args.get("role_filter", "all").strip().lower()
    status_f = request.args.get("status_filter", "all").strip().lower()

    # Query enriched users with order and delivery metrics
    users_query = """
        SELECT u.*,
               (SELECT COUNT(*) FROM orders WHERE customer_id = u.id) AS order_count,
               (SELECT COALESCE(SUM(total_amount), 0) FROM orders WHERE customer_id = u.id AND order_status NOT IN ('cancelled', 'rejected')) AS total_spent,
               (SELECT COUNT(*) FROM deliveries WHERE driver_id = u.id) AS delivery_count,
               (SELECT COUNT(*) FROM deliveries WHERE driver_id = u.id AND delivery_status = 'delivered') AS completed_deliveries
        FROM users u
        ORDER BY 
            CASE WHEN u.role = 'admin' THEN 1 WHEN u.role = 'driver' THEN 2 ELSE 3 END,
            u.id ASC
    """
    all_users = conn.execute(users_query).fetchall()

    # Apply backend filters if requested
    filtered_users = []
    for u in all_users:
        # Search match
        if search_q:
            q_lower = search_q.lower()
            u_id_str = str(u["id"])
            staff_id_str = (u["staff_id"] or "").lower()
            name_str = (u["name"] or "").lower()
            email_str = (u["email"] or "").lower()
            phone_str = (u["phone"] or "").lower()
            if not (q_lower in name_str or q_lower in email_str or q_lower in phone_str or q_lower in staff_id_str or q_lower in u_id_str):
                continue

        # Role match
        if role_f and role_f != "all":
            if u["role"].lower() != role_f:
                continue

        # Status match
        if status_f and status_f != "all":
            if status_f == "active" and u["is_active"] != 1:
                continue
            if status_f == "suspended" and u["is_active"] != 0:
                continue

        filtered_users.append(u)

    # Calculate statistics across all accounts
    stats = {
        "total": len(all_users),
        "admin": sum(1 for u in all_users if u["role"] == "admin"),
        "driver": sum(1 for u in all_users if u["role"] == "driver"),
        "customer": sum(1 for u in all_users if u["role"] == "customer"),
        "active": sum(1 for u in all_users if u["is_active"] == 1),
        "suspended": sum(1 for u in all_users if u["is_active"] == 0),
    }

    staff_users = [u for u in all_users if u["role"] in ("admin", "driver", "staff")]

    # Fetch real access logs
    access_logs = conn.execute(
        """
        SELECT * FROM access_logs ORDER BY id DESC LIMIT 100
        """
    ).fetchall()

    conn.close()

    return render_template(
        "admin/access.html",
        users=filtered_users,
        all_users=all_users,
        staff_users=staff_users,
        access_logs=access_logs,
        stats=stats,
        active_tab=active_tab,
        search_query=search_q,
        role_filter=role_f,
        status_filter=status_f,
    )

