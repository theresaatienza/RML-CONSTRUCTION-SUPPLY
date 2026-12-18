from flask import session
from app.utils.helpers import normalize_image_url
from app.services.shipping_service import evaluate_order_delivery_options


def get_customer_cart_details(
    conn,
    user_id,
    address_override=None,
    preferred_vehicle_category=None,
    auto_adjust=True,
):
    """
    Retrieve customer's active cart items with real-time product prices, stocks, weights,
    and dimensions from the database. Automatically evaluates suitable delivery vehicles,
    driving distance, distance-based shipping fee, and the ₱2,000 minimum online order rule.
    When auto_adjust=False (strict checkout confirmation mode), any inactive product,
    unavailable variation, zero-stock item, or quantity exceeding live stock is recorded
    in validation_errors without silently mutating or dropping cart rows.
    """
    where_clause = "WHERE ci.user_id = ? AND p.is_active = 1" if auto_adjust else "WHERE ci.user_id = ?"
    join_type = "JOIN" if auto_adjust else "LEFT JOIN"
    cart_sql = f"""
        SELECT ci.id AS cart_item_id, ci.user_id, ci.product_id, ci.variation_id, ci.quantity,
               p.id AS real_product_id, p.name AS product_name, p.unit AS product_unit, p.price AS product_base_price,
               p.stock_quantity AS product_stock, p.image_url, p.is_active,
               COALESCE(p.weight_kg, 1.0) AS product_weight_kg,
               COALESCE(p.length_cm, 25.0) AS length_cm,
               COALESCE(p.width_cm, 20.0) AS width_cm,
               COALESCE(p.height_cm, 15.0) AS height_cm,
               COALESCE(p.requires_truck, 0) AS requires_truck,
               pv.variation_name, pv.price AS variation_price, pv.unit AS variation_unit,
               pv.stock_quantity AS variation_stock, pv.image_url AS variation_image_url,
               pv.is_available AS variation_available, pv.weight_kg AS variation_weight_kg
        FROM cart_items ci
        {join_type} products p ON ci.product_id = p.id
        LEFT JOIN product_variations pv ON ci.variation_id = pv.id
        {where_clause}
        ORDER BY ci.id ASC
    """
    rows = conn.execute(cart_sql, (user_id,)).fetchall()

    # Migration fallback: if database cart is empty, check legacy session['cart'] and migrate
    legacy_cart = session.get("cart", {}) if auto_adjust else {}
    if not rows and legacy_cart:
        for c_key, c_qty in legacy_cart.items():
            try:
                c_qty = int(c_qty)
                if c_qty <= 0:
                    continue
                parts = str(c_key).split(":")
                p_id = int(parts[0]) if parts[0].isdigit() else 0
                v_id = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else None
                if p_id > 0:
                    if v_id is not None:
                        existing_row = conn.execute(
                            "SELECT id, quantity FROM cart_items WHERE user_id = ? AND product_id = ? AND variation_id = ?",
                            (user_id, p_id, v_id),
                        ).fetchone()
                    else:
                        existing_row = conn.execute(
                            "SELECT id, quantity FROM cart_items WHERE user_id = ? AND product_id = ? AND variation_id IS NULL",
                            (user_id, p_id),
                        ).fetchone()
                    if existing_row:
                        conn.execute(
                            "UPDATE cart_items SET quantity = ? WHERE id = ?",
                            (int(existing_row["quantity"]) + c_qty, existing_row["id"]),
                        )
                    else:
                        conn.execute(
                            "INSERT INTO cart_items (user_id, product_id, variation_id, quantity) VALUES (?, ?, ?, ?)",
                            (user_id, p_id, v_id, c_qty),
                        )
            except Exception:
                pass
        conn.commit()
        rows = conn.execute(cart_sql, (user_id,)).fetchall()

    cart_items = []
    subtotal = 0.0
    total_qty = 0
    has_out_of_stock = False
    validation_errors = []

    for r in rows:
        if not r["real_product_id"] or not r["is_active"]:
            p_label = r["product_name"] or f"Product #{r['product_id']}"
            validation_errors.append(f"{p_label} is no longer active or available.")
            continue

        var_id = r["variation_id"]
        if var_id and (r["variation_price"] is None or not r["variation_available"]):
            if auto_adjust:
                conn.execute("DELETE FROM cart_items WHERE id = ?", (r["cart_item_id"],))
                conn.commit()
            else:
                v_label = f"{r['product_name']} ({r['variation_name']})" if r["variation_name"] else r["product_name"]
                validation_errors.append(f"{v_label} variation is no longer available.")
            continue

        if var_id and r["variation_price"] is not None:
            unit_price = float(r["variation_price"])
            unit_label = r["variation_unit"] or r["product_unit"]
            display_name = f"{r['product_name']} ({r['variation_name']})"
            available_stock = int(r["variation_stock"] or 0)
            unit_weight_kg = float(r["variation_weight_kg"] if r["variation_weight_kg"] is not None else r["product_weight_kg"])
        else:
            unit_price = float(r["product_base_price"])
            unit_label = r["product_unit"]
            display_name = r["product_name"]
            available_stock = int(r["product_stock"] or 0)
            unit_weight_kg = float(r["product_weight_kg"] or 1.0)

        qty = int(r["quantity"])
        if qty <= 0:
            validation_errors.append(f"Invalid quantity for {display_name}.")
            continue
        if available_stock <= 0:
            has_out_of_stock = True
            validation_errors.append(f"{display_name} is currently out of stock.")
        elif qty > available_stock:
            if auto_adjust:
                qty = available_stock
                conn.execute(
                    "UPDATE cart_items SET quantity = ?, updated_at = datetime('now', 'localtime') WHERE id = ?",
                    (qty, r["cart_item_id"]),
                )
                conn.commit()
            else:
                validation_errors.append(
                    f"Insufficient stock for {display_name}: requested {qty}, available {available_stock}."
                )

        line_total = round(qty * unit_price, 2)
        line_weight_kg = round(qty * unit_weight_kg, 2)
        subtotal += line_total
        total_qty += qty

        cart_items.append({
            "cart_item_id": r["cart_item_id"],
            "product_id": r["product_id"],
            "variation_id": var_id,
            "product_name": r["product_name"],
            "variation_name": r["variation_name"],
            "display_name": display_name,
            "unit": unit_label,
            "price": unit_price,
            "stock": available_stock,
            "quantity": qty,
            "line_total": line_total,
            "weight_kg": unit_weight_kg,
            "line_weight_kg": line_weight_kg,
            "length_cm": float(r["length_cm"] or 25.0),
            "width_cm": float(r["width_cm"] or 20.0),
            "height_cm": float(r["height_cm"] or 15.0),
            "requires_truck": int(r["requires_truck"] or 0),
            "image_url": normalize_image_url((r["variation_image_url"] if var_id and r["variation_image_url"] else None) or r["image_url"]),
            "is_in_stock": available_stock > 0,
            "product": {
                "id": r["product_id"],
                "name": r["product_name"],
                "unit": r["product_unit"],
                "price": r["product_base_price"],
                "stock_quantity": r["product_stock"],
                "image_url": r["image_url"],
            },
            "variation": {
                "id": var_id,
                "variation_name": r["variation_name"],
                "price": r["variation_price"],
                "unit": r["variation_unit"],
                "stock_quantity": r["variation_stock"],
            } if var_id else None,
            "cart_key": f"{r['product_id']}:{var_id}" if var_id else str(r["product_id"]),
        })

    subtotal = round(subtotal, 2)

    target_address = address_override
    if target_address is None and user_id:
        u_row = conn.execute("SELECT address FROM users WHERE id = ?", (user_id,)).fetchone()
        target_address = (u_row["address"] or "Lipa City, Batangas") if u_row else "Lipa City, Batangas"

    delivery_eval = evaluate_order_delivery_options(
        conn,
        cart_items,
        address=target_address or "Lipa City, Batangas",
        preferred_category=preferred_vehicle_category,
    )

    min_order_amount = delivery_eval["min_order_amount"]
    meets_min_order = subtotal >= min_order_amount
    min_order_shortfall = round(max(0.0, min_order_amount - subtotal), 2)

    selected_method = delivery_eval["selected_method"]
    delivery_fee = round(float(selected_method["shipping_fee"]), 2) if (cart_items and selected_method) else 0.00
    total_amount = round(subtotal + delivery_fee, 2)

    return {
        "items": cart_items,
        "subtotal": subtotal,
        "delivery_fee": delivery_fee,
        "total_amount": total_amount,
        "distinct_items_count": len(cart_items),
        "total_items_count": total_qty,
        "has_out_of_stock": has_out_of_stock,
        "validation_errors": validation_errors,
        "min_order_amount": min_order_amount,
        "meets_min_order": meets_min_order,
        "min_order_shortfall": min_order_shortfall,
        "delivery_eval": delivery_eval,
        "load_profile": delivery_eval["load_profile"],
        "distance_km": delivery_eval["distance_info"]["distance_km"],
        "suitable_methods": delivery_eval["suitable_methods"],
        "selected_method": selected_method,
        "can_schedule": delivery_eval["can_schedule"],
        "unschedulable_reason": delivery_eval["unschedulable_reason"],
    }
