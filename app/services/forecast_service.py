from datetime import date, datetime, timedelta
import math

VALID_HORIZONS = (7, 30, 90)
LOOKBACK_MAX_DAYS = 30
SLOW_MOVING_MIN_DAYS = 14

_UNIT_FORMS = {
    "bag": ("bag", "bags"),
    "bottle": ("bottle", "bottles"),
    "btl": ("bottle", "bottles"),
    "can": ("can", "cans"),
    "cu.yd": ("cubic yard", "cubic yards"),
    "gal": ("gallon", "gallons"),
    "kilo": ("kilo", "kilos"),
    "load": ("load", "loads"),
    "meter": ("meter", "meters"),
    "pair": ("pair", "pairs"),
    "pc": ("piece", "pieces"),
    "pcs": ("piece", "pieces"),
    "pouch": ("pouch", "pouches"),
    "roll": ("roll", "rolls"),
    "set": ("set", "sets"),
    "sheet": ("sheet", "sheets"),
    "ton": ("ton", "tons"),
    "truckload": ("truckload", "truckloads"),
    "tube": ("tube", "tubes"),
}


def _format_unit_word(unit, qty):
    """Return full, non-abbreviated singular or plural unit wording for plain-English UI labels."""
    raw = str(unit or "unit").strip().lower()
    if not raw:
        raw = "unit"
    forms = _UNIT_FORMS.get(raw)
    if forms:
        singular, plural = forms
    else:
        singular = raw
        if raw.endswith(("ch", "sh", "s", "x", "z")):
            plural = f"{raw}es"
        else:
            plural = f"{raw}s"
    return singular if abs(int(qty or 0)) == 1 else plural


def _parse_dt(val):
    """Parse PostgreSQL/SQLite timestamp or date values into a naive datetime."""
    if val is None:
        return None
    if isinstance(val, datetime):
        return val.replace(tzinfo=None)
    if isinstance(val, date):
        return datetime(val.year, val.month, val.day)
    raw = str(val).strip()
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(raw[:19] if fmt.endswith("%S") else raw[:10], fmt)
        except ValueError:
            continue
    return None


def _clean_date_arg(val):
    """Validate YYYY-MM-DD query parameter and return a date or None."""
    raw = str(val or "").strip()
    if len(raw) != 10:
        return None
    try:
        return datetime.strptime(raw, "%Y-%m-%d").date()
    except ValueError:
        return None


def _compute_y_ticks(max_val, plot_top=24, plot_bottom=198, steps=4):
    """Return clean rounded Y-axis tick steps and chart ceiling."""
    if max_val <= 0:
        ceiling = 10.0
    else:
        raw_step = max_val / steps
        magnitude = 10 ** math.floor(math.log10(raw_step)) if raw_step > 0 else 1
        nice = 1.0
        for cand in (1.0, 2.0, 2.5, 5.0, 10.0):
            if cand * magnitude >= raw_step:
                nice = cand * magnitude
                break
        ceiling = max(4.0, nice * steps)

    ticks = []
    height = plot_bottom - plot_top
    for i in range(steps + 1):
        val = ceiling * (i / steps)
        y = plot_bottom - (i / steps) * height
        label = str(int(round(val))) if ceiling >= 4 else f"{val:.1f}"
        ticks.append({"y": round(y, 1), "label": label, "value": val})
    return ceiling, ticks


def build_forecast_report(conn, args=None):
    """
    Build forward-looking demand, restocking, stock shortage, and slow-moving insights
    from live orders, order_items, products, and categories tables.
    """
    args = args or {}

    try:
        horizon_days = int((args.get("horizon") or 30))
    except (TypeError, ValueError):
        horizon_days = 30
    if horizon_days not in VALID_HORIZONS:
        horizon_days = 30

    category_id_filter = str(args.get("category_id") or "").strip()
    if category_id_filter and not category_id_filter.isdigit():
        category_id_filter = ""

    product_id_filter = str(args.get("product_id") or "").strip()
    if product_id_filter and not product_id_filter.isdigit():
        product_id_filter = ""

    start_date_arg = _clean_date_arg(args.get("start_date"))
    end_date_arg = _clean_date_arg(args.get("end_date"))
    if start_date_arg and end_date_arg and start_date_arg > end_date_arg:
        start_date_arg, end_date_arg = end_date_arg, start_date_arg

    table_q = str(args.get("q") or "").strip()
    table_status = str(args.get("status") or "all").strip().lower()
    if table_status not in ("all", "attention", "out_of_stock", "restock", "overstock", "sufficient"):
        table_status = "all"

    try:
        page = max(1, int(args.get("page") or 1))
    except (TypeError, ValueError):
        page = 1
    per_page = 10

    # 1. Fetch active products and active categories (exclude archived/discontinued SKUs)
    active_products_rows = conn.execute(
        """
        SELECT p.id, p.name, p.unit, p.stock_quantity, p.low_stock_threshold, p.price,
               p.category_id, COALESCE(c.name, 'Uncategorized') AS category_name
        FROM products p
        LEFT JOIN categories c ON p.category_id = c.id
        WHERE p.is_active = 1
        ORDER BY p.name ASC
        """
    ).fetchall()

    categories_map = {}
    products_by_id = {}
    for row in active_products_rows:
        prod = {
            "id": int(row["id"]),
            "name": row["name"],
            "unit": row["unit"] or "unit",
            "stock_quantity": max(0, int(row["stock_quantity"] or 0)),
            "low_stock_threshold": max(0, int(row["low_stock_threshold"] or 0)),
            "price": float(row["price"] or 0.0),
            "category_id": int(row["category_id"]) if row["category_id"] is not None else 0,
            "category_name": row["category_name"] or "Uncategorized",
        }
        products_by_id[prod["id"]] = prod
        if prod["category_id"]:
            categories_map[prod["category_id"]] = prod["category_name"]

    categories_dropdown = [
        {"id": cid, "name": cname}
        for cid, cname in sorted(categories_map.items(), key=lambda x: x[1].lower())
    ]

    # Narrow product selection if category or product filter is active
    scoped_products = []
    for prod in products_by_id.values():
        if category_id_filter and str(prod["category_id"]) != category_id_filter:
            continue
        if product_id_filter and str(prod["id"]) != product_id_filter:
            continue
        scoped_products.append(prod)
    scoped_ids = {p["id"] for p in scoped_products}

    products_dropdown = [
        {"id": p["id"], "name": p["name"], "category_id": p["category_id"]}
        for p in sorted(
            [
                p for p in products_by_id.values()
                if not category_id_filter or str(p["category_id"]) == category_id_filter
            ],
            key=lambda x: x["name"].lower(),
        )
    ]

    # 2. Fetch non-cancelled, non-rejected historical customer order lines for active products
    raw_lines = conn.execute(
        """
        SELECT oi.product_id, oi.quantity, o.id AS order_id, o.created_at
        FROM order_items oi
        JOIN orders o ON oi.order_id = o.id
        LEFT JOIN users u ON o.customer_id = u.id
        JOIN products p ON oi.product_id = p.id
        WHERE p.is_active = 1
          AND (u.id IS NULL OR u.role = 'customer')
          AND o.order_status NOT IN ('cancelled', 'rejected')
        ORDER BY o.created_at ASC
        """
    ).fetchall()

    # Global active store history metrics (used for honest data-sufficiency evaluation)
    all_valid_dates = set()
    all_valid_orders = set()
    valid_lines = []
    for line in raw_lines:
        dt = _parse_dt(line["created_at"])
        qty = int(line["quantity"] or 0)
        pid = int(line["product_id"] or 0)
        if not dt or qty <= 0 or pid not in products_by_id:
            continue
        d_only = dt.date()
        if start_date_arg and d_only < start_date_arg:
            continue
        if end_date_arg and d_only > end_date_arg:
            continue
        all_valid_dates.add(d_only)
        all_valid_orders.add(int(line["order_id"]))
        valid_lines.append({"product_id": pid, "qty": qty, "date": d_only, "order_id": int(line["order_id"])})

    # Fetch inventory_logs (stock_in / stock_out) safely for movement chart & combo overlay
    daily_stock_in = {}
    daily_stock_out = {}
    total_stock_in = 0
    total_stock_out = 0
    try:
        log_rows = conn.execute(
            """
            SELECT il.product_id, il.movement_type, il.quantity, il.created_at
            FROM inventory_logs il
            JOIN products p ON il.product_id = p.id
            WHERE p.is_active = 1
            ORDER BY il.created_at ASC
            """
        ).fetchall()
        for lr in log_rows:
            pid = int(lr["product_id"] or 0)
            if pid not in scoped_ids:
                continue
            ldt = _parse_dt(lr["created_at"])
            lqty = int(lr["quantity"] or 0)
            mtype = str(lr["movement_type"] or "").strip().lower()
            if not ldt or lqty <= 0 or mtype not in ("stock_in", "stock_out"):
                continue
            ld = ldt.date()
            if start_date_arg and ld < start_date_arg:
                continue
            if end_date_arg and ld > end_date_arg:
                continue
            if mtype == "stock_in":
                daily_stock_in[ld] = daily_stock_in.get(ld, 0) + lqty
                total_stock_in += lqty
            else:
                daily_stock_out[ld] = daily_stock_out.get(ld, 0) + lqty
                total_stock_out += lqty
    except Exception:
        pass

    if all_valid_dates:
        min_order_date = min(all_valid_dates)
        max_order_date = max(all_valid_dates)
        observed_calendar_days = (max_order_date - min_order_date).days + 1
        active_order_days = len(all_valid_dates)
        if start_date_arg and end_date_arg:
            lookback_days = max(1, (end_date_arg - start_date_arg).days + 1)
            lookback_start = start_date_arg
            max_order_date = end_date_arg
            observed_calendar_days = lookback_days
        else:
            lookback_days = min(LOOKBACK_MAX_DAYS, max(1, observed_calendar_days))
            lookback_start = max_order_date - timedelta(days=lookback_days - 1)
    else:
        min_order_date = None
        max_order_date = None
        observed_calendar_days = 0
        active_order_days = 0
        lookback_days = 0
        lookback_start = None

    has_history = bool(valid_lines and max_order_date is not None)
    slow_moving_ready = has_history and observed_calendar_days >= SLOW_MOVING_MIN_DAYS

    if not has_history:
        confidence_level = "No Historical Data"
        confidence_summary = (
            "No valid non-cancelled customer orders are recorded for active products. "
            "Demand projections cannot be computed until order history exists."
        )
    elif observed_calendar_days < SLOW_MOVING_MIN_DAYS or active_order_days < 5:
        confidence_level = "Limited Confidence (Preliminary Estimate)"
        confidence_summary = (
            f"Historical sales currently cover only {observed_calendar_days} calendar day(s) "
            f"({min_order_date.strftime('%b %d, %Y')} to {max_order_date.strftime('%b %d, %Y')}, "
            f"{active_order_days} active order day(s), {len(all_valid_orders)} valid order(s)). "
            f"All {horizon_days}-day figures are preliminary moving-average extrapolations and should not be treated as long-term statistical certainty."
        )
    elif observed_calendar_days < LOOKBACK_MAX_DAYS or active_order_days < 10:
        confidence_level = "Moderate Confidence"
        confidence_summary = (
            f"Calculated from {observed_calendar_days} calendar days of order history "
            f"({active_order_days} active order days). Longer 90-day projections remain directional until 30+ days accumulate."
        )
    else:
        confidence_level = "Standard Moving-Average Confidence"
        confidence_summary = (
            f"Calculated using a {lookback_days}-day moving average ending {max_order_date.strftime('%b %d, %Y')} "
            f"across {active_order_days} active order days."
        )

    # 3. Aggregate per-product historical demand inside lookback window + split-half trend comparison
    prod_window_units = {pid: 0 for pid in products_by_id}
    prod_total_units = {pid: 0 for pid in products_by_id}
    prod_order_dates = {pid: set() for pid in products_by_id}
    prod_first_half_units = {pid: 0 for pid in products_by_id}
    prod_second_half_units = {pid: 0 for pid in products_by_id}
    daily_scoped_units = {}

    if has_history:
        first_half_days = max(1, lookback_days // 2)
        second_half_start = lookback_start + timedelta(days=first_half_days)
        second_half_days = max(1, (max_order_date - second_half_start).days + 1)
    else:
        first_half_days = 1
        second_half_start = None
        second_half_days = 1

    for item in valid_lines:
        pid = item["product_id"]
        qty = item["qty"]
        d = item["date"]
        prod_total_units[pid] += qty
        if d >= lookback_start:
            prod_window_units[pid] += qty
            prod_order_dates[pid].add(d)
            if lookback_days >= 2 and second_half_start is not None:
                if d < second_half_start:
                    prod_first_half_units[pid] += qty
                else:
                    prod_second_half_units[pid] += qty
            if pid in scoped_ids:
                daily_scoped_units[d] = daily_scoped_units.get(d, 0) + qty

    # 4. Build per-product inventory forecasts, restock logic, shortage risk, and slow-moving list
    product_forecasts = []
    restock_rows = []
    shortage_risks = []
    slow_moving_products = []

    increasing_demand_count = 0
    decreasing_demand_count = 0
    limited_history_demand_count = 0

    for prod in scoped_products:
        pid = prod["id"]
        stock = prod["stock_quantity"]
        threshold = prod["low_stock_threshold"]
        units_win = prod_window_units[pid]
        distinct_days = len(prod_order_dates[pid])

        avg_daily = (units_win / lookback_days) if (has_history and lookback_days > 0) else 0.0
        proj_float = avg_daily * horizon_days
        projected_demand = math.ceil(proj_float) if proj_float > 0 else 0
        proj_90d = math.ceil(avg_daily * 90) if avg_daily > 0 else 0

        # Trend analysis (only classify Increasing/Decreasing/Stable when >= 2 distinct order days exist)
        if units_win == 0:
            trend_label = "No Recent Sales"
            trend_tone = "neutral"
        elif distinct_days < 2 or lookback_days < 2:
            trend_label = "Limited History"
            trend_tone = "muted"
            limited_history_demand_count += 1
        else:
            first_rate = prod_first_half_units[pid] / first_half_days
            second_rate = prod_second_half_units[pid] / second_half_days
            if first_rate == 0 and second_rate > 0:
                trend_label = "Increasing"
                trend_tone = "increasing"
                increasing_demand_count += 1
            elif first_rate > 0 and ((second_rate - first_rate) / first_rate) >= 0.15:
                trend_label = "Increasing"
                trend_tone = "increasing"
                increasing_demand_count += 1
            elif first_rate > 0 and ((first_rate - second_rate) / first_rate) >= 0.15:
                trend_label = "Decreasing"
                trend_tone = "decreasing"
                decreasing_demand_count += 1
            else:
                trend_label = "Stable"
                trend_tone = "neutral"

        # Restocking Status & Suggested Quantity (NO arbitrary safety buffers)
        needs_restock = (stock <= threshold) or (units_win > 0 and stock < projected_demand)
        if needs_restock:
            status_label = "Restock Soon"
            status_tone = "danger"
            if units_win > 0:
                target_level = max(projected_demand, threshold)
                suggested_qty = max(0, target_level - stock)
                if projected_demand >= threshold:
                    calc_note = (
                        f"Projected {horizon_days}d demand ({projected_demand}) - current stock ({stock})"
                    )
                else:
                    calc_note = (
                        f"Configured threshold ({threshold}) - current stock ({stock})"
                    )
                if observed_calendar_days < SLOW_MOVING_MIN_DAYS or distinct_days < 2:
                    calc_note += " · Preliminary estimate"
            else:
                suggested_qty = None
                calc_note = (
                    f"Stock ({stock}) <= threshold ({threshold}); no sales in window to derive demand quantity"
                )
        elif units_win > 0 and stock > threshold and (
            (slow_moving_ready and stock >= max(threshold * 2, proj_90d * 2))
            or (proj_90d > 0 and stock >= proj_90d * 3)
        ):
            status_label = "Overstock Risk"
            status_tone = "warning"
            suggested_qty = 0
            calc_note = (
                f"Stock ({stock}) exceeds 3x projected 90-day demand ({proj_90d})"
            )
            if not slow_moving_ready:
                calc_note += " · Preliminary (short window)"
        else:
            status_label = "Sufficient Stock"
            status_tone = "success"
            suggested_qty = 0
            if units_win > 0:
                calc_note = f"Covers {horizon_days}d demand ({projected_demand}) and threshold ({threshold})"
            else:
                calc_note = f"Above threshold ({threshold}); 0 units ordered in window"

        entry = {
            "id": pid,
            "name": prod["name"],
            "unit": prod["unit"],
            "category_id": prod["category_id"],
            "category_name": prod["category_name"],
            "stock_quantity": stock,
            "low_stock_threshold": threshold,
            "units_sold": units_win,
            "order_days": distinct_days,
            "avg_daily_demand": round(avg_daily, 2),
            "projected_demand": projected_demand,
            "trend_label": trend_label,
            "trend_tone": trend_tone,
            "status_label": status_label,
            "status_tone": status_tone,
            "suggested_restock_qty": suggested_qty,
            "calculation_explanation": calc_note,
            "shortage_gap": max(0, projected_demand - stock) if units_win > 0 else 0,
        }
        product_forecasts.append(entry)

        if status_label == "Restock Soon" or status_label == "Overstock Risk" or units_win > 0:
            restock_rows.append(entry)

        # Stock Shortage Risk Assessment (never invent unsupported run-out calendar dates)
        if stock == 0 or stock <= threshold or (units_win > 0 and stock < projected_demand):
            if stock == 0 and units_win > 0:
                risk_level = "High Risk (Out of Stock)"
                risk_rank = 0
                reason = (
                    f"0 {prod['unit']} on hand, while {units_win} {prod['unit']} were ordered across "
                    f"{distinct_days} active day(s) in the observed window."
                )
                action = (
                    f"Prioritize replenishment; preliminary {horizon_days}-day target is {suggested_qty} {prod['unit']} "
                    f"(verify actual demand if single bulk order)."
                )
            elif stock == 0:
                risk_level = "Out of Stock"
                risk_rank = 1
                reason = f"0 {prod['unit']} remaining (reorder threshold is {threshold}), with 0 orders in window."
                action = "Confirm supplier availability and restock at least to reorder threshold if active."
            elif stock <= threshold and units_win > 0 and stock < projected_demand:
                risk_level = "High Risk (Low Stock & Deficit)"
                risk_rank = 1
                reason = (
                    f"Current stock ({stock}) is below both reorder threshold ({threshold}) and "
                    f"projected {horizon_days}-day demand ({projected_demand})."
                )
                action = f"Review purchase order for approx. {suggested_qty} {prod['unit']} (preliminary)."
            elif stock <= threshold:
                risk_level = "Below Threshold"
                risk_rank = 2
                reason = (
                    f"Current stock ({stock}) is at or below reorder threshold ({threshold}); "
                    f"{horizon_days}-day projected demand is {projected_demand} {prod['unit']}."
                )
                action = "Schedule replenishment review before stock reaches zero."
            else:
                risk_level = "Projected Deficit"
                risk_rank = 2
                reason = (
                    f"Current stock ({stock}) covers reorder threshold ({threshold}), but falls short of "
                    f"projected {horizon_days}-day demand ({projected_demand}) by {projected_demand - stock} {prod['unit']}."
                )
                action = (
                    f"Monitor depletion rate closely; consider replenishing {suggested_qty} {prod['unit']} "
                    f"if order frequency continues."
                )

            shortage_risks.append({
                "id": pid,
                "name": prod["name"],
                "category_name": prod["category_name"],
                "unit": prod["unit"],
                "stock_quantity": stock,
                "low_stock_threshold": threshold,
                "projected_demand": projected_demand,
                "shortage_gap": max(0, projected_demand - stock) if units_win > 0 else 0,
                "risk_level": risk_level,
                "risk_rank": risk_rank,
                "reason": reason,
                "recommended_action": action,
            })

        # Slow-Moving Analysis (ONLY populate once observed span meets SLOW_MOVING_MIN_DAYS = 14)
        if slow_moving_ready and stock > 0:
            is_low_velocity = (units_win == 0) or (avg_daily <= 0.15)
            if is_low_velocity:
                is_overstocked = stock >= max(threshold * 2, 50) and (units_win == 0 or stock >= max(1, proj_90d) * 3)
                slow_moving_products.append({
                    "id": pid,
                    "name": prod["name"],
                    "category_name": prod["category_name"],
                    "unit": prod["unit"],
                    "stock_quantity": stock,
                    "units_sold": units_win,
                    "avg_daily_demand": round(avg_daily, 2),
                    "classification": "Overstock Risk" if is_overstocked else "Low Movement",
                    "recommendation": (
                        "Pause additional purchasing and review pricing or bundle promotions to clear excess inventory."
                        if is_overstocked
                        else "Monitor turnover over next cycle and reorder only on confirmed customer demand."
                    ),
                })

    # Sort tables cleanly by urgency / volume
    status_order = {"Restock Soon": 0, "Overstock Risk": 1, "Sufficient Stock": 2}
    restock_rows.sort(
        key=lambda r: (
            status_order.get(r["status_label"], 9),
            -(r["shortage_gap"] or 0),
            -r["projected_demand"],
            r["stock_quantity"],
            r["name"].lower(),
        )
    )
    shortage_risks.sort(key=lambda r: (r["risk_rank"], r["stock_quantity"], -r["projected_demand"], r["name"].lower()))
    slow_moving_products.sort(key=lambda r: (r["units_sold"], -r["stock_quantity"], r["name"].lower()))

    restock_needed_count = sum(1 for r in product_forecasts if r["status_label"] == "Restock Soon")
    shortage_risk_count = len(shortage_risks)

    # 4b. Inventory Overview Doughnut Dataset (Active Inventory Condition Breakdown)
    suff_count = sum(1 for p in scoped_products if p["stock_quantity"] > p["low_stock_threshold"])
    low_count = sum(1 for p in scoped_products if 0 < p["stock_quantity"] <= p["low_stock_threshold"])
    oos_count = sum(1 for p in scoped_products if p["stock_quantity"] <= 0)
    total_scoped_inv = len(scoped_products)
    circumference = 2 * math.pi * 58.0  # 364.42px matching r=58 SVG ring

    inv_specs = [
        ("sufficient", "Sufficient Stock", suff_count, "#142235"),
        ("low", "Low Stock", low_count, "#7D8DA1"),
        ("out", "Out of Stock", oos_count, "#C83227"),
    ]
    inventory_slices = []
    running_offset = 0.0
    for key, label, cnt, color in inv_specs:
        pct = round((cnt / total_scoped_inv) * 100.0, 1) if total_scoped_inv > 0 else 0.0
        dash_len = round((cnt / total_scoped_inv) * circumference, 2) if total_scoped_inv > 0 else 0.0
        inventory_slices.append({
            "key": key,
            "label": label,
            "count": cnt,
            "percentage": pct,
            "color": color,
            "dash_length": dash_len,
            "dash_offset": round(running_offset, 2),
        })
        running_offset += dash_len

    inventory_overview = {
        "total": total_scoped_inv,
        "circumference": round(circumference, 2),
        "slices": inventory_slices,
    }

    # 4c. Product Stock Needs (Sorted by urgency: Out of Stock -> Short by N -> Enough Stock)
    ranked_candidates = [r for r in product_forecasts if r["projected_demand"] > 0]

    def _need_sort_key(r):
        if r["stock_quantity"] <= 0:
            urg = 0
        elif r["stock_quantity"] < r["projected_demand"]:
            urg = 1
        else:
            urg = 2
        shortage = max(0, r["projected_demand"] - r["stock_quantity"])
        return (urg, -shortage, -r["projected_demand"], -r["units_sold"], r["name"].lower())

    ranked_candidates.sort(key=_need_sort_key)
    demand_ranking_top = ranked_candidates[:6]
    max_scale = max(
        [max(r["projected_demand"], r["stock_quantity"]) for r in demand_ranking_top] + [1]
    )
    demand_ranking = []
    for r in demand_ranking_top:
        proj_pct = round((r["projected_demand"] / max_scale) * 100.0, 1)
        stock_pct = round((r["stock_quantity"] / max_scale) * 100.0, 1)
        diff = r["stock_quantity"] - r["projected_demand"]
        shortage_qty = max(0, r["projected_demand"] - r["stock_quantity"])
        if r["stock_quantity"] <= 0:
            need_status = "Out of Stock"
            need_status_tone = "out"
        elif r["stock_quantity"] < r["projected_demand"]:
            need_status = f"Short by {shortage_qty:,}"
            need_status_tone = "short"
        else:
            need_status = "Enough Stock"
            need_status_tone = "ok"
        demand_ranking.append({
            "id": r["id"],
            "name": r["name"],
            "unit": r["unit"],
            "expected_unit": _format_unit_word(r["unit"], r["projected_demand"]),
            "available_unit": _format_unit_word(r["unit"], r["stock_quantity"]),
            "shortage_qty": shortage_qty,
            "shortage_unit": _format_unit_word(r["unit"], shortage_qty),
            "need_status": need_status,
            "need_status_tone": need_status_tone,
            "category_name": r["category_name"],
            "projected_demand": r["projected_demand"],
            "stock_quantity": r["stock_quantity"],
            "stock_difference": diff,
            "avg_daily_demand": r["avg_daily_demand"],
            "bar_pct": proj_pct,
            "proj_pct": proj_pct,
            "stock_pct": stock_pct,
            "is_deficit": r["stock_quantity"] < r["projected_demand"],
        })

    # Compact Inventory Restocking & Shortage Analysis Rows (ALL scoped active products, prioritized by risk)
    all_inventory_rows = []
    for r in product_forecasts:
        stock_qty = r["stock_quantity"]
        proj_qty = r["projected_demand"]
        diff = stock_qty - proj_qty  # Current Stock - Projected Demand

        if stock_qty <= 0:
            disp_status = "Out of Stock"
            disp_tone = "out_of_stock"
            priority_rank = 0
            action_text = "Replenishment required" if r["units_sold"] > 0 else "Verify demand"
            est_note = (
                f"~{r['suggested_restock_qty']} {r['unit']} est."
                if (r["suggested_restock_qty"] is not None and r["suggested_restock_qty"] > 0)
                else ""
            )
        elif r["status_label"] == "Restock Soon":
            disp_status = "Restock Soon"
            disp_tone = "restock"
            priority_rank = 1 if stock_qty <= r["low_stock_threshold"] else 2
            action_text = "Replenishment required" if stock_qty <= r["low_stock_threshold"] else "Monitor inventory"
            est_note = (
                f"~{r['suggested_restock_qty']} {r['unit']} est."
                if (r["suggested_restock_qty"] is not None and r["suggested_restock_qty"] > 0)
                else ""
            )
        elif r["status_label"] == "Overstock Risk":
            disp_status = "Overstock Risk"
            disp_tone = "overstock"
            priority_rank = 3
            action_text = "Hold purchasing"
            est_note = ""
        else:
            disp_status = "Sufficient Stock"
            disp_tone = "sufficient"
            priority_rank = 4
            action_text = "No immediate action"
            est_note = ""

        detail_tip = action_text + (f" ({est_note})" if est_note else "")
        all_inventory_rows.append({
            **r,
            "available_unit": _format_unit_word(r["unit"], stock_qty),
            "expected_unit": _format_unit_word(r["unit"], proj_qty),
            "diff_unit": _format_unit_word(r["unit"], abs(diff)),
            "stock_difference": diff,
            "display_status": disp_status,
            "display_tone": disp_tone,
            "priority_rank": priority_rank,
            "recommended_action": action_text,
            "estimate_note": est_note,
            "detail_tooltip": detail_tip,
        })

    all_inventory_rows.sort(
        key=lambda x: (x["priority_rank"], x["stock_difference"], -x["projected_demand"], x["name"].lower())
    )
    attention_rows = [r for r in all_inventory_rows if r["display_status"] != "Sufficient Stock"]

    # 5. Build SVG Combo Chart (Historical Demand + Stock Out Movement vs Projected Demand)
    chart_data = _build_demand_chart_svg(
        daily_scoped_units=daily_scoped_units,
        daily_stock_out=daily_stock_out,
        lookback_start=lookback_start,
        max_order_date=max_order_date,
        lookback_days=lookback_days,
        horizon_days=horizon_days,
    )

    # 5b. Inventory Movement Summary (Stock In vs Stock Out)
    movement_days = sorted(set(daily_stock_in.keys()) | set(daily_stock_out.keys()))
    max_move_day = max(
        [max(daily_stock_in.get(d, 0), daily_stock_out.get(d, 0)) for d in movement_days] + [1]
    )
    movement_daily_bars = []
    for d in movement_days[-6:]:
        s_in = int(daily_stock_in.get(d, 0))
        s_out = int(daily_stock_out.get(d, 0))
        movement_daily_bars.append({
            "label": d.strftime("%b %d"),
            "stock_in": s_in,
            "stock_out": s_out,
            "in_pct": round((s_in / max_move_day) * 100.0, 1),
            "out_pct": round((s_out / max_move_day) * 100.0, 1),
        })
    max_move_total = max(total_stock_in, total_stock_out, 1)
    movement_summary = {
        "has_data": bool(total_stock_in or total_stock_out),
        "total_stock_in": total_stock_in,
        "total_stock_out": total_stock_out,
        "net_change": total_stock_in - total_stock_out,
        "in_pct": round((total_stock_in / max_move_total) * 100.0, 1),
        "out_pct": round((total_stock_out / max_move_total) * 100.0, 1),
        "daily_bars": movement_daily_bars,
    }

    # 5c. Filtered & Paginated Product Stock Details Table
    filtered_table_rows = []
    q_lower = table_q.lower()
    for r in all_inventory_rows:
        if q_lower and q_lower not in r["name"].lower() and q_lower not in r["category_name"].lower():
            continue
        if table_status == "attention" and r["display_status"] == "Sufficient Stock":
            continue
        elif table_status in ("out_of_stock", "restock", "overstock", "sufficient") and r["display_tone"] != table_status:
            continue
        filtered_table_rows.append(r)

    total_table_rows = len(filtered_table_rows)
    total_pages = max(1, math.ceil(total_table_rows / per_page)) if total_table_rows > 0 else 1
    if page > total_pages:
        page = total_pages
    start_slice = (page - 1) * per_page
    end_slice = start_slice + per_page
    paged_table_rows = filtered_table_rows[start_slice:end_slice]
    table_pagination = {
        "rows": paged_table_rows,
        "page": page,
        "per_page": per_page,
        "total_rows": total_table_rows,
        "total_pages": total_pages,
        "start_num": (start_slice + 1) if total_table_rows > 0 else 0,
        "end_num": min(end_slice, total_table_rows),
        "has_prev": page > 1,
        "has_next": page < total_pages,
        "pages": list(range(1, total_pages + 1)),
    }

    # 6. Dynamic Priority Groups (Critical / Monitor / Stable) — only non-empty buckets shown
    critical_items = [
        r for r in all_inventory_rows
        if r["stock_quantity"] <= 0 or r["stock_quantity"] <= r["low_stock_threshold"]
    ]
    critical_ids = {r["id"] for r in critical_items}
    monitor_items = [
        r for r in all_inventory_rows
        if r["id"] not in critical_ids
        and (r["stock_difference"] < 0 or r["display_status"] == "Overstock Risk")
    ]
    monitor_ids = {r["id"] for r in monitor_items}
    stable_items = [
        r for r in all_inventory_rows
        if r["id"] not in critical_ids and r["id"] not in monitor_ids
    ]

    priority_groups = []
    if critical_items:
        priority_groups.append({
            "key": "critical",
            "label": "Critical",
            "count": len(critical_items),
            "tone": "critical",
            "items": critical_items,
        })
    if monitor_items:
        priority_groups.append({
            "key": "monitor",
            "label": "Monitor",
            "count": len(monitor_items),
            "tone": "monitor",
            "items": monitor_items,
        })
    if stable_items:
        priority_groups.append({
            "key": "stable",
            "label": "Stable",
            "count": len(stable_items),
            "tone": "stable",
            "items": stable_items,
        })

    # Keep lightweight backward-compatible recommendations list if needed externally
    recommendations = [
        {
            "category": g["label"],
            "heading": g["label"],
            "title": f"{g['count']} product{'s' if g['count'] != 1 else ''}",
            "tone": g["tone"],
        }
        for g in priority_groups
    ]

    # Concise, non-repetitive business recommendations (max 3 decision-level items)
    oos_active_count = sum(1 for r in all_inventory_rows if r["stock_quantity"] <= 0 and r["units_sold"] > 0)
    shortage_stocked_count = sum(
        1 for r in all_inventory_rows if r["stock_quantity"] > 0 and r["projected_demand"] > r["stock_quantity"]
    )
    action_recommendations = []
    if oos_active_count > 0:
        action_recommendations.append(
            f"Restock {oos_active_count} out-of-stock product{'s' if oos_active_count != 1 else ''} with recent customer orders first."
        )
    if shortage_stocked_count > 0:
        action_recommendations.append(
            f"Plan supplier replenishment for {shortage_stocked_count} product{'s' if shortage_stocked_count != 1 else ''} expected to run short within {horizon_days} days."
        )
    if movement_summary["has_data"] and movement_summary["net_change"] < 0 and len(action_recommendations) < 3:
        action_recommendations.append(
            f"Stock leaving inventory ({movement_summary['total_stock_out']:,} units) exceeded incoming stock ({movement_summary['total_stock_in']:,} units) in this period."
        )
    elif slow_moving_ready and slow_moving_products and len(action_recommendations) < 3:
        action_recommendations.append(
            f"Pause reordering on {len(slow_moving_products)} slow-moving product{'s' if len(slow_moving_products) != 1 else ''} until current inventory clears."
        )

    # Unobtrusive plain-English data confidence note
    day_word = "day" if observed_calendar_days == 1 else "days"
    if not has_history:
        confidence_badge = "No sales data · 0 days"
        confidence_short = "No past order history found for this filter. Estimates are unavailable until orders are recorded."
    elif observed_calendar_days < SLOW_MOVING_MIN_DAYS:
        confidence_badge = f"Limited data · {observed_calendar_days} {day_word}"
        confidence_short = (
            f"Preliminary estimate based on {observed_calendar_days} calendar {day_word} of sales history "
            f"({min_order_date.strftime('%b %d')} - {max_order_date.strftime('%b %d, %Y')}). "
            f"Because historical data is limited, treat projections as rough guides rather than guaranteed predictions."
        )
    elif observed_calendar_days < LOOKBACK_MAX_DAYS:
        confidence_badge = f"Moderate data · {observed_calendar_days} {day_word}"
        confidence_short = (
            f"Based on {observed_calendar_days} calendar {day_word} of sales history "
            f"({min_order_date.strftime('%b %d')} - {max_order_date.strftime('%b %d, %Y')}). Longer horizons remain directional."
        )
    else:
        confidence_badge = f"Standard window · {lookback_days} days"
        confidence_short = (
            f"Calculated from a {lookback_days}-day moving average ending {max_order_date.strftime('%b %d, %Y')} "
            f"({observed_calendar_days} total {day_word} observed)."
        )

    products_in_stock_count = sum(1 for p in scoped_products if p["stock_quantity"] > 0)
    demand_exceeds_stock_count = sum(1 for r in product_forecasts if r["projected_demand"] > r["stock_quantity"])
    total_projected_demand = sum(r["projected_demand"] for r in product_forecasts)

    return {
        "filters": {
            "horizon": horizon_days,
            "category_id": category_id_filter,
            "product_id": product_id_filter,
            "start_date": start_date_arg.strftime("%Y-%m-%d") if start_date_arg else "",
            "end_date": end_date_arg.strftime("%Y-%m-%d") if end_date_arg else "",
            "q": table_q,
            "status": table_status,
            "page": page,
            "categories_dropdown": categories_dropdown,
            "products_dropdown": products_dropdown,
        },
        "data_quality": {
            "has_history": has_history,
            "observed_calendar_days": observed_calendar_days,
            "active_order_days": active_order_days,
            "lookback_days": lookback_days,
            "valid_orders_count": len(all_valid_orders),
            "min_date_label": min_order_date.strftime("%b %d, %Y") if min_order_date else "N/A",
            "max_date_label": max_order_date.strftime("%b %d, %Y") if max_order_date else "N/A",
            "confidence_level": confidence_level,
            "confidence_summary": confidence_summary,
            "confidence_short": confidence_short,
            "confidence_badge": confidence_badge,
            "is_preliminary": (not has_history) or (observed_calendar_days < SLOW_MOVING_MIN_DAYS),
            "slow_moving_ready": slow_moving_ready,
            "slow_moving_min_days": SLOW_MOVING_MIN_DAYS,
        },
        "kpis": {
            "restock_needed_count": restock_needed_count,
            "shortage_risk_count": shortage_risk_count,
            "increasing_demand_count": increasing_demand_count,
            "decreasing_demand_count": decreasing_demand_count,
            "limited_history_demand_count": limited_history_demand_count,
            "slow_moving_count": len(slow_moving_products) if slow_moving_ready else None,
            "active_products_evaluated": len(scoped_products),
            "sufficient_stock_count": suff_count,
            "products_in_stock_count": products_in_stock_count,
            "low_stock_count": low_count,
            "out_of_stock_count": oos_count,
            "demand_exceeds_stock_count": demand_exceeds_stock_count,
            "total_projected_demand": total_projected_demand,
        },
        "chart": chart_data,
        "inventory_overview": inventory_overview,
        "demand_ranking": demand_ranking,
        "movement_summary": movement_summary,
        "attention_rows": attention_rows,
        "all_inventory_rows": all_inventory_rows,
        "table_pagination": table_pagination,
        "priority_groups": priority_groups,
        "has_priority_issues": bool(critical_items or monitor_items),
        "restock_rows": restock_rows,
        "shortage_risks": shortage_risks,
        "slow_moving_products": slow_moving_products,
        "recommendations": recommendations,
        "action_recommendations": action_recommendations,
    }


def _build_demand_chart_svg(
    daily_scoped_units,
    daily_stock_out,
    lookback_start,
    max_order_date,
    lookback_days,
    horizon_days,
):
    """Build deterministic SVG coordinates comparing Historical Demand + Stock-Out Bars vs Projected Demand."""
    if not lookback_start or not max_order_date or lookback_days <= 0:
        return {
            "has_data": False,
            "historical_total": 0,
            "avg_daily_demand": 0.0,
            "projected_total": 0,
            "stock_out_total": 0,
        }

    # Historical daily points across lookback window
    hist_points_raw = []
    hist_total = 0
    stock_out_total = 0
    for i in range(lookback_days):
        d = lookback_start + timedelta(days=i)
        units = int(daily_scoped_units.get(d, 0))
        sout = int(daily_stock_out.get(d, 0))
        hist_total += units
        stock_out_total += sout
        hist_points_raw.append({
            "date": d,
            "label": d.strftime("%b %d"),
            "units": units,
            "stock_out": sout,
        })

    avg_daily = hist_total / lookback_days
    projected_total = math.ceil(avg_daily * horizon_days) if avg_daily > 0 else 0

    # Sample projection checkpoints according to horizon (7d daily, 30d every 5d, 90d every 15d)
    if horizon_days == 7:
        offsets = [1, 2, 3, 4, 5, 6, 7]
    elif horizon_days == 30:
        offsets = [5, 10, 15, 20, 25, 30]
    else:
        offsets = [15, 30, 45, 60, 75, 90]

    proj_points_raw = []
    for off in offsets:
        future_date = max_order_date + timedelta(days=off)
        proj_points_raw.append({
            "offset": off,
            "label": f"+{off}d",
            "date_label": future_date.strftime("%b %d"),
            "units": round(avg_daily, 1),
        })

    # Compute SVG canvas coordinates (viewBox 760 x 250)
    plot_left = 54.0
    plot_right = 736.0
    plot_top = 24.0
    plot_bottom = 198.0
    plot_width = plot_right - plot_left
    plot_height = plot_bottom - plot_top

    max_data_val = max(
        [p["units"] for p in hist_points_raw] + [avg_daily, 1.0]
    )
    ceiling, y_ticks = _compute_y_ticks(max_data_val, plot_top=plot_top, plot_bottom=plot_bottom, steps=4)

    def _y_pos(val):
        ratio = min(1.0, max(0.0, float(val) / ceiling)) if ceiling > 0 else 0.0
        return round(plot_bottom - ratio * plot_height, 1)

    total_slots = max(2, len(hist_points_raw) + len(proj_points_raw))
    x_step = plot_width / (total_slots - 1)
    bar_w = round(max(8.0, min(22.0, x_step * 0.36)), 1)

    hist_svg = []
    label_stride = 1 if len(hist_points_raw) <= 7 else max(2, len(hist_points_raw) // 5)
    for idx, pt in enumerate(hist_points_raw):
        cx = round(plot_left + idx * x_step, 1)
        cy = _y_pos(pt["units"])
        bar_top = _y_pos(pt["stock_out"])
        bar_h = round(max(0.0, plot_bottom - bar_top), 1)
        show_x = (idx == 0) or (idx == len(hist_points_raw) - 1) or (idx % label_stride == 0)
        hist_svg.append({
            "x": cx,
            "y": cy,
            "bar_x": round(cx - (bar_w / 2.0), 1),
            "bar_y": bar_top,
            "bar_width": bar_w,
            "bar_height": bar_h,
            "label": pt["label"],
            "units": pt["units"],
            "stock_out": pt["stock_out"],
            "show_label": show_x,
        })

    boundary_x = hist_svg[-1]["x"]
    boundary_y = hist_svg[-1]["y"]

    proj_svg = []
    proj_polyline_pts = [f"{boundary_x},{boundary_y}"]
    for j, pt in enumerate(proj_points_raw):
        slot_idx = len(hist_points_raw) + j
        cx = round(plot_left + slot_idx * x_step, 1)
        cy = _y_pos(pt["units"])
        proj_polyline_pts.append(f"{cx},{cy}")
        proj_svg.append({
            "x": cx,
            "y": cy,
            "label": pt["label"],
            "date_label": pt["date_label"],
            "units": pt["units"],
        })

    hist_polyline = " ".join(f"{p['x']},{p['y']}" for p in hist_svg)
    proj_polyline = " ".join(proj_polyline_pts)

    return {
        "has_data": hist_total > 0 or stock_out_total > 0,
        "historical_total": hist_total,
        "stock_out_total": stock_out_total,
        "avg_daily_demand": round(avg_daily, 2),
        "projected_total": projected_total,
        "y_ticks": y_ticks,
        "hist_points": hist_svg,
        "proj_points": proj_svg,
        "hist_polyline": hist_polyline,
        "proj_polyline": proj_polyline,
        "boundary_x": boundary_x,
        "plot_left": plot_left,
        "plot_right": plot_right,
        "plot_top": plot_top,
        "plot_bottom": plot_bottom,
    }
