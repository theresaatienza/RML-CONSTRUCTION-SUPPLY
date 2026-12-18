from datetime import datetime
import math
import random
from flask import flash, jsonify, redirect, render_template, request, session, url_for

from app.models import get_db, create_notification
from app.routes import main_bp
from app.services import (
    RML_DEPOT_ADDRESS,
    RML_DEPOT_LAT,
    RML_DEPOT_LNG,
    RML_DEPOT_NAME,
    fetch_osrm_route,
    haversine_distance_km,
    is_gps_stale,
    resolve_delivery_coords,
)
from app.services.scheduling_service import validate_status_transition
from app.utils import clean_order_code, login_required


ACTIVE_CUSTOMER_DISPATCH_DELIV_STATUSES = ("loading", "en_route")
ACTIVE_CUSTOMER_DISPATCH_ORDER_STATUSES = ("out_for_delivery", "in_transit")


def _is_customer_live_gps_visible(delivery_status, order_status=None):
    """Return True only when a customer's order is actively dispatched and live vehicle tracking applies."""
    d_st = (delivery_status or "").strip().lower()
    o_st = (order_status or "").strip().lower()
    return d_st in ACTIVE_CUSTOMER_DISPATCH_DELIV_STATUSES or o_st in ACTIVE_CUSTOMER_DISPATCH_ORDER_STATUSES


@main_bp.route("/api/gps/update", methods=["POST"])
@main_bp.route("/api/gps/update/<int:delivery_id>", methods=["POST"])
@login_required(("driver", "admin"))
def api_gps_update(delivery_id=None):
    """Receive driver GPS coordinates and update active delivery location."""
    data = request.get_json(silent=True) or request.form or {}
    del_id = delivery_id or data.get("delivery_id")
    lat = data.get("lat")
    lng = data.get("lng")
    accuracy = data.get("accuracy")
    start_transit = data.get("start_transit")

    if not del_id or lat is None or lng is None:
        return jsonify({"ok": False, "error": "Missing coordinates or delivery ID"}), 400

    try:
        lat_f = float(lat)
        lng_f = float(lng)
        acc_f = float(accuracy) if accuracy is not None else 10.0
        del_id = int(del_id)
    except (ValueError, TypeError):
        return jsonify({"ok": False, "error": "Invalid coordinates or delivery ID format"}), 400

    if not (-90.0 <= lat_f <= 90.0 and -180.0 <= lng_f <= 180.0):
        return jsonify({"ok": False, "error": "Coordinates out of range"}), 400

    conn = get_db()
    deliv = conn.execute(
        """
        SELECT d.*, o.customer_id, o.order_code
        FROM deliveries d
        JOIN orders o ON d.order_id = o.id
        WHERE d.id = ?
        """,
        (del_id,),
    ).fetchone()

    if not deliv:
        conn.close()
        return jsonify({"ok": False, "error": "Delivery not found"}), 404

    # Security: Driver can only update their assigned delivery
    current_user_id = session.get("user_id")
    user_role = session.get("role")
    if user_role != "admin" and deliv["driver_id"] != current_user_id:
        conn.close()
        return jsonify({"ok": False, "error": "Unauthorized: You are not assigned to this delivery"}), 403

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    new_status = deliv["delivery_status"]

    # Auto-transition to en_route if start_transit requested or if authorized and starting movement
    if deliv["delivery_status"] not in ("delivered", "cancelled") and (start_transit or (new_status in ("assigned", "authorized", "loading") and start_transit)):
        new_status = "en_route"
        conn.execute("UPDATE deliveries SET delivery_status = 'en_route' WHERE id = ?", (del_id,))
        conn.execute("UPDATE orders SET order_status = 'out_for_delivery' WHERE id = ?", (deliv["order_id"],))
        if deliv["truck_id"]:
            conn.execute("UPDATE trucks SET status = 'in_transit' WHERE id = ? AND status != 'maintenance'", (deliv["truck_id"],))
        create_notification(
            conn,
            deliv["customer_id"],
            "Out for Delivery",
            f"Delivery truck has departed from Lipa Yard with materials for order {clean_order_code(deliv['order_code'])}. Live GPS tracking is active.",
            "delivery",
            deliv["order_id"],
        )

    # Update delivery coordinates & tracking active flag
    conn.execute(
        """
        UPDATE deliveries
        SET current_lat = ?, current_lng = ?, last_gps_update = ?, tracking_active = 1
        WHERE id = ?
        """,
        (lat_f, lng_f, now_str, del_id),
    )

    # Insert historical breadcrumb in delivery_locations
    driver_id = deliv["driver_id"] or current_user_id
    if driver_id:
        conn.execute(
            """
            INSERT INTO delivery_locations (delivery_id, driver_id, latitude, longitude, accuracy, recorded_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (del_id, driver_id, lat_f, lng_f, acc_f, now_str),
        )
    conn.commit()
    conn.close()

    return jsonify({
        "ok": True,
        "delivery_id": del_id,
        "lat": lat_f,
        "lng": lng_f,
        "accuracy": acc_f,
        "delivery_status": new_status,
        "last_gps_update": now_str,
    })


@main_bp.route("/api/gps/stop-tracking/<int:delivery_id>", methods=["POST"])
@login_required(("driver", "admin"))
def api_gps_stop_tracking(delivery_id):
    """Stop live GPS tracking session for a delivery."""
    conn = get_db()
    deliv = conn.execute("SELECT * FROM deliveries WHERE id = ?", (delivery_id,)).fetchone()
    if not deliv:
        conn.close()
        return jsonify({"ok": False, "error": "Delivery not found"}), 404

    if session.get("role") != "admin" and deliv["driver_id"] != session.get("user_id"):
        conn.close()
        return jsonify({"ok": False, "error": "Unauthorized"}), 403

    conn.execute("UPDATE deliveries SET tracking_active = 0 WHERE id = ?", (delivery_id,))
    conn.commit()
    conn.close()
    return jsonify({"ok": True, "delivery_id": delivery_id, "tracking_active": False})


@main_bp.route("/api/gps/track/<int:delivery_id>")
@login_required(("customer", "driver", "admin", "staff"))
def api_gps_track(delivery_id):
    """Role-filtered live tracking payload for a delivery."""
    conn = get_db()
    row = conn.execute(
        """
        SELECT d.*,
               u.name AS driver_name, u.phone AS driver_phone,
               t.truck_code, t.plate_number, t.capacity AS truck_capacity,
               o.id AS order_id, o.order_code, o.order_status, o.recipient_name,
               o.phone AS recipient_phone, o.delivery_address, o.special_instructions,
               o.assigned_date, o.assigned_time_slot, o.customer_id
        FROM deliveries d
        JOIN orders o ON d.order_id = o.id
        LEFT JOIN users u ON d.driver_id = u.id
        LEFT JOIN trucks t ON d.truck_id = t.id
        WHERE d.id = ?
        """,
        (delivery_id,),
    ).fetchone()

    if not row:
        conn.close()
        return jsonify({"ok": False, "error": "Delivery not found"}), 404

    # Strict explicit RBAC & ownership enforcement
    role = session.get("role")
    user_id = session.get("user_id")
    if role == "customer":
        if row["customer_id"] != user_id:
            conn.close()
            return jsonify({"ok": False, "error": "Unauthorized"}), 403
    elif role == "driver":
        if row["driver_id"] != user_id:
            conn.close()
            return jsonify({"ok": False, "error": "Unauthorized"}), 403
    elif role not in ("admin", "staff"):
        conn.close()
        return jsonify({"ok": False, "error": "Unauthorized"}), 403

    # Resolve destination coordinates in-memory (no DB mutation on GET)
    dest_lat = row["dest_lat"]
    dest_lng = row["dest_lng"]
    if not dest_lat or not dest_lng:
        dest_lat, dest_lng = resolve_delivery_coords(row["delivery_address"])

    cur_lat = row["current_lat"] if row["current_lat"] is not None else RML_DEPOT_LAT
    cur_lng = row["current_lng"] if row["current_lng"] is not None else RML_DEPOT_LNG
    stale = is_gps_stale(row["last_gps_update"], row["delivery_status"])

    if role == "customer":
        conn.close()
        live_visible = _is_customer_live_gps_visible(row["delivery_status"], row["order_status"])
        return jsonify({
            "ok": True,
            "delivery": {
                "id": row["id"],
                "delivery_code": row["delivery_code"],
                "delivery_status": row["delivery_status"],
                "tracking_active": bool(row["tracking_active"]) if live_visible else False,
                "current_lat": cur_lat if live_visible else None,
                "current_lng": cur_lng if live_visible else None,
                "last_gps_update": row["last_gps_update"] if live_visible else None,
                "is_stale": stale if live_visible else False,
                "dest_lat": dest_lat if live_visible else None,
                "dest_lng": dest_lng if live_visible else None,
                "depot_lat": RML_DEPOT_LAT,
                "depot_lng": RML_DEPOT_LNG,
                "depot_name": RML_DEPOT_NAME,
                "driver_name": row["driver_name"] or None,
                "truck_code": row["truck_code"] or None,
                "order_id": row["order_id"],
                "order_code": clean_order_code(row["order_code"]),
                "order_status": row["order_status"],
                "assigned_date": row["assigned_date"],
                "assigned_time_slot": row["assigned_time_slot"],
            },
        })

    # Fetch recent breadcrumbs from delivery_locations for assigned driver / admin
    breadcrumbs_rows = conn.execute(
        """
        SELECT latitude, longitude, accuracy, recorded_at
        FROM delivery_locations
        WHERE delivery_id = ?
        ORDER BY id DESC
        LIMIT 40
        """,
        (delivery_id,),
    ).fetchall()
    conn.close()

    breadcrumbs = [
        {"lat": b["latitude"], "lng": b["longitude"], "accuracy": b["accuracy"], "recorded_at": b["recorded_at"]}
        for b in reversed(breadcrumbs_rows)
    ]

    delivery_payload = {
        "id": row["id"],
        "delivery_code": row["delivery_code"],
        "delivery_status": row["delivery_status"],
        "tracking_active": bool(row["tracking_active"]),
        "current_lat": cur_lat,
        "current_lng": cur_lng,
        "last_gps_update": row["last_gps_update"],
        "is_stale": stale,
        "dest_lat": dest_lat,
        "dest_lng": dest_lng,
        "depot_lat": RML_DEPOT_LAT,
        "depot_lng": RML_DEPOT_LNG,
        "depot_name": RML_DEPOT_NAME,
        "depot_address": RML_DEPOT_ADDRESS,
        "driver_name": row["driver_name"] or None,
        "truck_code": row["truck_code"] or None,
        "plate_number": row["plate_number"] or None,
        "order_id": row["order_id"],
        "order_code": clean_order_code(row["order_code"]),
        "order_status": row["order_status"],
        "recipient_name": row["recipient_name"],
        "delivery_address": row["delivery_address"],
        "assigned_date": row["assigned_date"],
        "assigned_time_slot": row["assigned_time_slot"],
    }
    if role == "driver":
        is_completed_or_cancelled = row["delivery_status"] in ("delivered", "cancelled")
        delivery_payload["recipient_phone"] = "" if is_completed_or_cancelled else (row["recipient_phone"] or "")
    else:
        delivery_payload["driver_phone"] = row["driver_phone"] or None
        delivery_payload["recipient_phone"] = row["recipient_phone"] or ""

    return jsonify({
        "ok": True,
        "delivery": delivery_payload,
        "breadcrumbs": breadcrumbs,
    })


@main_bp.route("/api/gps/location/<int:order_id>")
@login_required(("customer", "driver", "admin", "staff"))
def api_gps_order_location(order_id):
    """Customer & driver polling endpoint for an order's delivery location."""
    conn = get_db()
    row = conn.execute(
        """
        SELECT d.id, d.delivery_code, d.delivery_status, d.current_lat, d.current_lng, d.last_gps_update,
               d.dest_lat, d.dest_lng, d.tracking_active, d.driver_id,
               u.name AS driver_name,
               t.truck_code, t.plate_number,
               o.id AS order_id, o.order_code, o.order_status, o.delivery_address, o.customer_id
        FROM deliveries d
        JOIN orders o ON d.order_id = o.id
        LEFT JOIN users u ON d.driver_id = u.id
        LEFT JOIN trucks t ON d.truck_id = t.id
        WHERE d.order_id = ?
        """,
        (order_id,),
    ).fetchone()
    conn.close()

    if not row:
        return jsonify({"ok": False, "error": "No delivery registered for this order"}), 404

    role = session.get("role")
    user_id = session.get("user_id")
    if role == "customer":
        if row["customer_id"] != user_id:
            return jsonify({"ok": False, "error": "Unauthorized"}), 403
    elif role == "driver":
        if row["driver_id"] != user_id:
            return jsonify({"ok": False, "error": "Unauthorized"}), 403
    elif role not in ("admin", "staff"):
        return jsonify({"ok": False, "error": "Unauthorized"}), 403

    stale = is_gps_stale(row["last_gps_update"], row["delivery_status"])

    if role == "customer":
        live_visible = _is_customer_live_gps_visible(row["delivery_status"], row["order_status"])
        lat_val = row["current_lat"] if live_visible else None
        lng_val = row["current_lng"] if live_visible else None
        return jsonify({
            "ok": True,
            "delivery_id": row["id"],
            "delivery_code": row["delivery_code"],
            "delivery_status": row["delivery_status"],
            "lat": lat_val,
            "lng": lng_val,
            "has_gps_location": bool(live_visible and lat_val is not None and lng_val is not None),
            "last_gps_update": row["last_gps_update"] if live_visible else None,
            "is_stale": stale if live_visible else False,
            "tracking_active": bool(row["tracking_active"]) if live_visible else False,
            "depot_lat": RML_DEPOT_LAT,
            "depot_lng": RML_DEPOT_LNG,
            "dest_lat": row["dest_lat"] if live_visible else None,
            "dest_lng": row["dest_lng"] if live_visible else None,
            "driver_name": row["driver_name"],
            "truck_code": row["truck_code"],
        })

    return jsonify({
        "ok": True,
        "delivery_id": row["id"],
        "delivery_code": row["delivery_code"],
        "delivery_status": row["delivery_status"],
        "lat": row["current_lat"],
        "lng": row["current_lng"],
        "has_gps_location": row["current_lat"] is not None and row["current_lng"] is not None,
        "last_gps_update": row["last_gps_update"],
        "is_stale": stale,
        "tracking_active": bool(row["tracking_active"]),
        "depot_lat": RML_DEPOT_LAT,
        "depot_lng": RML_DEPOT_LNG,
        "dest_lat": row["dest_lat"],
        "dest_lng": row["dest_lng"],
        "driver_name": row["driver_name"],
        "truck_code": row["truck_code"],
        "plate_number": row["plate_number"],
    })


@main_bp.route("/api/gps/delivery/<int:delivery_id>")
@login_required(("customer", "driver", "admin", "staff"))
def api_gps_get(delivery_id):
    conn = get_db()
    row = conn.execute(
        """
        SELECT d.id, d.delivery_code, d.delivery_status, d.current_lat, d.current_lng, d.last_gps_update,
               d.dest_lat, d.dest_lng, d.tracking_active, d.driver_id,
               u.name AS driver_name, t.truck_code, t.plate_number,
               o.order_code, o.order_status, o.delivery_address, o.customer_id
        FROM deliveries d
        LEFT JOIN users u ON d.driver_id = u.id
        LEFT JOIN trucks t ON d.truck_id = t.id
        LEFT JOIN orders o ON d.order_id = o.id
        WHERE d.id = ?
        """,
        (delivery_id,),
    ).fetchone()
    conn.close()
    if not row:
        return jsonify({"ok": False, "error": "Not found"}), 404
    role = session.get("role")
    uid = session.get("user_id")
    if role == "customer":
        if row["customer_id"] != uid:
            return jsonify({"ok": False, "error": "Unauthorized"}), 403
        live_visible = _is_customer_live_gps_visible(row["delivery_status"], row["order_status"])
        return jsonify({
            "id": row["id"],
            "delivery_code": row["delivery_code"],
            "delivery_status": row["delivery_status"],
            "current_lat": row["current_lat"] if live_visible else None,
            "current_lng": row["current_lng"] if live_visible else None,
            "last_gps_update": row["last_gps_update"] if live_visible else None,
            "dest_lat": row["dest_lat"] if live_visible else None,
            "dest_lng": row["dest_lng"] if live_visible else None,
            "tracking_active": bool(row["tracking_active"]) if live_visible else False,
            "driver_name": row["driver_name"],
            "truck_code": row["truck_code"],
            "order_code": clean_order_code(row["order_code"]),
        })
    elif role == "driver":
        if row["driver_id"] != uid:
            return jsonify({"ok": False, "error": "Unauthorized"}), 403
        return jsonify({
            "id": row["id"],
            "delivery_code": row["delivery_code"],
            "delivery_status": row["delivery_status"],
            "current_lat": row["current_lat"],
            "current_lng": row["current_lng"],
            "last_gps_update": row["last_gps_update"],
            "dest_lat": row["dest_lat"],
            "dest_lng": row["dest_lng"],
            "tracking_active": bool(row["tracking_active"]),
            "driver_name": row["driver_name"],
            "truck_code": row["truck_code"],
            "plate_number": row["plate_number"],
            "order_code": clean_order_code(row["order_code"]),
            "delivery_address": row["delivery_address"],
        })
    elif role not in ("admin", "staff"):
        return jsonify({"ok": False, "error": "Unauthorized"}), 403

    return jsonify({
        "id": row["id"],
        "delivery_code": row["delivery_code"],
        "delivery_status": row["delivery_status"],
        "current_lat": row["current_lat"],
        "current_lng": row["current_lng"],
        "last_gps_update": row["last_gps_update"],
        "dest_lat": row["dest_lat"],
        "dest_lng": row["dest_lng"],
        "tracking_active": bool(row["tracking_active"]),
        "driver_id": row["driver_id"],
        "driver_name": row["driver_name"],
        "truck_code": row["truck_code"],
        "plate_number": row["plate_number"],
        "order_code": clean_order_code(row["order_code"]),
        "delivery_address": row["delivery_address"],
    })


@main_bp.route("/api/gps/fleet")
@login_required("admin")
def api_gps_fleet():
    """Admin endpoint to get live locations of active deliveries across the fleet without exposing personal driver phones."""
    conn = get_db()
    rows = conn.execute(
        """
        SELECT d.id, d.delivery_code, d.delivery_status, d.current_lat, d.current_lng, d.last_gps_update,
               d.dest_lat, d.dest_lng, d.tracking_active,
               u.name AS driver_name,
               t.truck_code, t.plate_number,
               o.id AS order_id, o.order_code, o.recipient_name, o.delivery_address
        FROM deliveries d
        LEFT JOIN users u ON d.driver_id = u.id
        LEFT JOIN trucks t ON d.truck_id = t.id
        LEFT JOIN orders o ON d.order_id = o.id
        WHERE d.delivery_status != 'cancelled'
          AND COALESCE(o.order_status, '') NOT IN ('cancelled', 'rejected')
        ORDER BY
            CASE
                WHEN d.delivery_status = 'en_route' THEN 1
                WHEN d.delivery_status = 'loading' THEN 2
                WHEN d.delivery_status = 'authorized' THEN 3
                WHEN d.delivery_status = 'assigned' THEN 4
                ELSE 5
            END,
            d.id DESC
        LIMIT 25
        """
    ).fetchall()
    conn.close()

    result = []
    for r in rows:
        dest_lat = r["dest_lat"]
        dest_lng = r["dest_lng"]
        if not dest_lat or not dest_lng:
            dest_lat, dest_lng = resolve_delivery_coords(r["delivery_address"])
        result.append({
            "id": r["id"],
            "delivery_code": r["delivery_code"],
            "delivery_status": r["delivery_status"],
            "current_lat": r["current_lat"],
            "current_lng": r["current_lng"],
            "last_gps_update": r["last_gps_update"],
            "dest_lat": dest_lat,
            "dest_lng": dest_lng,
            "tracking_active": bool(r["tracking_active"]),
            "driver_name": r["driver_name"],
            "truck_code": r["truck_code"],
            "plate_number": r["plate_number"],
            "order_id": r["order_id"],
            "order_code": clean_order_code(r["order_code"]),
            "recipient_name": r["recipient_name"],
            "is_stale": is_gps_stale(r["last_gps_update"], r["delivery_status"]),
            "depot_lat": RML_DEPOT_LAT,
            "depot_lng": RML_DEPOT_LNG,
        })

    return jsonify(result)


@main_bp.route("/api/gps/route-osrm", methods=["GET", "POST"])
@login_required(("customer", "driver", "admin", "staff"))
def api_gps_route_osrm():
    """Calculate driving route and road geometry between two points within service bounds using OSRM."""
    args = request.get_json(silent=True) or request.args or request.form or {}
    if args.get("dest_lat") is None or args.get("dest_lng") is None:
        return jsonify({"ok": False, "error": "Destination coordinates are required"}), 400
    try:
        start_lat = float(args.get("start_lat", RML_DEPOT_LAT))
        start_lng = float(args.get("start_lng", RML_DEPOT_LNG))
        dest_lat = float(args.get("dest_lat"))
        dest_lng = float(args.get("dest_lng"))
    except (ValueError, TypeError):
        return jsonify({"ok": False, "error": "Invalid start or destination coordinates"}), 400

    if not all(math.isfinite(v) for v in (start_lat, start_lng, dest_lat, dest_lng)):
        return jsonify({"ok": False, "error": "Coordinates must be finite numbers"}), 400
    if not (4.0 <= start_lat <= 22.0 and 116.0 <= start_lng <= 127.0 and 4.0 <= dest_lat <= 22.0 and 116.0 <= dest_lng <= 127.0):
        return jsonify({"ok": False, "error": "Coordinates outside Philippine service bounds"}), 400

    route_data = fetch_osrm_route(start_lat, start_lng, dest_lat, dest_lng)
    return jsonify(route_data)


@main_bp.route("/api/gps/simulate/<int:delivery_id>", methods=["POST"])
@login_required("strict_admin")
def api_gps_simulate(delivery_id):
    """
    Admin-only GPS vehicle simulation step from current position towards delivery destination.
    Updates deliveries and records in delivery_locations history table.
    """
    conn = get_db()
    deliv = conn.execute(
        """
        SELECT d.*, o.delivery_address, o.order_code, o.customer_id
        FROM deliveries d
        JOIN orders o ON d.order_id = o.id
        WHERE d.id = ?
        """,
        (delivery_id,),
    ).fetchone()

    if not deliv:
        conn.close()
        return jsonify({"ok": False, "error": "Delivery not found"}), 404

    cur_lat = deliv["current_lat"] or RML_DEPOT_LAT
    cur_lng = deliv["current_lng"] or RML_DEPOT_LNG

    dest_lat = deliv["dest_lat"]
    dest_lng = deliv["dest_lng"]
    if not dest_lat or not dest_lng:
        dest_lat, dest_lng = resolve_delivery_coords(deliv["delivery_address"])
        conn.execute("UPDATE deliveries SET dest_lat = ?, dest_lng = ? WHERE id = ?", (dest_lat, dest_lng, delivery_id))

    # Vector movement step towards destination (approx 150m - 250m step)
    d_lat = dest_lat - cur_lat
    d_lng = dest_lng - cur_lng
    dist = math.sqrt(d_lat * d_lat + d_lng * d_lng)

    if dist < 0.0008:
        # Reached destination!
        next_lat = dest_lat
        next_lng = dest_lng
        arrived = True
    else:
        step_factor = min(0.12, 0.0018 / max(dist, 0.0001))
        # Add slight road jitter
        jitter_lat = random.uniform(-0.00015, 0.00015)
        jitter_lng = random.uniform(-0.00015, 0.00015)
        next_lat = round(cur_lat + (d_lat * step_factor) + jitter_lat, 5)
        next_lng = round(cur_lng + (d_lng * step_factor) + jitter_lng, 5)
        arrived = False

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    new_status = deliv["delivery_status"]

    if new_status in ("assigned", "authorized", "loading"):
        new_status = "en_route"
        conn.execute("UPDATE deliveries SET delivery_status = 'en_route' WHERE id = ?", (delivery_id,))
        conn.execute("UPDATE orders SET order_status = 'out_for_delivery' WHERE id = ?", (deliv["order_id"],))
        create_notification(
            conn,
            deliv["customer_id"],
            "Out for Delivery",
            f"Delivery truck is now en route with your materials for order {clean_order_code(deliv['order_code'])}. Live GPS tracking is active.",
            "delivery",
            deliv["order_id"],
        )

    conn.execute(
        """
        UPDATE deliveries
        SET current_lat = ?, current_lng = ?, last_gps_update = ?, tracking_active = 1
        WHERE id = ?
        """,
        (next_lat, next_lng, now_str, delivery_id),
    )

    driver_id = deliv["driver_id"] or session.get("user_id")
    if driver_id:
        conn.execute(
            """
            INSERT INTO delivery_locations (delivery_id, driver_id, latitude, longitude, accuracy, recorded_at)
            VALUES (?, ?, ?, ?, 8.5, ?)
            """,
            (delivery_id, driver_id, next_lat, next_lng, now_str),
        )
    conn.commit()
    conn.close()

    dist_km = haversine_distance_km(next_lat, next_lng, dest_lat, dest_lng)

    return jsonify({
        "ok": True,
        "lat": next_lat,
        "lng": next_lng,
        "delivery_status": new_status,
        "arrived": arrived,
        "distance_remaining_km": dist_km,
        "last_gps_update": now_str,
    })


@main_bp.route("/driver/schedule", endpoint="driver_schedule")
@main_bp.route("/driver/dashboard", endpoint="driver_dashboard")
@login_required("driver")
def driver_schedule():
    conn = get_db()
    uid = session["user_id"]

    query = """
        SELECT d.*, o.order_code, o.recipient_name, o.delivery_address, o.phone, o.order_status, o.total_amount,
               o.assigned_date, o.assigned_time_slot, o.preferred_date,
               t.truck_code, t.plate_number, t.capacity AS truck_capacity,
               p.method AS payment_method, p.payment_status AS payment_status, p.amount AS payment_amount
        FROM deliveries d
        JOIN orders o ON d.order_id = o.id
        LEFT JOIN trucks t ON d.truck_id = t.id
        LEFT JOIN payments p ON o.id = p.order_id
    """
    if session.get("role") == "admin":
        all_deliveries = conn.execute(query + " ORDER BY d.id DESC").fetchall()
    else:
        all_deliveries = conn.execute(query + " WHERE d.driver_id = ? ORDER BY d.id DESC", (uid,)).fetchall()

    # Exclude cancelled orders/deliveries from active daily tasks while keeping history accessible
    deliveries = [d for d in all_deliveries if d["delivery_status"] != "cancelled" and d["order_status"] not in ("cancelled", "rejected")]
    delivered_history = [d for d in deliveries if d["delivery_status"] == "delivered"]
    active_stops = [d for d in deliveries if d["delivery_status"] != "delivered"]

    delivered_count = len(delivered_history)
    total_count = len(deliveries)

    # Find the current / next active delivery
    active_delivery = next(
        (d for d in deliveries if d["delivery_status"] in ("en_route", "loading", "authorized", "assigned", "confirmed")),
        None,
    )
    primary_truck = next((d for d in deliveries if d["truck_code"]), None)
    conn.close()

    return render_template(
        "driver/schedule.html",
        deliveries=deliveries,
        active_stops=active_stops,
        delivered_history=delivered_history,
        delivered_count=delivered_count,
        total_count=total_count,
        active_delivery=active_delivery,
        primary_truck=primary_truck,
        today_label=datetime.now().strftime("%d %b %Y"),
    )


@main_bp.route("/driver/delivery/<int:delivery_id>", methods=["GET", "POST"])
@login_required(("driver", "admin", "staff"))
def driver_delivery_task(delivery_id):
    conn = get_db()

    delivery_check = conn.execute(
        """
        SELECT d.*, o.order_code, o.order_status, o.customer_id
        FROM deliveries d
        JOIN orders o ON d.order_id = o.id
        WHERE d.id = ?
        """,
        (delivery_id,),
    ).fetchone()

    if not delivery_check:
        conn.close()
        flash("Delivery task not found.", "danger")
        return redirect(url_for("main.driver_schedule"))

    # Security check: driver can only access their assigned deliveries (admins/staff may inspect)
    if session.get("role") not in ("admin", "staff") and delivery_check["driver_id"] != session["user_id"]:
        conn.close()
        flash("Unauthorized access to this delivery task.", "danger")
        return redirect(url_for("main.driver_schedule"))

    is_authorized = (
        delivery_check["order_status"] in ("ready_for_dispatch", "out_for_delivery", "delivered") or
        delivery_check["delivery_status"] in ("authorized", "loading", "en_route", "delivered")
    )

    if request.method == "POST":
        if delivery_check["order_status"] in ("cancelled", "rejected") or delivery_check["delivery_status"] == "cancelled":
            conn.close()
            flash("Action blocked: This order has been cancelled and cannot be dispatched or modified.", "danger")
            return redirect(url_for("main.driver_schedule"))

        action = request.form.get("action")
        if action == "update_status":
            new_status = request.form.get("delivery_status", "en_route")
            if new_status not in ("loading", "en_route"):
                conn.close()
                flash("Invalid delivery status transition.", "danger")
                return redirect(url_for("main.driver_delivery_task", delivery_id=delivery_id))

            if delivery_check["delivery_status"] == "delivered":
                conn.close()
                flash("This delivery has already been completed and cannot be reverted.", "warning")
                return redirect(url_for("main.driver_delivery_task", delivery_id=delivery_id))

            if not validate_status_transition("delivery", delivery_check["delivery_status"], new_status):
                conn.close()
                flash(
                    f"Invalid delivery status transition from '{delivery_check['delivery_status']}' to '{new_status}'.",
                    "danger",
                )
                return redirect(url_for("main.driver_delivery_task", delivery_id=delivery_id))

            # STRICT RESTRICTION: Driver CANNOT start delivery or load unless authorized by admin!
            if not is_authorized:
                conn.close()
                flash("Dispatch Restricted: This delivery has NOT been authorized by the administrator. Driver cannot start delivery.", "danger")
                return redirect(url_for("main.driver_delivery_task", delivery_id=delivery_id))

            conn.execute("UPDATE deliveries SET delivery_status = ? WHERE id = ?", (new_status, delivery_id))
            if new_status == "loading":
                conn.execute(
                    "UPDATE orders SET order_status = 'ready_for_dispatch' WHERE id = ? AND order_status NOT IN ('out_for_delivery', 'delivered')",
                    (delivery_check["order_id"],),
                )
            elif new_status == "en_route":
                conn.execute(
                    "UPDATE orders SET order_status = 'out_for_delivery' WHERE id = ?",
                    (delivery_check["order_id"],),
                )
                if delivery_check["truck_id"]:
                    conn.execute(
                        "UPDATE trucks SET status = 'in_transit' WHERE id = ? AND status != 'maintenance'",
                        (delivery_check["truck_id"],),
                    )
                create_notification(
                    conn,
                    delivery_check["customer_id"],
                    "Out for Delivery",
                    f"Delivery truck is now en route with your materials for order {clean_order_code(delivery_check['order_code'])}. Live GPS tracking is active.",
                    "delivery",
                    delivery_check["order_id"],
                )
            conn.commit()
            flash(f"Delivery status updated to '{new_status.replace('_', ' ').title()}'.", "success")

        elif action == "confirm_delivered":
            if not is_authorized:
                conn.close()
                flash("Dispatch Restricted: Unauthorized delivery cannot be completed.", "danger")
                return redirect(url_for("main.driver_delivery_task", delivery_id=delivery_id))

            if delivery_check["delivery_status"] == "delivered":
                conn.close()
                flash("This delivery has already been confirmed as Delivered.", "info")
                return redirect(url_for("main.driver_delivery_task", delivery_id=delivery_id))

            recipient = request.form.get("recipient_received_by", "").strip()
            if not recipient:
                conn.close()
                flash("Please enter the recipient's full name to confirm site delivery.", "warning")
                return redirect(url_for("main.driver_delivery_task", delivery_id=delivery_id))

            role = request.form.get("recipient_role", "").strip()
            notes = request.form.get("delivery_notes", "").strip()
            qty_recv = request.form.get("quantity_received", "").strip()
            completion_time = request.form.get("completion_time", "").strip() or datetime.now().strftime("%I:%M %p")
            ack = 1 if request.form.get("recipient_acknowledged") else 1

            conn.execute(
                """
                UPDATE deliveries
                SET delivery_status='delivered',
                    tracking_active=0,
                    recipient_received_by=?,
                    recipient_role=?,
                    delivery_notes=?,
                    quantity_received=?,
                    completion_time=?,
                    recipient_acknowledged=?,
                    delivered_at=datetime('now', 'localtime')
                WHERE id=?
                """,
                (recipient, role, notes, qty_recv, completion_time, ack, delivery_id),
            )
            conn.execute(
                "UPDATE orders SET order_status = 'delivered' WHERE id = ?",
                (delivery_check["order_id"],),
            )
            if delivery_check["truck_id"]:
                other_en_route = conn.execute(
                    "SELECT COUNT(*) FROM deliveries WHERE truck_id = ? AND id != ? AND delivery_status = 'en_route'",
                    (delivery_check["truck_id"], delivery_id),
                ).fetchone()[0]
                if other_en_route == 0:
                    conn.execute(
                        "UPDATE trucks SET status = 'available' WHERE id = ? AND status != 'maintenance'",
                        (delivery_check["truck_id"],),
                    )

            create_notification(
                conn,
                delivery_check["customer_id"],
                "Materials Delivered",
                f"Order {clean_order_code(delivery_check['order_code'])} has been successfully delivered and acknowledged on-site.",
                "delivery",
                delivery_check["order_id"],
            )

            # NOTE: Delivery status and payment status are maintained independently.
            # Completing delivery on-site does NOT automatically mark payment as paid.
            # Cash on Delivery collection is confirmed independently by the assigned driver.
            conn.commit()
            flash("Delivery confirmed and marked as Delivered!", "success")

        elif action == "confirm_cash_payment":
            # Security / RBAC check: only assigned driver or admin can confirm payment
            if session.get("role") != "admin" and delivery_check["driver_id"] != session["user_id"]:
                conn.close()
                flash("Unauthorized access: You can only confirm COD payments for deliveries assigned to your own account.", "danger")
                return redirect(url_for("main.driver_schedule"))

            if not is_authorized:
                conn.close()
                flash("Dispatch Restricted: Payment cannot be collected on an unauthorized delivery task.", "danger")
                return redirect(url_for("main.driver_delivery_task", delivery_id=delivery_id))

            payment = conn.execute("SELECT * FROM payments WHERE order_id = ?", (delivery_check["order_id"],)).fetchone()
            if not payment:
                conn.close()
                flash("No payment record found for this order.", "danger")
                return redirect(url_for("main.driver_delivery_task", delivery_id=delivery_id))

            # Strictly verify this is a cash / COD payment
            # Drivers must not have access to QR payment verification!
            if payment["method"] != "cash":
                conn.close()
                flash("Permission Denied: Delivery drivers cannot verify or approve QR code payments. Only Cash on Delivery payments can be collected.", "danger")
                return redirect(url_for("main.driver_delivery_task", delivery_id=delivery_id))

            if payment["payment_status"] == "paid":
                conn.close()
                flash("This Cash on Delivery payment has already been confirmed as Paid.", "info")
                return redirect(url_for("main.driver_delivery_task", delivery_id=delivery_id))

            expected_amount = round(float(payment["amount"] or 0.0), 2)
            collected_raw = request.form.get("collected_amount")
            if collected_raw is not None and str(collected_raw).strip() != "":
                try:
                    collected_val = round(float(collected_raw), 2)
                except (ValueError, TypeError):
                    conn.close()
                    flash("Please enter a valid numeric collected cash amount.", "warning")
                    return redirect(url_for("main.driver_delivery_task", delivery_id=delivery_id))
                if abs(collected_val - expected_amount) > 0.01:
                    conn.close()
                    flash(
                        f"Collected amount (₱{collected_val:,.2f}) must match the exact COD amount due (₱{expected_amount:,.2f}).",
                        "danger",
                    )
                    return redirect(url_for("main.driver_delivery_task", delivery_id=delivery_id))

            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            driver_notes = request.form.get("payment_notes", "").strip()
            collected_note = f" [Cash of ₱{payment['amount']:,.2f} collected on-site by driver {session.get('user_name', 'Driver')}]"
            if driver_notes:
                collected_note += f" Note: {driver_notes}"

            conn.execute(
                """
                UPDATE payments
                SET payment_status = 'paid',
                    paid_at = ?,
                    collected_at = ?,
                    collected_by = ?,
                    receipt_note = COALESCE(receipt_note, '') || ?
                WHERE id = ?
                """,
                (now_str, now_str, session["user_id"], collected_note, payment["id"]),
            )

            ord_cust = conn.execute("SELECT customer_id, order_code, id FROM orders WHERE id = ?", (delivery_check["order_id"],)).fetchone()
            if ord_cust:
                create_notification(
                    conn,
                    ord_cust["customer_id"],
                    "COD Payment Received",
                    f"Cash payment of ₱{payment['amount']:,.2f} for order {clean_order_code(ord_cust['order_code'])} was collected on-site by driver {session.get('user_name', 'Driver')}.",
                    "payment",
                    ord_cust["id"],
                )

            conn.commit()
            flash(f"Cash on Delivery payment of ₱{payment['amount']:,.2f} successfully confirmed and recorded as Paid!", "success")

        conn.close()
        return redirect(url_for("main.driver_delivery_task", delivery_id=delivery_id))

    delivery = conn.execute(
        """
        SELECT d.*, o.order_code, o.recipient_name, o.delivery_address, o.phone, o.phone AS recipient_phone,
               o.special_instructions, o.order_status, o.total_amount AS order_total,
               o.assigned_date, o.assigned_time_slot, o.preferred_date,
               t.truck_code, t.plate_number, u.name AS driver_name,
               u_auth.name AS authorized_by_name
        FROM deliveries d
        JOIN orders o ON d.order_id = o.id
        LEFT JOIN trucks t ON d.truck_id = t.id
        LEFT JOIN users u ON d.driver_id = u.id
        LEFT JOIN users u_auth ON d.authorized_by = u_auth.id
        WHERE d.id = ?
        """,
        (delivery_id,),
    ).fetchone()

    if not delivery:
        conn.close()
        flash("Delivery task not found.", "danger")
        return redirect(url_for("main.driver_schedule"))

    # Security check: if driver, must be assigned to this delivery
    if session.get("role") not in ("admin", "staff") and delivery["driver_id"] != session["user_id"]:
        conn.close()
        flash("Unauthorized access to this delivery task.", "danger")
        return redirect(url_for("main.driver_schedule"))

    items = conn.execute(
        """
        SELECT oi.*, p.name, p.unit
        FROM order_items oi
        JOIN products p ON oi.product_id = p.id
        WHERE oi.order_id = ?
        """,
        (delivery["order_id"],),
    ).fetchall()

    payment = conn.execute(
        """
        SELECT p.*, u_col.name AS collected_by_driver_name
        FROM payments p
        LEFT JOIN users u_col ON p.collected_by = u_col.id
        WHERE p.order_id = ?
        """,
        (delivery["order_id"],),
    ).fetchone()
    conn.close()

    dest_lat = delivery["dest_lat"]
    dest_lng = delivery["dest_lng"]
    if not dest_lat or not dest_lng:
        dest_lat, dest_lng = resolve_delivery_coords(delivery["delivery_address"])

    return render_template(
        "driver/delivery_task.html",
        delivery=delivery,
        items=items,
        payment=payment,
        is_authorized=is_authorized,
        depot_lat=RML_DEPOT_LAT,
        depot_lng=RML_DEPOT_LNG,
        dest_lat=dest_lat,
        dest_lng=dest_lng,
        today_date=datetime.now().strftime("%Y-%m-%d"),
        current_time=datetime.now().strftime("%I:%M %p"),
    )

