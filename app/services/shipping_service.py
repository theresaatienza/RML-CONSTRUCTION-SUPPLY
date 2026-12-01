from flask import current_app, has_app_context
from app.services.gps_service import (
    RML_DEPOT_LAT,
    RML_DEPOT_LNG,
    fetch_osrm_route,
    haversine_distance_km,
    resolve_delivery_coords,
)

# In-memory road distance cache keyed by rounded coordinates
_ROUTE_DISTANCE_CACHE = {}

VEHICLE_CATEGORY_LABELS = {
    "motorcycle": "Motorcycle Delivery",
    "pickup": "Pickup Truck",
    "l300": "L300 / Utility Van",
    "heavy_truck": "Heavy Delivery Truck",
}

VEHICLE_CATEGORY_ICONS = {
    "motorcycle": "bi-bicycle",
    "pickup": "bi-truck-flatbed",
    "l300": "bi-bus-front",
    "heavy_truck": "bi-truck",
}


def get_min_online_order_amount(conn):
    """Return the configured minimum online order subtotal (₱2,000.00 default across all vehicles)."""
    row = conn.execute(
        "SELECT setting_value FROM delivery_settings WHERE setting_key = 'min_online_order_amount'"
    ).fetchone()
    if row and row["setting_value"]:
        try:
            return max(0.0, round(float(row["setting_value"]), 2))
        except (ValueError, TypeError):
            pass
    return 2000.00


def get_vehicle_types(conn, active_only=True):
    """Fetch vehicle rate & capacity configurations ordered from smallest to largest."""
    sql = "SELECT * FROM vehicle_types"
    if active_only:
        sql += " WHERE is_active = 1"
    sql += " ORDER BY sort_order ASC"
    return [dict(r) for r in conn.execute(sql).fetchall()]


def calculate_driving_distance(address="", dest_lat=None, dest_lng=None, allow_live_osrm=True):
    """
    Calculate driving road distance (km) from RML Lipa City Warehouse to customer destination.
    Uses OSRM road routing with in-memory caching and road-adjusted fallback.
    """
    lat, lng = resolve_delivery_coords(address, dest_lat, dest_lng)
    cache_key = (round(lat, 4), round(lng, 4))
    if cache_key in _ROUTE_DISTANCE_CACHE:
        cached = dict(_ROUTE_DISTANCE_CACHE[cache_key])
        cached["dest_lat"] = lat
        cached["dest_lng"] = lng
        return cached

    is_testing = False
    if has_app_context():
        is_testing = bool(current_app.config.get("TESTING"))

    if allow_live_osrm and not is_testing:
        route = fetch_osrm_route(RML_DEPOT_LAT, RML_DEPOT_LNG, lat, lng)
        if route and route.get("ok") and route.get("provider") == "osrm":
            dist_km = max(1.0, round(float(route["distance_km"]), 2))
            result = {
                "distance_km": dist_km,
                "duration_min": int(route.get("duration_min") or max(5, round(dist_km * 2.2))),
                "dest_lat": lat,
                "dest_lng": lng,
                "provider": "osrm",
            }
            _ROUTE_DISTANCE_CACHE[cache_key] = result
            return dict(result)

    # Road-tortuosity adjusted driving distance (1.28x straight-line distance in Batangas road network)
    straight_km = haversine_distance_km(RML_DEPOT_LAT, RML_DEPOT_LNG, lat, lng)
    road_km = max(1.2, round(straight_km * 1.28, 2))
    est_min = max(5, round(road_km * 2.2))
    result = {
        "distance_km": road_km,
        "duration_min": est_min,
        "dest_lat": lat,
        "dest_lng": lng,
        "provider": "road_estimate",
    }
    if not is_testing:
        _ROUTE_DISTANCE_CACHE[cache_key] = result
    return result


def calculate_order_load_profile(items):
    """
    Compute total weight (kg), total cargo volume (cm3), max single-item dimensions (sorted L>=W>=H),
    and delivery restrictions across a list of cart or order items.
    """
    total_weight_kg = 0.0
    total_volume_cm3 = 0.0
    max_dims = [0.0, 0.0, 0.0]
    has_truck_only_item = False
    restricted_items = []

    for item in items:
        qty = max(1, int(item.get("quantity") or 1))
        w_kg = float(item.get("weight_kg") if item.get("weight_kg") is not None else 1.0)
        l_cm = float(item.get("length_cm") if item.get("length_cm") is not None else 25.0)
        wi_cm = float(item.get("width_cm") if item.get("width_cm") is not None else 20.0)
        h_cm = float(item.get("height_cm") if item.get("height_cm") is not None else 15.0)
        req_truck = int(item.get("requires_truck") or 0) == 1

        total_weight_kg += w_kg * qty
        total_volume_cm3 += max(1.0, l_cm * wi_cm * h_cm) * qty

        dims_sorted = sorted([l_cm, wi_cm, h_cm], reverse=True)
        for idx in range(3):
            if dims_sorted[idx] > max_dims[idx]:
                max_dims[idx] = dims_sorted[idx]

        if req_truck:
            has_truck_only_item = True
            name = item.get("display_name") or item.get("product_name") or item.get("name") or "Heavy item"
            if name not in restricted_items:
                restricted_items.append(name)

    return {
        "total_weight_kg": round(total_weight_kg, 2),
        "total_volume_cm3": round(total_volume_cm3, 2),
        "max_item_dims_cm": [round(d, 1) for d in max_dims],
        "has_truck_only_item": has_truck_only_item,
        "restricted_items": restricted_items,
    }


def get_order_load_profile_from_db(conn, order_id):
    """Build load profile for an existing persisted order from order_items + products + variations."""
    rows = conn.execute(
        """
        SELECT oi.quantity, oi.variation_name,
               p.name AS product_name,
               COALESCE(pv.weight_kg, p.weight_kg, 1.0) AS weight_kg,
               COALESCE(p.length_cm, 25.0) AS length_cm,
               COALESCE(p.width_cm, 20.0) AS width_cm,
               COALESCE(p.height_cm, 15.0) AS height_cm,
               COALESCE(p.requires_truck, 0) AS requires_truck
        FROM order_items oi
        JOIN products p ON oi.product_id = p.id
        LEFT JOIN product_variations pv ON oi.variation_id = pv.id
        WHERE oi.order_id = ?
        """,
        (order_id,),
    ).fetchall()
    items = []
    for r in rows:
        d_name = f"{r['product_name']} ({r['variation_name']})" if r["variation_name"] else r["product_name"]
        items.append({
            "display_name": d_name,
            "quantity": r["quantity"],
            "weight_kg": r["weight_kg"],
            "length_cm": r["length_cm"],
            "width_cm": r["width_cm"],
            "height_cm": r["height_cm"],
            "requires_truck": r["requires_truck"],
        })
    return calculate_order_load_profile(items)


def check_vehicle_fits_load(vehicle_row, load_profile, allows_oversized=None):
    """
    Check whether a specific fleet vehicle (motorcycle, pickup, l300, or heavy_truck)
    physically and policy-wise supports the given order load_profile.
    Returns (fits: bool, reason: str).
    """
    cat = (vehicle_row["vehicle_category"] or "heavy_truck").lower()
    if allows_oversized is None:
        allows_oversized = 0 if cat == "motorcycle" else 1

    if (cat == "motorcycle" or not allows_oversized) and load_profile["has_truck_only_item"]:
        sample = ", ".join(load_profile["restricted_items"][:2])
        return False, f"Heavy or oversized items ({sample}) are restricted from motorcycle delivery."

    max_w = float(vehicle_row["max_weight_kg"] or 0.0)
    if load_profile["total_weight_kg"] > max_w:
        return (
            False,
            f"Order weight ({load_profile['total_weight_kg']:,.2f} kg) exceeds vehicle capacity ({max_w:,.1f} kg).",
        )

    v_l = float(vehicle_row["max_length_cm"] or 0.0)
    v_wi = float(vehicle_row["max_width_cm"] or 0.0)
    v_h = float(vehicle_row["max_height_cm"] or 0.0)
    v_dims = sorted([v_l, v_wi, v_h], reverse=True)
    i_dims = load_profile["max_item_dims_cm"]
    for idx in range(3):
        if i_dims[idx] > v_dims[idx]:
            return (
                False,
                f"Item size ({i_dims[0]:.0f}x{i_dims[1]:.0f}x{i_dims[2]:.0f} cm) exceeds cargo space ({v_l:.0f}x{v_wi:.0f}x{v_h:.0f} cm).",
            )

    max_vol = float(vehicle_row["max_volume_cm3"] or 0.0)
    if max_vol <= 0:
        max_vol = v_l * v_wi * v_h
    if max_vol > 0 and load_profile["total_volume_cm3"] > max_vol:
        return False, "Total order cargo volume exceeds vehicle cargo bay capacity."

    return True, "Fits within configured vehicle weight and cargo dimensions."


def compute_shipping_fee_for_type(vehicle_type_row, distance_km):
    """Calculate distance-based delivery fee for a vehicle_types row."""
    base_fee = float(vehicle_type_row["base_fee"] or 0.0)
    per_km = float(vehicle_type_row["per_km_rate"] or 0.0)
    add_charge = float(vehicle_type_row["additional_charge"] or 0.0)
    dist_component = round(per_km * max(0.0, float(distance_km)), 2)
    total_fee = round(base_fee + dist_component + add_charge, 2)
    return {
        "base_fee": round(base_fee, 2),
        "per_km_rate": round(per_km, 2),
        "distance_charge": dist_component,
        "additional_charge": round(add_charge, 2),
        "shipping_fee": total_fee,
    }


def evaluate_order_delivery_options(
    conn,
    items,
    address="",
    dest_lat=None,
    dest_lng=None,
    preferred_category=None,
):
    """
    Determine all suitable delivery vehicle categories, distance-based shipping fees,
    and the recommended vehicle category for a customer's cart/order.
    """
    min_order_amount = get_min_online_order_amount(conn)
    if not items:
        return {
            "min_order_amount": min_order_amount,
            "load_profile": calculate_order_load_profile([]),
            "distance_info": {"distance_km": 0.0, "duration_min": 0, "dest_lat": RML_DEPOT_LAT, "dest_lng": RML_DEPOT_LNG, "provider": "none"},
            "suitable_methods": [],
            "ineligible_reasons": {},
            "selected_method": None,
            "can_schedule": False,
            "unschedulable_reason": "Your cart is empty.",
        }

    load_profile = calculate_order_load_profile(items)
    distance_info = calculate_driving_distance(address, dest_lat, dest_lng)
    distance_km = distance_info["distance_km"]

    v_types = get_vehicle_types(conn, active_only=True)
    fleet_rows = [
        dict(r)
        for r in conn.execute("SELECT * FROM trucks WHERE status != 'maintenance' ORDER BY max_weight_kg ASC, id ASC").fetchall()
    ]
    fleet_by_cat = {}
    for f in fleet_rows:
        cat_k = (f.get("vehicle_category") or "heavy_truck").lower()
        fleet_by_cat.setdefault(cat_k, []).append(f)

    suitable_methods = []
    ineligible_reasons = {}

    for vt in v_types:
        cat_key = vt["category_key"]
        max_dist = float(vt["max_distance_km"] or 0.0)
        allows_oversized = int(vt.get("allows_oversized") or 0)

        if max_dist > 0 and distance_km > max_dist:
            ineligible_reasons[cat_key] = (
                f"Destination distance ({distance_km:.2f} km) exceeds {vt['display_name']} maximum range ({max_dist:.0f} km)."
            )
            continue

        cat_units = fleet_by_cat.get(cat_key, [])
        if not cat_units:
            ineligible_reasons[cat_key] = f"No operational {vt['display_name']} units are currently available in the fleet."
            continue

        fitting_units = []
        last_reject_reason = ""
        for unit in cat_units:
            fits, reason = check_vehicle_fits_load(unit, load_profile, allows_oversized=allows_oversized)
            if fits:
                fitting_units.append(unit)
            else:
                last_reject_reason = reason

        if not fitting_units:
            ineligible_reasons[cat_key] = last_reject_reason or f"Order exceeds {vt['display_name']} cargo capacity."
            continue

        fee_info = compute_shipping_fee_for_type(vt, distance_km)
        largest_unit = max(fitting_units, key=lambda u: float(u.get("max_weight_kg") or 0))
        suitable_methods.append({
            "category_key": cat_key,
            "display_name": vt["display_name"],
            "icon": VEHICLE_CATEGORY_ICONS.get(cat_key, "bi-truck"),
            "description": vt.get("description") or "",
            "distance_km": distance_km,
            "max_distance_km": max_dist,
            "base_fee": fee_info["base_fee"],
            "per_km_rate": fee_info["per_km_rate"],
            "distance_charge": fee_info["distance_charge"],
            "additional_charge": fee_info["additional_charge"],
            "shipping_fee": fee_info["shipping_fee"],
            "available_units_count": len(fitting_units),
            "fitting_unit_ids": [u["id"] for u in fitting_units],
            "max_weight_kg": float(largest_unit["max_weight_kg"]),
            "cargo_dims_label": f"{largest_unit['max_length_cm']:.0f}×{largest_unit['max_width_cm']:.0f}×{largest_unit['max_height_cm']:.0f} cm",
        })

    selected_method = None
    if suitable_methods:
        if preferred_category:
            selected_method = next((m for m in suitable_methods if m["category_key"] == preferred_category), None)
        if not selected_method:
            # Automatically pick the smallest suitable & most cost-effective vehicle (e.g., motorcycle for small orders)
            selected_method = suitable_methods[0]

    unschedulable_reason = ""
    if not suitable_methods:
        if ineligible_reasons:
            # Surface the highest-capacity vehicle's reason as the primary explanation
            last_key = list(ineligible_reasons.keys())[-1]
            unschedulable_reason = (
                f"This order cannot currently be scheduled for delivery: {ineligible_reasons[last_key]}"
            )
        else:
            unschedulable_reason = "No delivery vehicles are currently available to fulfill this order."

    return {
        "min_order_amount": min_order_amount,
        "load_profile": load_profile,
        "distance_info": distance_info,
        "suitable_methods": suitable_methods,
        "ineligible_reasons": ineligible_reasons,
        "selected_method": selected_method,
        "can_schedule": len(suitable_methods) > 0,
        "unschedulable_reason": unschedulable_reason,
    }
