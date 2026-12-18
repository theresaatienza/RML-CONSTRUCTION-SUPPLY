from datetime import datetime, timedelta
import time

_LAST_EXPIRE_CHECK_TS = 0.0


def acquire_scheduling_lock(conn):
    """
    Serialize concurrent checkout/assignment transactions to prevent double-booking
    of vehicles, drivers, delivery slot capacity, and remaining inventory stock.
    """
    from app.models.database import _is_postgres

    if _is_postgres():
        conn.execute("SELECT pg_advisory_xact_lock(90421051)")
    else:
        if not getattr(conn, "in_transaction", False):
            conn.execute("BEGIN IMMEDIATE")


def get_delivery_setting(conn, key, default=""):
    """Fetch setting value from delivery_settings table."""
    row = conn.execute("SELECT setting_value FROM delivery_settings WHERE setting_key = ?", (key,)).fetchone()
    return row["setting_value"] if row else default


def expire_stale_reservations(conn, force=False):
    """
    Checks for proposed delivery reservations past their expiration timestamp (e.g. 24 hours).
    Releases the reserved slot, truck, driver, restores inventory, and reverts order to pending_scheduling.
    """
    global _LAST_EXPIRE_CHECK_TS
    now_ts = time.monotonic()
    if not force and (now_ts - _LAST_EXPIRE_CHECK_TS < 60.0):
        return 0
    _LAST_EXPIRE_CHECK_TS = now_ts

    from app.models.database import restore_order_inventory, create_notification

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    stale_orders = conn.execute(
        """
        SELECT o.id, o.order_code, o.customer_id, o.assigned_date, o.assigned_time_slot
        FROM orders o
        WHERE o.order_status = 'awaiting_confirmation'
          AND o.reservation_expires_at IS NOT NULL
          AND o.reservation_expires_at <= ?
        """,
        (now_str,),
    ).fetchall()

    for o in stale_orders:
        conn.execute(
            """
            UPDATE orders
            SET order_status = 'pending_scheduling',
                schedule_status = 'expired',
                assigned_date = NULL,
                assigned_time_slot = NULL,
                reservation_expires_at = NULL,
                approval_notes = 'Schedule reservation expired after 24 hours without customer confirmation.'
            WHERE id = ?
            """,
            (o["id"],),
        )
        deliv = conn.execute("SELECT id, truck_id FROM deliveries WHERE order_id = ?", (o["id"],)).fetchone()
        if deliv:
            if deliv["truck_id"]:
                other_active = conn.execute(
                    "SELECT COUNT(*) FROM deliveries WHERE truck_id = ? AND id != ? AND delivery_status IN ('assigned', 'authorized', 'loading', 'en_route')",
                    (deliv["truck_id"], deliv["id"]),
                ).fetchone()[0]
                if other_active == 0:
                    conn.execute("UPDATE trucks SET status = 'available' WHERE id = ? AND status != 'maintenance'", (deliv["truck_id"],))
            conn.execute(
                """
                UPDATE deliveries
                SET delivery_status = 'cancelled',
                    driver_id = NULL,
                    truck_id = NULL
                WHERE id = ?
                """,
                (deliv["id"],),
            )
        restore_order_inventory(conn, o["id"], reason="Reservation Expired")
        create_notification(
            conn,
            o["customer_id"],
            "Delivery Reservation Expired",
            f"Your 24-hour delivery schedule reservation for order {o['order_code']} expired and the slot was released.",
            "schedule",
            o["id"],
        )
    if stale_orders:
        conn.commit()

    # Also release unpaid schedule_confirmed / payment_rejected orders past payment_timeout_hours (if enabled > 0)
    try:
        pay_timeout_h = int(get_delivery_setting(conn, "payment_timeout_hours", 48))
    except (ValueError, TypeError):
        pay_timeout_h = 48

    unpaid_expired = []
    if pay_timeout_h > 0:
        pay_cutoff = (datetime.now() - timedelta(hours=pay_timeout_h)).strftime("%Y-%m-%d %H:%M:%S")
        unpaid_expired = conn.execute(
            """
            SELECT o.id, o.order_code, o.customer_id
            FROM orders o
            WHERE o.order_status IN ('schedule_confirmed', 'payment_rejected')
              AND COALESCE(o.schedule_confirmed_at, o.created_at) <= ?
              AND NOT EXISTS (
                  SELECT 1 FROM payments p
                  WHERE p.order_id = o.id
                    AND p.payment_status IN ('pending', 'pending_verification', 'verified', 'payment_due', 'paid')
              )
            """,
            (pay_cutoff,),
        ).fetchall()

        for o in unpaid_expired:
            conn.execute(
                """
                UPDATE orders
                SET order_status = 'cancelled',
                    approval_notes = ?
                WHERE id = ?
                """,
                (
                    f"Cancelled automatically: payment not submitted within {pay_timeout_h} hours of schedule confirmation.",
                    o["id"],
                ),
            )
            deliv = conn.execute("SELECT id, truck_id FROM deliveries WHERE order_id = ?", (o["id"],)).fetchone()
            if deliv:
                if deliv["truck_id"]:
                    other_active = conn.execute(
                        "SELECT COUNT(*) FROM deliveries WHERE truck_id = ? AND id != ? AND delivery_status IN ('assigned', 'authorized', 'loading', 'en_route')",
                        (deliv["truck_id"], deliv["id"]),
                    ).fetchone()[0]
                    if other_active == 0:
                        conn.execute(
                            "UPDATE trucks SET status = 'available' WHERE id = ? AND status != 'maintenance'",
                            (deliv["truck_id"],),
                        )
                conn.execute(
                    "UPDATE deliveries SET delivery_status = 'cancelled', driver_id = NULL, truck_id = NULL WHERE id = ?",
                    (deliv["id"],),
                )
            restore_order_inventory(conn, o["id"], reason="Unpaid Payment Timeout")
            create_notification(
                conn,
                o["customer_id"],
                "Order Cancelled (Payment Timeout)",
                f"Order {o['order_code']} was cancelled because payment was not submitted within {pay_timeout_h} hours. Reserved stock and delivery slot were released.",
                "order",
                o["id"],
            )
        if unpaid_expired:
            conn.commit()

    return len(stale_orders) + len(unpaid_expired)


def find_and_reserve_delivery_slot(
    conn,
    order_id=None,
    required_category=None,
    allowed_vehicle_ids=None,
    load_profile=None,
    skip_expire=False,
):
    """
    Automatic delivery schedule proposal engine:
    1. Expires stale reservations first (unless already expired before acquiring checkout lock).
    2. Reads admin availability settings (lead time, horizon, slot capacity, timeout).
    3. Filters operational fleet vehicles (motorcycles & trucks) to those matching
       required_category / allowed_vehicle_ids / load_profile capacity.
    4. Finds next available (date, time_slot) where:
       - Date & slot is configured and is_available == 1
       - Current active bookings < max_capacity
       - A suitable operational vehicle and active driver are available (not double-booked)
    5. Returns dict with assigned_date, assigned_time_slot, truck_id, vehicle_category, driver_id, expires_at, or None.
    """
    from app.services.shipping_service import check_vehicle_fits_load, get_order_load_profile_from_db

    if not skip_expire:
        expire_stale_reservations(conn, force=True)
    if load_profile is None and order_id is not None:
        load_profile = get_order_load_profile_from_db(conn, order_id)

    try:
        lead_time = int(get_delivery_setting(conn, "lead_time_days", 1))
    except (ValueError, TypeError):
        lead_time = 1
    try:
        horizon = int(get_delivery_setting(conn, "horizon_days", 14))
    except (ValueError, TypeError):
        horizon = 14
    try:
        timeout_hours = int(get_delivery_setting(conn, "reservation_timeout_hours", 24))
    except (ValueError, TypeError):
        timeout_hours = 24
    try:
        default_capacity = int(get_delivery_setting(conn, "default_slot_capacity", 3))
    except (ValueError, TypeError):
        default_capacity = 3

    today = datetime.now().date()
    slots = ["Morning (08:00 - 12:00)", "Afternoon (13:00 - 17:00)"]

    raw_vehicles = conn.execute(
        "SELECT * FROM trucks WHERE status != 'maintenance' ORDER BY max_weight_kg ASC, id ASC"
    ).fetchall()

    candidate_vehicles = []
    allowed_set = set(allowed_vehicle_ids) if allowed_vehicle_ids is not None else None
    for v in raw_vehicles:
        if allowed_set is not None and v["id"] not in allowed_set:
            continue
        if required_category and (v["vehicle_category"] or "heavy_truck").lower() != required_category.lower():
            continue
        if load_profile is not None:
            fits, _ = check_vehicle_fits_load(v, load_profile)
            if not fits:
                continue
        candidate_vehicles.append(v)

    active_drivers = conn.execute(
        "SELECT id, name FROM users WHERE role = 'driver' AND is_active = 1 ORDER BY id"
    ).fetchall()

    if not candidate_vehicles or not active_drivers:
        return None

    # Search day by day starting from today + lead_time
    for i in range(lead_time, lead_time + horizon):
        day_date = today + timedelta(days=i)
        day_str = day_date.strftime("%Y-%m-%d")

        for slot in slots:
            avail = conn.execute(
                "SELECT max_capacity, is_available FROM delivery_availability WHERE delivery_date = ? AND time_slot = ?",
                (day_str, slot),
            ).fetchone()

            if avail:
                if not avail["is_available"]:
                    continue
                capacity = avail["max_capacity"]
            else:
                if day_date.weekday() == 6:  # Sunday closed by default if unconfigured
                    continue
                capacity = max(default_capacity, len(raw_vehicles))

            # Count current active bookings for this date and slot
            exclude_clause = " AND o.id != ?" if order_id else ""
            params = [day_str, slot]
            if order_id:
                params.append(order_id)

            booked_count = conn.execute(
                f"""
                SELECT COUNT(*) FROM orders o
                WHERE o.assigned_date = ? AND o.assigned_time_slot = ?
                  AND o.order_status NOT IN ('cancelled', 'rejected', 'delivered')
                  {exclude_clause}
                """,
                params,
            ).fetchone()[0]

            if booked_count >= capacity:
                continue

            deliv_params = [day_str, slot]
            if order_id:
                deliv_params.append(order_id)

            booked_trucks = {
                r[0] for r in conn.execute(
                    f"""
                    SELECT d.truck_id FROM deliveries d
                    JOIN orders o ON d.order_id = o.id
                    WHERE o.assigned_date = ? AND o.assigned_time_slot = ?
                      AND o.order_status NOT IN ('cancelled', 'rejected', 'delivered')
                      AND d.delivery_status NOT IN ('cancelled', 'delivered')
                      AND d.truck_id IS NOT NULL
                      {exclude_clause}
                    """,
                    deliv_params,
                ).fetchall()
            }

            booked_drivers = {
                r[0] for r in conn.execute(
                    f"""
                    SELECT d.driver_id FROM deliveries d
                    JOIN orders o ON d.order_id = o.id
                    WHERE o.assigned_date = ? AND o.assigned_time_slot = ?
                      AND o.order_status NOT IN ('cancelled', 'rejected', 'delivered')
                      AND d.delivery_status NOT IN ('cancelled', 'delivered')
                      AND d.driver_id IS NOT NULL
                      {exclude_clause}
                    """,
                    deliv_params,
                ).fetchall()
            }

            available_truck = next((t for t in candidate_vehicles if t["id"] not in booked_trucks), None)
            available_driver = next((d for d in active_drivers if d["id"] not in booked_drivers), None)

            if available_truck and available_driver:
                expires_at = (datetime.now() + timedelta(hours=timeout_hours)).strftime("%Y-%m-%d %H:%M:%S")
                return {
                    "assigned_date": day_str,
                    "assigned_time_slot": slot,
                    "truck_id": available_truck["id"],
                    "truck_code": available_truck["truck_code"],
                    "vehicle_category": available_truck["vehicle_category"] or "heavy_truck",
                    "vehicle_name": available_truck["vehicle_name"] or available_truck["capacity"],
                    "driver_id": available_driver["id"],
                    "driver_name": available_driver["name"],
                    "expires_at": expires_at,
                    "timeout_hours": timeout_hours,
                }

    return None


def check_slot_and_resource_conflict(conn, order_id, assigned_date, assigned_time_slot, truck_id, driver_id):
    """Return a human-readable conflict description if truck or driver is already booked in the same slot."""
    if not assigned_date or not assigned_time_slot:
        return None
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
          AND o.order_status NOT IN ('cancelled', 'rejected', 'delivered')
          AND d.delivery_status NOT IN ('cancelled', 'delivered')
          AND o.assigned_date = ?
          AND o.assigned_time_slot = ?
          AND (d.truck_id = ? OR d.driver_id = ?)
        """,
        (truck_id, driver_id, order_id, assigned_date, assigned_time_slot, truck_id, driver_id),
    ).fetchone()
    if not conflict:
        return None
    parts = []
    if conflict["truck_conflict"]:
        parts.append(f"Vehicle {conflict['truck_code']} ({conflict['plate_number']})")
    if conflict["driver_conflict"]:
        parts.append(f"Driver {conflict['driver_name']}")
    return (
        f"{' and '.join(parts)} is already booked for Order {conflict['order_code']} "
        f"on {assigned_date} ({assigned_time_slot})."
    )


_ALLOWED_TRANSITIONS = {
    "order": {
        "pending": {"awaiting_confirmation", "schedule_confirmed", "pending_scheduling", "cancelled", "rejected"},
        "pending_review": {"awaiting_confirmation", "schedule_confirmed", "pending_scheduling", "cancelled", "rejected"},
        "pending_scheduling": {"awaiting_confirmation", "schedule_confirmed", "cancelled", "rejected"},
        "for_scheduling": {"awaiting_confirmation", "schedule_confirmed", "pending_scheduling", "cancelled", "rejected"},
        "approved": {"awaiting_confirmation", "schedule_confirmed", "ready_for_dispatch", "cancelled"},
        "awaiting_confirmation": {"schedule_confirmed", "pending_scheduling", "cancelled", "rejected"},
        "schedule_confirmed": {"pending_payment_verification", "payment_verified", "payment_rejected", "cancelled"},
        "scheduled": {"pending_payment_verification", "payment_verified", "payment_rejected", "cancelled"},
        "pending_payment": {"pending_payment_verification", "payment_verified", "payment_rejected", "cancelled"},
        "pending_payment_verification": {"payment_verified", "payment_rejected", "cancelled"},
        "payment_rejected": {"pending_payment_verification", "payment_verified", "cancelled"},
        "payment_verified": {"ready_for_dispatch", "cancelled"},
        "ready_for_dispatch": {"out_for_delivery", "in_transit", "delivered", "cancelled"},
        "preparing": {"out_for_delivery", "in_transit", "delivered", "cancelled"},
        "out_for_delivery": {"delivered", "cancelled"},
        "in_transit": {"delivered", "cancelled"},
        "delivered": set(),
        "cancelled": set(),
        "rejected": set(),
    },
    "delivery": {
        "pending_schedule": {"proposed", "confirmed", "assigned", "authorized", "cancelled"},
        "queued": {"proposed", "confirmed", "assigned", "authorized", "cancelled"},
        "proposed": {"confirmed", "assigned", "authorized", "cancelled"},
        "reserved": {"confirmed", "assigned", "authorized", "cancelled"},
        "confirmed": {"authorized", "cancelled"},
        "assigned": {"authorized", "cancelled"},
        "authorized": {"loading", "en_route", "delivered", "cancelled"},
        "ready_for_dispatch": {"loading", "en_route", "delivered", "cancelled"},
        "loading": {"en_route", "delivered", "cancelled"},
        "en_route": {"delivered", "cancelled"},
        "delivered": set(),
        "cancelled": set(),
    },
    "payment": {
        "pending": {"payment_due", "verified", "paid", "rejected"},
        "pending_verification": {"verified", "rejected", "paid"},
        "rejected": {"pending_verification", "pending", "verified", "payment_due"},
        "payment_due": {"paid", "refunded"},
        "verified": {"paid", "refunded"},
        "paid": {"refunded"},
        "refunded": set(),
        "failed": {"pending_verification", "pending"},
    },
}


def validate_status_transition(entity, current_status, new_status):
    """Validate an order, delivery, or payment status transition against workflow rules."""
    if not current_status or current_status == new_status:
        return True
    allowed = _ALLOWED_TRANSITIONS.get(entity, {}).get(str(current_status).lower())
    if allowed is None:
        return False
    return str(new_status).lower() in allowed

