from datetime import date, datetime, timedelta
import math
import re
from app.services.reports_service import order_net_payment_amount, order_net_total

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


def _format_person_name(raw_name, fallback="Customer"):
    """Normalize display spacing and all-lower/all-upper casing without altering DB records."""
    cleaned = " ".join(str(raw_name or "").split()).strip()
    if not cleaned:
        return fallback
    if cleaned.islower() or cleaned.isupper():
        return cleaned.title()
    return cleaned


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
    date_preset = str(args.get("date_preset") or "").strip().lower()
    today_dt = date.today()
    if date_preset in ("today", "daily"):
        start_date_arg = today_dt
        end_date_arg = today_dt
        date_preset = "today"
    elif date_preset in ("last7", "last30", "last90"):
        span = int(date_preset[4:])
        end_date_arg = today_dt
        start_date_arg = today_dt - timedelta(days=span - 1)
    elif date_preset == "this_month":
        end_date_arg = today_dt
        start_date_arg = today_dt.replace(day=1)
    elif date_preset == "this_year":
        end_date_arg = today_dt
        start_date_arg = today_dt.replace(month=1, day=1)
    elif date_preset == "all":
        start_date_arg = None
        end_date_arg = None
    elif start_date_arg or end_date_arg:
        date_preset = "custom"
    else:
        date_preset = "auto"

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

    # 1b. Inspect product variations to detect mixed measurement units across variations
    mixed_units_by_pid = {}
    try:
        var_rows = conn.execute(
            """
            SELECT pv.product_id, COALESCE(NULLIF(TRIM(pv.unit), ''), '') AS var_unit
            FROM product_variations pv
            JOIN products p ON pv.product_id = p.id
            WHERE p.is_active = 1 AND COALESCE(pv.is_available, 1) = 1
            """
        ).fetchall()
        units_set_by_pid = {}
        for vr in var_rows:
            vpid = int(vr["product_id"])
            vu = (vr["var_unit"] or products_by_id.get(vpid, {}).get("unit") or "").strip().lower()
            if vu:
                units_set_by_pid.setdefault(vpid, set()).add(vu)
        for vpid, uset in units_set_by_pid.items():
            punit = (products_by_id.get(vpid, {}).get("unit") or "").strip().lower()
            if len(uset) > 1 or (uset and punit and uset != {punit}):
                mixed_units_by_pid[vpid] = sorted(uset)
    except Exception:
        mixed_units_by_pid = {}

    # 2. Fetch eligible historical customer order lines (Option A: exclude cancelled, rejected, payment_rejected, and unverified online QR orders)
    has_payments_tbl = False
    try:
        conn.execute("SELECT method, payment_status FROM payments LIMIT 1").fetchone()
        has_payments_tbl = True
    except Exception:
        has_payments_tbl = False

    if has_payments_tbl:
        raw_lines = conn.execute(
            """
            SELECT oi.product_id, oi.quantity, o.id AS order_id, o.created_at, p.is_active
            FROM order_items oi
            JOIN orders o ON oi.order_id = o.id
            LEFT JOIN users u ON o.customer_id = u.id
            JOIN products p ON oi.product_id = p.id
            LEFT JOIN payments pay ON pay.id = (
                SELECT id FROM payments p2 WHERE p2.order_id = o.id ORDER BY p2.id DESC LIMIT 1
            )
            WHERE (u.id IS NULL OR u.role = 'customer')
              AND LOWER(COALESCE(o.order_status, '')) NOT IN (
                  'cancelled', 'rejected', 'payment_rejected',
                  'pending_payment', 'pending_payment_verification', 'payment_pending'
              )
              AND (
                  pay.id IS NULL
                  OR NOT (
                      LOWER(COALESCE(pay.method, '')) = 'qr'
                      AND LOWER(COALESCE(pay.payment_status, '')) NOT IN ('verified', 'paid')
                  )
              )
              AND LOWER(COALESCE(pay.payment_status, '')) NOT IN ('rejected', 'failed', 'refunded')
            ORDER BY o.created_at ASC
            """
        ).fetchall()
    else:
        raw_lines = conn.execute(
            """
            SELECT oi.product_id, oi.quantity, o.id AS order_id, o.created_at, p.is_active
            FROM order_items oi
            JOIN orders o ON oi.order_id = o.id
            LEFT JOIN users u ON o.customer_id = u.id
            JOIN products p ON oi.product_id = p.id
            WHERE (u.id IS NULL OR u.role = 'customer')
              AND LOWER(COALESCE(o.order_status, '')) NOT IN (
                  'cancelled', 'rejected', 'payment_rejected',
                  'pending_payment', 'pending_payment_verification', 'payment_pending'
              )
            ORDER BY o.created_at ASC
            """
        ).fetchall()

    # Global unfiltered active-store bounds prevent pre-launch padding on presets like Last 30 Days
    store_all_dates = set()
    store_all_orders = set()
    all_valid_dates = set()
    all_valid_orders = set()
    valid_lines = []
    inactive_historical_units = 0
    for line in raw_lines:
        dt = _parse_dt(line["created_at"])
        qty = int(line["quantity"] or 0)
        pid = int(line["product_id"] or 0)
        is_act = int(line["is_active"] if line["is_active"] is not None else 1) == 1
        if not dt or qty <= 0:
            continue
        d_only = dt.date()
        if is_act and pid in products_by_id:
            store_all_dates.add(d_only)
            store_all_orders.add(int(line["order_id"]))
        if start_date_arg and d_only < start_date_arg:
            continue
        if end_date_arg and d_only > end_date_arg:
            continue
        if not is_act or pid not in products_by_id:
            if not category_id_filter and not product_id_filter:
                inactive_historical_units += qty
            continue
        all_valid_dates.add(d_only)
        all_valid_orders.add(int(line["order_id"]))
        valid_lines.append({"product_id": pid, "qty": qty, "date": d_only, "order_id": int(line["order_id"])})

    # Fetch inventory_logs (Option A: separate supplier/initial receipts & active order deductions from cancelled-order churn)
    daily_stock_in = {}
    daily_stock_out = {}
    total_stock_in = 0
    total_stock_out = 0
    gross_stock_in = 0
    gross_stock_out = 0
    supplier_stock_in = 0
    initial_stock_in = 0
    cancellation_restored_in = 0
    cancelled_order_out = 0
    adjustment_net = 0
    cancelled_codes = set()
    try:
        for cr in conn.execute(
            "SELECT order_code FROM orders WHERE LOWER(COALESCE(order_status, '')) IN ('cancelled', 'rejected', 'payment_rejected')"
        ).fetchall():
            code = str(cr["order_code"] or "").strip().lstrip("#")
            if code:
                cancelled_codes.add(code)
    except Exception:
        cancelled_codes = set()

    cancelled_code_patterns = [
        re.compile(r"(?<![A-Za-z0-9])#?" + re.escape(ccode) + r"(?![A-Za-z0-9])", re.IGNORECASE)
        for ccode in cancelled_codes
    ]
    movement_units = set()

    has_remarks_col = False
    try:
        conn.execute("SELECT remarks FROM inventory_logs LIMIT 1").fetchone()
        has_remarks_col = True
    except Exception:
        has_remarks_col = False

    try:
        remarks_sel = "il.remarks" if has_remarks_col else "'' AS remarks"
        log_rows = conn.execute(
            f"""
            SELECT il.product_id, il.movement_type, il.quantity, il.created_at, {remarks_sel}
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
            if not ldt or mtype not in ("stock_in", "stock_out", "adjustment"):
                continue
            ld = ldt.date()
            if start_date_arg and ld < start_date_arg:
                continue
            if end_date_arg and ld > end_date_arg:
                continue
            if mtype == "adjustment":
                adjustment_net += lqty
                punit = (products_by_id.get(pid, {}).get("unit") or "").strip().lower()
                if punit:
                    movement_units.add(punit)
                continue
            if lqty <= 0:
                continue
            rmk = str(lr["remarks"] or "").strip()
            rmk_low = rmk.lower()
            if mtype == "stock_in":
                gross_stock_in += lqty
                if rmk_low.startswith("restored stock"):
                    cancellation_restored_in += lqty
                    continue
                elif rmk_low.startswith("initial stock"):
                    initial_stock_in += lqty
                else:
                    supplier_stock_in += lqty
                punit = (products_by_id.get(pid, {}).get("unit") or "").strip().lower()
                if punit:
                    movement_units.add(punit)
                daily_stock_in[ld] = daily_stock_in.get(ld, 0) + lqty
                total_stock_in += lqty
            else:
                gross_stock_out += lqty
                is_cancelled_deduction = False
                if rmk and cancelled_code_patterns:
                    for pat in cancelled_code_patterns:
                        if pat.search(rmk):
                            is_cancelled_deduction = True
                            break
                if is_cancelled_deduction:
                    cancelled_order_out += lqty
                    continue
                punit = (products_by_id.get(pid, {}).get("unit") or "").strip().lower()
                if punit:
                    movement_units.add(punit)
                daily_stock_out[ld] = daily_stock_out.get(ld, 0) + lqty
                total_stock_out += lqty
    except Exception:
        pass

    store_min_date = min(store_all_dates) if store_all_dates else None
    store_max_date = max(store_all_dates) if store_all_dates else None

    if all_valid_dates:
        min_order_date = min(all_valid_dates)
        max_order_date = max(all_valid_dates)
        observed_calendar_days = (max_order_date - min_order_date).days + 1
        active_order_days = len(all_valid_dates)
        if start_date_arg and end_date_arg:
            eff_start = max(start_date_arg, store_min_date) if store_min_date else start_date_arg
            # Clamp end date when a wide preset (e.g. Last 30/90) encloses the entire store history
            if store_min_date and store_max_date and start_date_arg <= store_min_date and end_date_arg >= store_max_date:
                eff_end = store_max_date
            else:
                eff_end = end_date_arg
            if eff_end < eff_start:
                eff_start = min_order_date
                eff_end = max_order_date
            lookback_start = eff_start
            max_order_date = eff_end
            lookback_days = max(1, (eff_end - eff_start).days + 1)
            conf_end = min(end_date_arg, store_max_date) if store_max_date else max_order_date
            observed_calendar_days = max(1, (conf_end - eff_start).days + 1) if conf_end >= eff_start else 1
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
        proj_float = round(avg_daily * horizon_days, 6)
        projected_demand = math.ceil(proj_float) if proj_float > 0 else 0
        proj_90d = math.ceil(round(avg_daily * 90, 6)) if avg_daily > 0 else 0

        # Trend analysis (gate Increasing/Decreasing/Stable on >=14d span and >=2 distinct sales days)
        if units_win == 0:
            trend_label = "No Recent Sales"
            trend_tone = "neutral"
        elif (not slow_moving_ready) or distinct_days < 2 or lookback_days < 2:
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
            "has_mixed_units": pid in mixed_units_by_pid,
            "variation_units": mixed_units_by_pid.get(pid, []),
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
    overstock_risk_count = sum(1 for r in product_forecasts if r["status_label"] == "Overstock Risk")
    forecast_sufficient_count = sum(1 for r in product_forecasts if r["status_label"] == "Sufficient Stock")
    shortage_risk_count = len(shortage_risks)

    # 4b. Inventory Overview Doughnut Dataset (Physical Threshold Stock Breakdown)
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
    demand_units = {
        (r.get("unit") or "").strip().lower()
        for r in product_forecasts
        if r.get("units_sold", 0) > 0 and (r.get("unit") or "").strip()
    }
    chart_data["inactive_historical_units"] = inactive_historical_units
    chart_data["has_mixed_units"] = len(demand_units) > 1
    chart_data["unit_label"] = (
        _format_unit_word(next(iter(demand_units)), chart_data.get("projected_total", 0))
        if len(demand_units) == 1
        else "mixed units"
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
    movement_unit_label = (
        _format_unit_word(next(iter(movement_units)), max(total_stock_in, total_stock_out))
        if len(movement_units) == 1
        else ("mixed units" if len(movement_units) > 1 else "units")
    )
    movement_summary = {
        "has_data": bool(total_stock_in or total_stock_out or gross_stock_in or gross_stock_out or adjustment_net),
        "total_stock_in": total_stock_in,
        "total_stock_out": total_stock_out,
        "net_change": total_stock_in - total_stock_out + adjustment_net,
        "gross_stock_in": gross_stock_in,
        "gross_stock_out": gross_stock_out,
        "gross_net_change": gross_stock_in - gross_stock_out + adjustment_net,
        "supplier_stock_in": supplier_stock_in,
        "initial_stock_in": initial_stock_in,
        "cancellation_restored_in": cancellation_restored_in,
        "cancelled_order_out": cancelled_order_out,
        "adjustment_net": adjustment_net,
        "has_mixed_units": len(movement_units) > 1,
        "unit_count": len(movement_units),
        "unit_label": movement_unit_label,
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

    # 5d. Available Stock vs Expected Need top comparison series (visual bar comparison)
    comparison_candidates = sorted(
        [r for r in all_inventory_rows if r["projected_demand"] > 0 or r["stock_quantity"] <= r["low_stock_threshold"]],
        key=lambda x: (-max(0, x["projected_demand"] - x["stock_quantity"]), -x["projected_demand"], x["stock_quantity"], x["name"].lower()),
    )[:6]
    max_comp_qty = max(
        [max(int(r["stock_quantity"]), int(r["projected_demand"])) for r in comparison_candidates] + [1]
    )
    demand_comparison = [
        {
            "name": r["name"],
            "category_name": r["category_name"],
            "stock_quantity": int(r["stock_quantity"]),
            "projected_demand": int(r["projected_demand"]),
            "historical_demand": int(r["units_sold"]),
            "stock_difference": int(r["stock_difference"]),
            "unit": _format_unit_word(r["unit"], max(int(r["stock_quantity"]), int(r["projected_demand"]))),
            "has_mixed_units": bool(r.get("has_mixed_units")),
            "variation_units": r.get("variation_units") or [],
            "display_status": r["display_status"],
            "display_tone": r["display_tone"],
            "trend_label": r["trend_label"],
            "stock_pct": round((int(r["stock_quantity"]) / max_comp_qty) * 100.0, 1),
            "expected_pct": round((int(r["projected_demand"]) / max_comp_qty) * 100.0, 1),
            "is_short": int(r["projected_demand"]) > int(r["stock_quantity"]),
        }
        for r in comparison_candidates
    ]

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
            "date_preset": date_preset,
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
            "coverage_pct_of_30d": round(min(100.0, (observed_calendar_days / 30.0) * 100.0), 1) if observed_calendar_days else 0.0,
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
            "sufficient_stock_count": forecast_sufficient_count,
            "physical_sufficient_count": suff_count,
            "overstock_risk_count": overstock_risk_count,
            "products_in_stock_count": products_in_stock_count,
            "low_stock_count": low_count,
            "out_of_stock_count": oos_count,
            "demand_exceeds_stock_count": demand_exceeds_stock_count,
            "total_projected_demand": total_projected_demand,
        },
        "chart": chart_data,
        "inventory_overview": inventory_overview,
        "demand_ranking": demand_ranking,
        "demand_comparison": demand_comparison,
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
    projected_total = math.ceil(round(avg_daily * horizon_days, 6)) if avg_daily > 0 else 0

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


def build_cross_domain_recommendations(forecast, ops_overview=None):
    """Build categorized Inventory, Sales, and Delivery recommendations backed by real metrics."""
    recs = []
    f_kpis = forecast.get("kpis") or {}
    rows = forecast.get("all_inventory_rows") or []
    dq = forecast.get("data_quality") or {}
    horizon = (forecast.get("filters") or {}).get("horizon", 30)
    prelim_tag = " (preliminary estimate)" if dq.get("is_preliminary") else ""

    oos_active = [r for r in rows if r["stock_quantity"] <= 0 and r["units_sold"] > 0]
    if oos_active:
        names = ", ".join(r["name"] for r in oos_active[:3])
        recs.append({
            "domain": "Inventory",
            "priority": "High",
            "tone": "red",
            "title": f"Replenish {len(oos_active)} out-of-stock product{'s' if len(oos_active) != 1 else ''} with recent demand",
            "reason": f"{names}{'...' if len(oos_active) > 3 else ''} recorded recent orders but currently have 0 available stock.",
        })

    shortage_stocked = [r for r in rows if r["stock_quantity"] > 0 and r["projected_demand"] > r["stock_quantity"]]
    if shortage_stocked:
        names = ", ".join(f"{r['name']} (short by {r['projected_demand'] - r['stock_quantity']})" for r in shortage_stocked[:2])
        recs.append({
            "domain": "Inventory",
            "priority": "Medium",
            "tone": "amber",
            "title": f"Review restock for {len(shortage_stocked)} item{'s' if len(shortage_stocked) != 1 else ''} below {horizon}-day expected need{prelim_tag}",
            "reason": f"Moving-average projection exceeds current stock on: {names}.",
        })

    increasing_rows = [r for r in rows if r.get("trend_label") == "Increasing"]
    if increasing_rows:
        top_inc = ", ".join(r["name"] for r in increasing_rows[:2])
        recs.append({
            "domain": "Sales",
            "priority": "Normal",
            "tone": "blue",
            "title": f"Monitor rising order momentum on {len(increasing_rows)} product{'s' if len(increasing_rows) != 1 else ''}",
            "reason": f"{top_inc} showed >=15% higher daily units in the second half of the lookback window.",
        })

    if ops_overview:
        top_selling = ops_overview.get("top_selling_products") or []
        if top_selling:
            leader = top_selling[0]
            recs.append({
                "domain": "Sales",
                "priority": "Normal",
                "tone": "green",
                "title": f"Top seller: {leader['name']} ({leader['qty_sold']} {leader.get('unit', 'units')})",
                "reason": f"Generated ₱{float(leader.get('revenue') or 0):,.2f} in realized sales across non-cancelled paid/verified orders.",
            })

        deliv = ops_overview.get("delivery_analytics") or {}
        if deliv.get("has_data"):
            pending_d = int(deliv.get("pending_deliveries") or 0)
            delayed_d = int(deliv.get("delayed_count") or 0)
            if delayed_d > 0:
                recs.append({
                    "domain": "Delivery",
                    "priority": "High",
                    "tone": "amber",
                    "title": f"{delayed_d} completed deliver{'y' if delayed_d == 1 else 'ies'} finished after scheduled date",
                    "reason": f"On-time rate is {deliv.get('on_time_rate_pct')}% across {deliv.get('scheduled_evaluated_count')} scheduled deliveries.",
                })
            elif pending_d > 0:
                recs.append({
                    "domain": "Delivery",
                    "priority": "Medium",
                    "tone": "blue",
                    "title": f"{pending_d} delivery task{'s' if pending_d != 1 else ''} pending dispatch or schedule completion",
                    "reason": f"Completion rate stands at {deliv.get('completion_rate_pct')}% ({deliv.get('completed_deliveries')} of {deliv.get('total_deliveries')} recorded deliveries).",
                })

    if not recs and f_kpis.get("sufficient_stock_count", 0) > 0:
        recs.append({
            "domain": "Inventory",
            "priority": "Normal",
            "tone": "green",
            "title": f"All {f_kpis['sufficient_stock_count']} active products have sufficient stock",
            "reason": "No immediate restock gaps or delivery bottlenecks detected in the current filter scope.",
        })

    return recs


def _compute_valid_delta(current_val, previous_val, label, is_currency=False):
    """Compute period-over-period delta only when the prior period baseline is strictly positive."""
    cur = float(current_val or 0.0)
    prev = float(previous_val or 0.0)
    fmt = (lambda v: f"₱{v:,.2f}") if is_currency else (lambda v: f"{int(round(v)):,}")
    if prev <= 0:
        if cur > 0:
            return {
                "has_valid_pct": False,
                "direction": "up",
                "tone": "blue",
                "pct_change": None,
                "badge": "No prior baseline",
                "explanation": f"Prior equivalent period recorded {fmt(0)}; percentage change cannot be calculated.",
            }
        return {
            "has_valid_pct": False,
            "direction": "flat",
            "tone": "neutral",
            "pct_change": None,
            "badge": "No prior activity",
            "explanation": f"Both current and prior periods recorded {fmt(0)} for {label}.",
        }

    diff = cur - prev
    pct = round((diff / prev) * 100.0, 1)
    if pct > 0:
        direction, tone, verb = "up", "green", "Increased"
    elif pct < 0:
        direction, tone, verb = "down", "red", "Decreased"
    else:
        direction, tone, verb = "flat", "neutral", "Unchanged"
    return {
        "has_valid_pct": True,
        "direction": direction,
        "tone": tone,
        "pct_change": pct,
        "badge": (
            f"{'+' if pct > 0 else ''}{pct}% vs. prior period"
            if pct != 0
            else "0% vs. prior period"
        ),
        "explanation": (
            f"{verb} from {fmt(prev)} to {fmt(cur)} during the selected period."
            if pct != 0
            else f"Remained at {fmt(cur)} across both equivalent periods."
        ),
    }


def _build_dashboard_delivery_cohort(conn, start_str, end_str, category_id="", product_id=""):
    """
    Build dashboard-canonical delivery analytics aligned to the order creation cohort (Option A)
    with a single consistent active denominator (total_active = completed + pending + in_transit).
    """
    empty_state = {
        "has_data": False,
        "total_deliveries": 0,
        "total_with_cancelled": 0,
        "completed_deliveries": 0,
        "pending_deliveries": 0,
        "in_transit_deliveries": 0,
        "cancelled_deliveries": 0,
        "completion_rate_pct": 0.0,
        "avg_completion_hours": None,
        "avg_completion_samples": 0,
        "avg_completion_note": "No deliveries with both authorization and completion timestamps in this period.",
        "on_time_count": 0,
        "delayed_count": 0,
        "scheduled_evaluated_count": 0,
        "on_time_rate_pct": None,
        "status_distribution": [],
        "vehicle_breakdown": [],
        "carrier_breakdown": {
            "rml_owned_count": 0,
            "lalamove_count": 0,
            "lalamove_supported": False,
            "note": "All recorded deliveries use RML-owned fleet vehicles; no Lalamove third-party delivery records exist in the database.",
        },
        "driver_activity": [],
        "vehicle_activity": [],
    }
    try:
        sql = """
            SELECT d.*,
                   o.order_status,
                   o.assigned_date,
                   o.authorized_at AS order_authorized_at,
                   o.created_at AS order_created_at,
                   o.vehicle_category AS order_vehicle_category,
                   drv.name AS driver_name,
                   t.truck_code,
                   t.vehicle_category AS truck_vehicle_category,
                   t.vehicle_name
            FROM deliveries d
            JOIN orders o ON d.order_id = o.id
            JOIN users cust ON o.customer_id = cust.id
            LEFT JOIN users drv ON d.driver_id = drv.id
            LEFT JOIN trucks t ON d.truck_id = t.id
            WHERE cust.role = 'customer'
        """
        params = []
        if str(product_id).isdigit() or str(category_id).isdigit():
            sql += """
                AND EXISTS (
                    SELECT 1 FROM order_items oi_dc
                    JOIN products p_dc ON oi_dc.product_id = p_dc.id
                    WHERE oi_dc.order_id = o.id
            """
            if str(product_id).isdigit():
                sql += " AND oi_dc.product_id = ?"
                params.append(int(product_id))
            if str(category_id).isdigit():
                sql += " AND p_dc.category_id = ?"
                params.append(int(category_id))
            sql += ")"
        rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
    except Exception:
        return empty_state

    sd_dt = _parse_dt(start_str).date() if start_str else None
    ed_dt = _parse_dt(end_str).date() if end_str else None

    scoped = []
    for r in rows:
        cohort_dt = _parse_dt(r.get("order_created_at"))
        if cohort_dt:
            d_only = cohort_dt.date()
            if sd_dt and d_only < sd_dt:
                continue
            if ed_dt and d_only > ed_dt:
                continue
        scoped.append(r)

    if not scoped:
        return empty_state

    completed_cnt = 0
    in_transit_cnt = 0
    pending_cnt = 0
    cancelled_cnt = 0
    completion_hours = []
    on_time_cnt = 0
    delayed_cnt = 0
    vehicle_labels = {
        "motorcycle": "Motorcycle",
        "pickup": "Pickup Truck",
        "l300": "L300 / Van",
        "heavy_truck": "Heavy Truck",
        "unassigned": "Unassigned",
    }
    veh_counts = {}
    drv_stats = {}
    trk_stats = {}

    for r in scoped:
        dst = (r.get("delivery_status") or "").strip().lower()
        ost = (r.get("order_status") or "").strip().lower()
        is_completed = dst == "delivered" or ost == "delivered"
        is_cancelled = dst == "cancelled" or ost in ("cancelled", "rejected", "payment_rejected")
        is_transit = (not is_completed and not is_cancelled) and (
            dst in ("en_route", "loading", "out_for_delivery") or ost in ("out_for_delivery", "in_transit")
        )

        if is_cancelled:
            cancelled_cnt += 1
            continue

        if is_completed:
            completed_cnt += 1
        elif is_transit:
            in_transit_cnt += 1
        else:
            pending_cnt += 1

        vcat = (r.get("vehicle_category") or r.get("truck_vehicle_category") or r.get("order_vehicle_category") or "unassigned").strip().lower()
        if vcat not in vehicle_labels:
            vehicle_labels[vcat] = vcat.replace("_", " ").title()
        if vcat not in veh_counts:
            veh_counts[vcat] = {"key": vcat, "label": vehicle_labels[vcat], "total": 0, "completed": 0}
        veh_counts[vcat]["total"] += 1
        if is_completed:
            veh_counts[vcat]["completed"] += 1

        del_dt = _parse_dt(r.get("delivered_at"))
        auth_dt = _parse_dt(r.get("authorized_at")) or _parse_dt(r.get("order_authorized_at"))
        sched_dt = _parse_dt(r.get("assigned_date"))
        if is_completed and del_dt and auth_dt and del_dt >= auth_dt:
            completion_hours.append((del_dt - auth_dt).total_seconds() / 3600.0)
        if is_completed and del_dt and sched_dt:
            if del_dt.date() <= sched_dt.date():
                on_time_cnt += 1
            else:
                delayed_cnt += 1

        dname = (r.get("driver_name") or "").strip() or "Unassigned"
        if dname not in drv_stats:
            drv_stats[dname] = {"name": dname, "assigned_count": 0, "completed_count": 0, "in_transit_count": 0}
        drv_stats[dname]["assigned_count"] += 1
        if is_completed:
            drv_stats[dname]["completed_count"] += 1
        elif is_transit:
            drv_stats[dname]["in_transit_count"] += 1

        tcode = (r.get("truck_code") or "").strip() or "Unassigned"
        if tcode not in trk_stats:
            trk_stats[tcode] = {
                "truck_code": tcode,
                "vehicle_label": vehicle_labels.get(vcat, "Fleet Vehicle"),
                "assigned_count": 0,
                "completed_count": 0,
            }
        trk_stats[tcode]["assigned_count"] += 1
        if is_completed:
            trk_stats[tcode]["completed_count"] += 1

    active_total = completed_cnt + in_transit_cnt + pending_cnt
    total_with_cancelled = len(scoped)
    completion_rate = round((completed_cnt / active_total) * 100.0, 1) if active_total > 0 else 0.0
    avg_hours = round(sum(completion_hours) / len(completion_hours), 1) if completion_hours else None
    sched_eval = on_time_cnt + delayed_cnt
    on_time_rate = round((on_time_cnt / sched_eval) * 100.0, 1) if sched_eval > 0 else None

    status_dist = [
        {"key": "delivered", "label": "Completed", "count": completed_cnt, "pct": round((completed_cnt / active_total) * 100.0, 1) if active_total else 0.0, "tone": "green"},
        {"key": "in_transit", "label": "In Transit", "count": in_transit_cnt, "pct": round((in_transit_cnt / active_total) * 100.0, 1) if active_total else 0.0, "tone": "blue"},
        {"key": "pending", "label": "Pending / Scheduled", "count": pending_cnt, "pct": round((pending_cnt / active_total) * 100.0, 1) if active_total else 0.0, "tone": "amber"},
        {"key": "cancelled", "label": "Cancelled (Excluded from Active)", "count": cancelled_cnt, "pct": round((cancelled_cnt / total_with_cancelled) * 100.0, 1) if total_with_cancelled else 0.0, "tone": "red"},
    ]

    veh_list = sorted(veh_counts.values(), key=lambda x: (-x["total"], x["label"]))
    for v in veh_list:
        v["pct"] = round((v["total"] / active_total) * 100.0, 1) if active_total else 0.0

    driver_list = sorted(
        [d for d in drv_stats.values() if d["name"] != "Unassigned" or d["assigned_count"] > 0],
        key=lambda x: (-x["assigned_count"], -x["completed_count"], x["name"]),
    )
    vehicle_list = sorted(
        [t for t in trk_stats.values() if t["truck_code"] != "Unassigned" or t["assigned_count"] > 0],
        key=lambda x: (-x["assigned_count"], -x["completed_count"], x["truck_code"]),
    )

    return {
        "has_data": active_total > 0 or cancelled_cnt > 0,
        "total_deliveries": active_total,
        "total_with_cancelled": total_with_cancelled,
        "completed_deliveries": completed_cnt,
        "pending_deliveries": pending_cnt,
        "in_transit_deliveries": in_transit_cnt,
        "cancelled_deliveries": cancelled_cnt,
        "completion_rate_pct": completion_rate,
        "avg_completion_hours": avg_hours,
        "avg_completion_samples": len(completion_hours),
        "avg_completion_note": (
            f"Based on {len(completion_hours)} completed deliver{'y' if len(completion_hours) == 1 else 'ies'} with authorization and completion timestamps."
            if completion_hours
            else "Requires both dispatch authorization and delivery completion timestamps."
        ),
        "on_time_count": on_time_cnt,
        "delayed_count": delayed_cnt,
        "scheduled_evaluated_count": sched_eval,
        "on_time_rate_pct": on_time_rate,
        "status_distribution": status_dist,
        "vehicle_breakdown": veh_list,
        "carrier_breakdown": {
            "rml_owned_count": active_total,
            "lalamove_count": 0,
            "lalamove_supported": False,
            "note": (
                f"Active dispatches ({active_total}) use RML-owned fleet vehicles ({cancelled_cnt} cancelled dispatches excluded); "
                "no Lalamove third-party delivery records exist in the database."
            ),
        },
        "driver_activity": driver_list,
        "vehicle_activity": vehicle_list,
    }


def _fetch_prior_period_summary(conn, start_str, end_str, category_id="", product_id=""):
    """Compute prior equivalent period metrics for bounded date ranges using the order creation cohort."""
    sd_dt = _parse_dt(start_str)
    ed_dt = _parse_dt(end_str)
    if not sd_dt or not ed_dt or ed_dt < sd_dt:
        return None
    sd = sd_dt.date()
    ed = ed_dt.date()
    span_days = (ed - sd).days + 1
    prev_end = sd - timedelta(days=1)
    prev_start = prev_end - timedelta(days=span_days - 1)
    p_start_s = prev_start.strftime("%Y-%m-%d")
    p_end_s = prev_end.strftime("%Y-%m-%d")

    try:
        from app.services.reports_service import (
            _fetch_filtered_orders,
            _summarize_period,
        )
        prev_orders = _fetch_filtered_orders(conn, p_start_s, p_end_s, category_id, product_id)
        prev_kpis = _summarize_period(conn, prev_orders, category_id, product_id)
        prev_deliv = _build_dashboard_delivery_cohort(conn, p_start_s, p_end_s, category_id, product_id)
        return {
            "prev_start": p_start_s,
            "prev_end": p_end_s,
            "prev_label": f"{prev_start.strftime('%b %d')} – {prev_end.strftime('%b %d, %Y')}",
            "total_orders": int(prev_kpis.get("total_orders") or 0),
            "total_revenue": float(prev_kpis.get("total_revenue") or 0.0),
            "avg_order_value": float(prev_kpis.get("avg_order_value") or 0.0),
            "completed_deliveries": int(prev_deliv.get("completed_deliveries") or 0),
        }
    except Exception:
        return None


def _build_delivery_trend_bars(conn, start_str, end_str, category_id="", product_id=""):
    """Aggregate active deliveries aligned to order creation cohort (reporting all tied peak dates)."""
    empty = {
        "has_data": False,
        "days": [],
        "total_deliveries": 0,
        "completed_total": 0,
        "pending_total": 0,
        "headline": "No active delivery records found in the selected period.",
    }
    try:
        sql = """
            SELECT d.delivery_status,
                   d.delivered_at,
                   o.order_status,
                   o.assigned_date,
                   o.created_at AS order_created_at
            FROM deliveries d
            JOIN orders o ON d.order_id = o.id
            JOIN users cust ON o.customer_id = cust.id
            WHERE cust.role = 'customer'
        """
        params = []
        if str(product_id).isdigit() or str(category_id).isdigit():
            sql += """
                AND EXISTS (
                    SELECT 1 FROM order_items oi_dt
                    JOIN products p_dt ON oi_dt.product_id = p_dt.id
                    WHERE oi_dt.order_id = o.id
            """
            if str(product_id).isdigit():
                sql += " AND oi_dt.product_id = ?"
                params.append(int(product_id))
            if str(category_id).isdigit():
                sql += " AND p_dt.category_id = ?"
                params.append(int(category_id))
            sql += ")"
        rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
    except Exception:
        return empty

    sd = _parse_dt(start_str).date() if start_str else None
    ed = _parse_dt(end_str).date() if end_str else None
    buckets = {}
    for r in rows:
        cohort_dt = _parse_dt(r.get("order_created_at"))
        if not cohort_dt:
            continue
        cohort_d = cohort_dt.date()
        if sd and cohort_d < sd:
            continue
        if ed and cohort_d > ed:
            continue
        dst = (r.get("delivery_status") or "").strip().lower()
        ost = (r.get("order_status") or "").strip().lower()
        if dst == "cancelled" or ost in ("cancelled", "rejected", "payment_rejected"):
            continue
        plot_dt = _parse_dt(r.get("delivered_at")) or _parse_dt(r.get("assigned_date")) or cohort_dt
        d_only = plot_dt.date()
        is_completed = dst == "delivered" or ost == "delivered"
        if d_only not in buckets:
            buckets[d_only] = {"date": d_only, "completed": 0, "active_pending": 0}
        if is_completed:
            buckets[d_only]["completed"] += 1
        else:
            buckets[d_only]["active_pending"] += 1

    if not buckets:
        return empty

    ordered_dates = sorted(buckets.keys())[-10:]
    max_day_cnt = max([buckets[d]["completed"] + buckets[d]["active_pending"] for d in ordered_dates] + [1])
    days = []
    tot_comp = 0
    tot_pend = 0
    for d in ordered_dates:
        comp = buckets[d]["completed"]
        pend = buckets[d]["active_pending"]
        tot = comp + pend
        tot_comp += comp
        tot_pend += pend
        days.append({
            "label": d.strftime("%b %d"),
            "completed": comp,
            "active_pending": pend,
            "total": tot,
            "comp_pct": round((comp / max_day_cnt) * 100.0, 1),
            "pend_pct": round((pend / max_day_cnt) * 100.0, 1),
        })

    peak_days = [d["label"] for d in days if d["total"] == max_day_cnt]
    peak_label = ", ".join(peak_days)
    return {
        "has_data": True,
        "days": days,
        "total_deliveries": tot_comp + tot_pend,
        "completed_total": tot_comp,
        "pending_total": tot_pend,
        "headline": f"Peak scheduled/completed activity occurred on {peak_label} ({max_day_cnt} deliver{'y' if max_day_cnt == 1 else 'ies'}).",
    }


def _format_order_status_ui(order_status, schedule_status="", delivery_status=""):
    st = (order_status or "").strip().lower()
    dst = (delivery_status or "").strip().lower()
    if st in ("cancelled", "rejected", "payment_rejected"):
        label = "Payment Rejected" if st == "payment_rejected" else ("Rejected" if st == "rejected" else "Cancelled")
        return label, "red"
    if st == "delivered" or dst == "delivered":
        return "Completed", "green"
    if st in ("in_transit", "out_for_delivery") or dst in ("en_route", "out_for_delivery", "loading"):
        return "In Transit", "blue"
    if st in ("ready_for_dispatch", "scheduled") or dst in ("authorized", "ready_for_dispatch"):
        return "Ready for Dispatch", "blue"
    if st == "pending_payment_verification":
        return "Pending Payment Verification", "amber"
    if st == "payment_verified":
        return "Payment Verified", "blue"
    if st in ("pending_scheduling", "for_scheduling", "awaiting_confirmation"):
        return "Pending Scheduling", "amber"
    return (st.replace("_", " ").title() or "Confirmed"), "neutral"


def _format_payment_status_ui(payment_method, payment_status):
    pm = (payment_method or "").strip().lower()
    ps = (payment_status or "").strip().lower()
    method_label = "QR" if pm == "qr" else ("COD" if pm == "cash" else "None")
    if ps in ("verified", "paid"):
        return f"{method_label} · Paid" if pm else "Verified", "green"
    if ps == "payment_due":
        return "COD · Due", "amber"
    if ps in ("pending_verification", "pending"):
        return f"{method_label} · Pending" if pm else "Pending", "amber"
    if ps in ("rejected", "failed", "refunded"):
        return f"{method_label} · {ps.title()}" if pm else ps.title(), "red"
    return "Unpaid", "neutral"


def _format_wait_duration(created_at_str, ref_dt=None):
    dt = _parse_dt(created_at_str)
    if not dt:
        return "N/A"
    now_dt = ref_dt or datetime.now()
    delta = max(timedelta(0), now_dt - dt)
    total_mins = int(delta.total_seconds() // 60)
    if total_mins < 60:
        return f"{max(1, total_mins)}m"
    hours = total_mins // 60
    mins = total_mins % 60
    if hours < 24:
        return f"{hours}h {mins}m"
    days = hours // 24
    rem_h = hours % 24
    return f"{days}d {rem_h}h"


def _format_combo_php_tick(val):
    v = float(val or 0.0)
    if v >= 1_000_000:
        return f"₱{v / 1_000_000:.1f}M"
    if v >= 1000:
        return f"₱{v / 1000:.0f}k" if abs((v / 1000) - round(v / 1000)) < 0.05 else f"₱{v / 1000:.1f}k"
    return f"₱{int(round(v)):,}"


def _build_sales_orders_combo_charts(ops):
    """Build unified Sales (₱, left axis) + Orders (count, right axis) combo charts for Daily/Weekly/Monthly."""
    combo_charts = {}
    plot_left = 58.0
    plot_top = 22.0
    plot_bottom = 196.0
    plot_height = plot_bottom - plot_top

    for key, src_key in (("daily", "daily_activity"), ("weekly", "weekly_activity"), ("monthly", "monthly_activity")):
        tseries = ops.get(src_key) or {}
        raw_pts = tseries.get("points") or []
        width = max(760, int(tseries.get("width") or 760))
        plot_right = width - 46.0
        plot_width = plot_right - plot_left
        count = len(raw_pts)

        max_rev = max([float(p.get("revenue") or 0.0) for p in raw_pts] + [0.0])
        max_ord = max([int(p.get("order_count") or 0) for p in raw_pts] + [0])
        has_activity = bool(raw_pts and (max_rev > 0 or max_ord > 0))

        rev_ceiling, rev_ticks_raw = _compute_y_ticks(max(max_rev, 100.0), plot_top=plot_top, plot_bottom=plot_bottom, steps=4)
        ord_ceiling, ord_ticks = _compute_y_ticks(max(max_ord, 4), plot_top=plot_top, plot_bottom=plot_bottom, steps=4)
        rev_ticks = [
            {"y": t["y"], "label": _format_combo_php_tick(t["value"])}
            for t in rev_ticks_raw
        ]

        slot_w = plot_width / max(count, 1)
        bar_w = round(max(10.0, min(32.0, slot_w * 0.48)), 1)
        label_step = 1 if count <= 10 else max(2, math.ceil(count / 8))

        combo_pts = []
        line_coords = []
        area_coords = []
        total_rev = 0.0
        total_ord = 0
        for idx, p in enumerate(raw_pts):
            rev = float(p.get("revenue") or 0.0)
            ord_cnt = int(p.get("order_count") or 0)
            total_rev += rev
            total_ord += ord_cnt
            cx = round(plot_left + (idx + 0.5) * slot_w, 1)
            ord_h = round(max(0.0, min(1.0, ord_cnt / ord_ceiling) * plot_height), 1) if ord_ceiling > 0 else 0.0
            ord_y = round(plot_bottom - ord_h, 1)
            rev_y = round(plot_bottom - (min(1.0, rev / rev_ceiling) * plot_height), 1) if rev_ceiling > 0 else plot_bottom
            combo_pts.append({
                "label": p.get("label", ""),
                "order_count": ord_cnt,
                "revenue": round(rev, 2),
                "center": cx,
                "bar_x": round(cx - (bar_w / 2.0), 1),
                "bar_width": bar_w,
                "bar_y": ord_y,
                "bar_height": ord_h,
                "revenue_y": rev_y,
                "show_label": (idx % label_step == 0) or (idx == count - 1),
            })
            line_coords.append(f"{cx},{rev_y}")
            area_coords.append(f"{cx},{rev_y}")

        area_poly = ""
        if combo_pts:
            first_x = combo_pts[0]["center"]
            last_x = combo_pts[-1]["center"]
            area_poly = f"{first_x},{plot_bottom} " + " ".join(area_coords) + f" {last_x},{plot_bottom}"

        combo_charts[key] = {
            "has_data": has_activity,
            "width": width,
            "plot_left": plot_left,
            "plot_right": plot_right,
            "plot_top": plot_top,
            "plot_bottom": plot_bottom,
            "rev_ticks": rev_ticks,
            "ord_ticks": ord_ticks,
            "line_points": " ".join(line_coords),
            "area_points": area_poly,
            "points": combo_pts,
            "total_revenue": round(total_rev, 2),
            "total_orders": total_ord,
            "range_label": tseries.get("range_label", "Selected Period"),
        }

    return combo_charts


def _build_order_status_donut(workflow_dist, total_orders):
    """Build SVG doughnut slices for Order Fulfillment Statuses (separate from Payment Statuses)."""
    color_map = {
        "confirmed": "#142235",
        "for_scheduling": "#D97706",
        "ready_for_dispatch": "#2563EB",
        "in_transit": "#0284C7",
        "completed": "#047857",
        "cancelled": "#C83227",
    }
    circumference = round(2 * math.pi * 58.0, 2)
    slices = []
    running_offset = 0.0
    total_cnt = max(0, int(total_orders or 0))
    for st in (workflow_dist or []):
        cnt = int(st.get("count") or 0)
        pct = float(st.get("pct") or 0.0)
        dash_len = round((cnt / total_cnt) * circumference, 2) if total_cnt > 0 else 0.0
        slices.append({
            "key": st.get("key", ""),
            "label": st.get("label", ""),
            "count": cnt,
            "pct": pct,
            "tone": st.get("tone", "neutral"),
            "color": color_map.get(st.get("key", ""), "#64748B"),
            "dash_length": dash_len,
            "dash_offset": round(running_offset, 2),
        })
        running_offset += dash_len
    return {
        "total": total_cnt,
        "circumference": circumference,
        "slices": slices,
    }


def _build_dashboard_live_records(conn, category_id="", product_id=""):
    """Fetch live customer count, recent orders, orders requiring attention, and completed deliveries."""
    registered_customers = 0
    try:
        row_c = conn.execute(
            "SELECT COUNT(*) AS c FROM users WHERE role = 'customer' AND is_active = 1"
        ).fetchone()
        registered_customers = int(row_c["c"] or 0) if row_c else 0
    except Exception:
        registered_customers = 0

    item_filter_sql = ""
    item_params = []
    if str(product_id).isdigit() or str(category_id).isdigit():
        item_filter_sql += """
            AND EXISTS (
                SELECT 1 FROM order_items oi_f
                JOIN products p_f ON oi_f.product_id = p_f.id
                WHERE oi_f.order_id = o.id
        """
        if str(product_id).isdigit():
            item_filter_sql += " AND oi_f.product_id = ?"
            item_params.append(int(product_id))
        if str(category_id).isdigit():
            item_filter_sql += " AND p_f.category_id = ?"
            item_params.append(int(category_id))
        item_filter_sql += ")"

    recent_orders = []
    try:
        ro_rows = conn.execute(
            f"""
            SELECT o.id, o.order_code, COALESCE(u.name, o.recipient_name) AS customer_name,
                   o.created_at, o.subtotal, o.delivery_fee, o.vat_amount, o.total_amount,
                   o.order_status, o.schedule_status,
                   p.method AS payment_method, p.payment_status, d.delivery_status
            FROM orders o
            JOIN users u ON o.customer_id = u.id
            LEFT JOIN payments p ON p.id = (
                SELECT id FROM payments p2 WHERE p2.order_id = o.id ORDER BY p2.id DESC LIMIT 1
            )
            LEFT JOIN deliveries d ON d.order_id = o.id
            WHERE u.role = 'customer'
              AND EXISTS (SELECT 1 FROM order_items oi_ro WHERE oi_ro.order_id = o.id)
              {item_filter_sql}
            ORDER BY o.created_at DESC, o.id DESC
            LIMIT 8
            """,
            item_params,
        ).fetchall()
        for r in ro_rows:
            dt = _parse_dt(r["created_at"])
            o_lbl, o_tone = _format_order_status_ui(r["order_status"], r["schedule_status"], r["delivery_status"])
            p_lbl, p_tone = _format_payment_status_ui(r["payment_method"], r["payment_status"])
            recent_orders.append({
                "id": int(r["id"]),
                "order_code": r["order_code"] or f"#{r['id']}",
                "customer_name": _format_person_name(r["customer_name"], "Customer"),
                "order_date": dt.strftime("%b %d, %Y") if dt else str(r["created_at"] or "")[:10],
                "total_amount": order_net_total(dict(r)),
                "payment_label": p_lbl,
                "payment_tone": p_tone,
                "order_status_label": o_lbl,
                "order_status_tone": o_tone,
            })
    except Exception:
        recent_orders = []

    ready_dispatch_cnt = 0
    live_open_orders_cnt = 0
    live_awaiting_admin_cnt = 0
    live_qr_pending_cnt = 0
    live_qr_pending_amt = 0.0
    live_cod_due_cnt = 0
    live_cod_due_amt = 0.0
    try:
        att_rows = conn.execute(
            f"""
            SELECT o.order_status, p.method AS payment_method, p.payment_status,
                   o.subtotal, o.delivery_fee, o.vat_amount, o.total_amount
            FROM orders o
            JOIN users u ON o.customer_id = u.id
            LEFT JOIN payments p ON p.id = (
                SELECT id FROM payments p2 WHERE p2.order_id = o.id ORDER BY p2.id DESC LIMIT 1
            )
            WHERE u.role = 'customer'
              AND LOWER(COALESCE(o.order_status, '')) NOT IN ('delivered', 'cancelled', 'rejected', 'payment_rejected')
              {item_filter_sql}
            """,
            item_params,
        ).fetchall()
        for r in att_rows:
            live_open_orders_cnt += 1
            st = (r["order_status"] or "").strip().lower()
            ps = (r["payment_status"] or "").strip().lower()
            pm = (r["payment_method"] or "").strip().lower()
            amt = order_net_total(dict(r))
            if st in (
                "pending", "pending_review", "pending_scheduling", "for_scheduling",
                "awaiting_confirmation", "pending_payment", "pending_payment_verification", "payment_pending",
            ):
                live_awaiting_admin_cnt += 1
            if pm == "qr" and ps in ("pending_verification", "pending"):
                live_qr_pending_cnt += 1
                live_qr_pending_amt = round(live_qr_pending_amt + amt, 2)
            elif pm == "cash" and ps in ("payment_due", "pending"):
                live_cod_due_cnt += 1
                live_cod_due_amt = round(live_cod_due_amt + amt, 2)
            if st in ("ready_for_dispatch", "scheduled"):
                ready_dispatch_cnt += 1
    except Exception:
        ready_dispatch_cnt = 0

    live_active_deliveries_cnt = 0
    live_in_transit_cnt = 0
    try:
        dl_rows = conn.execute(
            f"""
            SELECT LOWER(COALESCE(d.delivery_status, '')) AS dst
            FROM deliveries d
            JOIN orders o ON d.order_id = o.id
            JOIN users u ON o.customer_id = u.id
            WHERE u.role = 'customer'
              AND LOWER(COALESCE(o.order_status, '')) NOT IN ('cancelled', 'rejected', 'payment_rejected')
              AND LOWER(COALESCE(d.delivery_status, '')) NOT IN ('delivered', 'cancelled')
              {item_filter_sql}
            """,
            item_params,
        ).fetchall()
        for dr in dl_rows:
            live_active_deliveries_cnt += 1
            if dr["dst"] in ("en_route", "out_for_delivery", "loading", "in_transit"):
                live_in_transit_cnt += 1
    except Exception:
        live_active_deliveries_cnt = 0
        live_in_transit_cnt = 0

    completed_deliveries_list = []
    try:
        cd_rows = conn.execute(
            f"""
            SELECT d.delivery_code, o.order_code, COALESCE(u.name, o.recipient_name) AS customer_name,
                   COALESCE(drv.name, 'Unassigned') AS driver_name,
                   COALESCE(t.truck_code, 'Fleet Vehicle') AS truck_code,
                   o.assigned_date, d.delivery_window, d.delivered_at, d.authorized_at
            FROM deliveries d
            JOIN orders o ON d.order_id = o.id
            JOIN users u ON o.customer_id = u.id
            LEFT JOIN users drv ON drv.id = d.driver_id
            LEFT JOIN trucks t ON t.id = d.truck_id
            WHERE u.role = 'customer'
              AND (LOWER(COALESCE(d.delivery_status, '')) = 'delivered' OR LOWER(COALESCE(o.order_status, '')) = 'delivered')
              AND LOWER(COALESCE(o.order_status, '')) NOT IN ('cancelled', 'rejected', 'payment_rejected')
              {item_filter_sql}
            ORDER BY COALESCE(d.delivered_at, d.authorized_at) DESC, d.id DESC
            LIMIT 6
            """,
            item_params,
        ).fetchall()
        for r in cd_rows:
            del_dt = _parse_dt(r["delivered_at"] or r["authorized_at"])
            sched_dt = _parse_dt(r["assigned_date"])
            if del_dt and sched_dt:
                if del_dt.date() <= sched_dt.date():
                    adh_lbl, adh_tone = "On Time", "green"
                else:
                    adh_lbl, adh_tone = "Delayed", "amber"
            else:
                adh_lbl, adh_tone = "Completed", "green"
            completed_deliveries_list.append({
                "delivery_code": r["delivery_code"] or "-",
                "order_code": r["order_code"] or "-",
                "customer_name": _format_person_name(r["customer_name"], "Customer"),
                "driver_name": _format_person_name(r["driver_name"], "Unassigned"),
                "truck_code": r["truck_code"] or "-",
                "delivered_label": del_dt.strftime("%b %d, %Y %H:%M") if del_dt else "-",
                "assigned_date": r["assigned_date"] or "-",
                "adherence_label": adh_lbl,
                "adherence_tone": adh_tone,
            })
    except Exception:
        completed_deliveries_list = []

    return {
        "registered_customers": registered_customers,
        "recent_orders": recent_orders,
        "ready_for_dispatch_count": ready_dispatch_cnt,
        "recent_completed_deliveries": completed_deliveries_list,
        "live_ops": {
            "open_orders_count": live_open_orders_cnt,
            "awaiting_admin_count": live_awaiting_admin_cnt,
            "pending_qr_count": live_qr_pending_cnt,
            "pending_qr_amount": live_qr_pending_amt,
            "cod_due_count": live_cod_due_cnt,
            "cod_due_amount": live_cod_due_amt,
            "ready_for_dispatch_count": ready_dispatch_cnt,
            "active_deliveries_count": live_active_deliveries_cnt,
            "in_transit_count": live_in_transit_cnt,
        },
    }


def build_dashboard_intelligence(conn, forecast, ops_overview=None):
    """Build Single-Source-of-Truth dashboard metrics, zero-VAT sales breakdowns, and 4-part BI findings."""
    f = forecast.get("filters") or {}
    kpis = forecast.get("kpis") or {}
    dq = forecast.get("data_quality") or {}
    mov = forecast.get("movement_summary") or {}
    all_rows = forecast.get("all_inventory_rows") or []
    horizon = int(f.get("horizon") or 30)

    ops = ops_overview or {}
    ops_f = ops.get("filters") or {}
    ops_k = ops.get("kpis") or {}
    orders = ops.get("orders") or []
    start_s = ops_f.get("start_date") or ""
    end_s = ops_f.get("end_date") or ""
    cat_s = ops_f.get("category_id") or ""
    prod_s = ops_f.get("product_id") or ""
    item_filtered = bool(str(cat_s).isdigit() or str(prod_s).isdigit())

    # 1. Canonical Sales (Zero VAT: validated billed order totals vs separated merchandise & delivery fees), Open Orders & Cohort Deliveries
    cur_orders = int(ops_k.get("total_orders") or 0)
    cur_sales = float(ops_k.get("total_revenue") or 0.0)
    cur_aov = float(ops_k.get("avg_order_value") or 0.0)
    realized_orders = ops_k.get("realized_orders") or []

    # Separate merchandise revenue & delivery fees cleanly (Zero VAT calculations)
    order_item_totals = {}
    if item_filtered and orders:
        try:
            from app.services.reports_service import _compute_order_item_totals
            order_item_totals = _compute_order_item_totals(
                conn, [int(o["id"]) for o in orders if o.get("id") is not None], cat_s, prod_s
            )
        except Exception:
            order_item_totals = {}

    if item_filtered:
        merchandise_revenue = round(cur_sales, 2)
        delivery_fees_total = 0.0
    else:
        merchandise_revenue = round(sum(float(o.get("subtotal") or 0.0) for o in realized_orders), 2)
        delivery_fees_total = round(sum(float(o.get("delivery_fee") or 0.0) for o in realized_orders), 2)

    delivery_analytics = _build_dashboard_delivery_cohort(conn, start_s, end_s, cat_s, prod_s)
    cur_deliv = int(delivery_analytics.get("completed_deliveries") or 0)
    low_stock_cur = int(ops_k.get("low_stock_products") if ops_k.get("low_stock_products") is not None else (kpis.get("low_stock_count") or 0) + (kpis.get("out_of_stock_count") or 0))

    # Open Orders vs Awaiting Admin Action (replaces inconsistent 'pending_orders = 2')
    open_orders_count = sum(
        1 for o in orders
        if (o.get("order_status") or "").strip().lower() not in ("delivered", "cancelled", "rejected", "payment_rejected")
    )
    awaiting_admin_count = sum(
        1 for o in orders
        if (o.get("order_status") or "").strip().lower() in (
            "pending", "pending_review", "pending_scheduling", "for_scheduling",
            "awaiting_confirmation", "pending_payment", "pending_payment_verification", "payment_pending",
        )
    )

    is_bounded = bool(start_s and end_s and ops_f.get("preset") not in ("all", "", None))
    prior = _fetch_prior_period_summary(conn, start_s, end_s, cat_s, prod_s) if is_bounded else None

    if item_filtered:
        sales_scope_sub = "Product merchandise" if str(prod_s).isdigit() else "Category merchandise"
    else:
        sales_scope_sub = f"Merchandise ₱{merchandise_revenue:,.2f} · Delivery ₱{delivery_fees_total:,.2f}"

    if prior:
        sales_cmp = _compute_valid_delta(cur_sales, prior["total_revenue"], "Total Sales", is_currency=True)
        sales_cmp["explanation"] = f"{sales_scope_sub} · {sales_cmp['explanation']}"
        orders_cmp = _compute_valid_delta(cur_orders, prior["total_orders"], "Total Orders")
        aov_cmp = _compute_valid_delta(cur_aov, prior["avg_order_value"], "Average Order Value", is_currency=True)
        deliv_cmp = _compute_valid_delta(cur_deliv, prior["completed_deliveries"], "Completed Deliveries")
    else:
        no_cmp = lambda val_note: {
            "has_valid_pct": False,
            "direction": "flat",
            "tone": "neutral",
            "pct_change": None,
            "badge": "Current scope",
            "explanation": val_note,
        }
        sales_cmp = no_cmp(sales_scope_sub)
        orders_cmp = no_cmp("")
        aov_cmp = no_cmp("")
        deliv_cmp = no_cmp("")

    live_records = _build_dashboard_live_records(conn, cat_s, prod_s)
    combo_charts = _build_sales_orders_combo_charts(ops)
    order_status_donut = _build_order_status_donut(
        ops.get("workflow_status_distribution") or [],
        cur_orders,
    )
    purchasing_customers = int(ops_k.get("purchasing_customers") or 0)
    mixed_unit_products = [r["name"] for r in all_rows if r.get("has_mixed_units")]

    overview_cards = {
        "has_prior_comparison": bool(prior),
        "prior_label": prior["prev_label"] if prior else None,
        "open_orders_count": open_orders_count,
        "awaiting_admin_count": awaiting_admin_count,
        "ready_for_dispatch_count": live_records["ready_for_dispatch_count"],
        "live_ops": live_records["live_ops"],
        "merchandise_revenue": merchandise_revenue,
        "delivery_fees_total": delivery_fees_total,
        "customers": {
            "registered_active_count": live_records["registered_customers"],
            "ordering_in_scope_count": purchasing_customers,
        },
        "sales": sales_cmp,
        "orders": orders_cmp,
        "aov": aov_cmp,
        "deliveries": deliv_cmp,
        "pending_note": f"{open_orders_count} open order{'s' if open_orders_count != 1 else ''} awaiting completion ({awaiting_admin_count} awaiting admin review/scheduling).",
        "low_stock_note": f"{low_stock_cur} active product{'s' if low_stock_cur != 1 else ''} at or below stock threshold.",
    }

    # 2. Sales, Orders & Canonical Payment Verification Analysis
    daily_pts = (ops.get("daily_activity") or {}).get("points") or []
    active_pts = [p for p in daily_pts if int(p.get("order_count") or 0) > 0]
    peak_sales_pt = max(active_pts, key=lambda p: (float(p.get("revenue") or 0.0), int(p.get("order_count") or 0)), default=None)
    peak_vol_pt = max(active_pts, key=lambda p: (int(p.get("order_count") or 0), float(p.get("revenue") or 0.0)), default=None)

    total_ord = len(orders)
    cancelled_cnt = sum(1 for o in orders if (o.get("order_status") or "").lower() in ("cancelled", "rejected", "payment_rejected"))
    completed_ord_cnt = int(ops_k.get("completed_orders") or 0)
    cancelled_pct = round((cancelled_cnt / total_ord) * 100.0, 1) if total_ord else 0.0
    completion_ord_pct = round((completed_ord_cnt / total_ord) * 100.0, 1) if total_ord else 0.0

    if not daily_pts or cur_orders == 0:
        sales_headline = "No customer orders recorded for the selected date range and filters."
        sales_observation = "Adjust date filters or category selection to inspect historical sales activity."
    elif sales_cmp["has_valid_pct"]:
        dir_word = "increased" if sales_cmp["pct_change"] > 0 else ("decreased" if sales_cmp["pct_change"] < 0 else "remained unchanged")
        sales_headline = f"Sales {dir_word} by {abs(sales_cmp['pct_change'])}% compared with the prior period."
        sales_observation = (
            f"{sales_cmp['explanation']} "
            + (f"Peak single-day realized sales reached ₱{peak_sales_pt['revenue']:,.2f} on {peak_sales_pt['label']}. " if peak_sales_pt else "")
            + "Cause of demand shifts cannot be established solely from order transaction timestamps."
        )
    else:
        if peak_sales_pt:
            sales_headline = f"Realized sales totaled ₱{cur_sales:,.2f}, peaking at ₱{peak_sales_pt['revenue']:,.2f} on {peak_sales_pt['label']}."
        else:
            sales_headline = f"Realized sales totaled ₱{cur_sales:,.2f} across {cur_orders} order(s)."
        if len(active_pts) >= 4:
            mid = len(active_pts) // 2
            first_half_orders = sum(int(p["order_count"] or 0) for p in active_pts[:mid])
            second_half_orders = sum(int(p["order_count"] or 0) for p in active_pts[mid:])
            sales_observation = (
                f"Activity spanned {len(active_pts)} active day(s): {first_half_orders} order(s) in the earlier half vs. {second_half_orders} order(s) in the latter half. "
                "Root causes of day-to-day ordering fluctuations cannot be determined from order records alone."
            )
        else:
            sales_observation = f"Orders occurred on {len(active_pts)} active day(s) in the selected period ({ops_f.get('period_label', 'All History')})."

    # Compute realized merchandise item revenue sum so Top-Selling Share % divides merchandise by merchandise (not post-fee total_amount)
    realized_item_rev_total = 0.0
    if realized_orders:
        try:
            r_ids = [int(o["id"]) for o in realized_orders if o.get("id") is not None]
            if r_ids:
                ph_r = ",".join("?" for _ in r_ids)
                sql_ir = f"""
                    SELECT COALESCE(SUM(oi.subtotal), 0)
                    FROM order_items oi
                    JOIN products p ON oi.product_id = p.id
                    WHERE oi.order_id IN ({ph_r})
                """
                ir_params = list(r_ids)
                if str(cat_s).isdigit():
                    sql_ir += " AND p.category_id = ?"
                    ir_params.append(int(cat_s))
                if str(prod_s).isdigit():
                    sql_ir += " AND oi.product_id = ?"
                    ir_params.append(int(prod_s))
                realized_item_rev_total = float(conn.execute(sql_ir, ir_params).fetchone()[0] or 0.0)
        except Exception:
            realized_item_rev_total = 0.0

    share_denom = realized_item_rev_total if realized_item_rev_total > 0 else cur_sales
    top_products_enriched = []
    for prod in (ops.get("top_selling_products") or []):
        rev = float(prod.get("revenue") or 0.0)
        qty_s = int(prod.get("qty_sold") or 0)
        share_pct = round((rev / share_denom) * 100.0, 1) if share_denom > 0 else 0.0
        item_copy = dict(prod)
        item_copy["share_pct"] = share_pct
        item_copy["unit_label"] = _format_unit_word(prod.get("unit"), qty_s)
        top_products_enriched.append(item_copy)

    order_vol_note = (
        f"Cancelled/rejected orders represent {cancelled_pct}% ({cancelled_cnt} of {total_ord}) of recorded orders; "
        f"completed orders represent {completion_ord_pct}% ({completed_ord_cnt} of {total_ord})."
        if total_ord > 0
        else "No orders recorded in this selection."
    )
    if peak_vol_pt:
        order_vol_peak = f"Highest volume: {peak_vol_pt['order_count']} order(s) on {peak_vol_pt['label']}."
    else:
        order_vol_peak = "No daily order peak in current scope."

    # Canonical Payment Analysis (separates QR Pending Verification from COD Due, aligns Category filter, mirrors Rejected)
    qr_bucket = {"key": "qr", "label": "Online QR", "count": 0, "verified_count": 0, "pending_count": 0, "rejected_count": 0, "realized_amount": 0.0, "pending_amount": 0.0, "pct": 0.0}
    cash_bucket = {"key": "cash", "label": "Cash on Delivery", "count": 0, "verified_count": 0, "pending_count": 0, "rejected_count": 0, "realized_amount": 0.0, "pending_amount": 0.0, "pct": 0.0}
    verified_pay_cnt = 0
    verified_pay_amt = 0.0
    pending_qr_cnt = 0
    pending_qr_amt = 0.0
    cod_due_cnt = 0
    cod_due_amt = 0.0
    rejected_pay_cnt = 0
    rejected_pay_amt = 0.0
    cancelled_verified_cnt = 0
    cancelled_verified_amt = 0.0

    for o in orders:
        oid = o.get("id")
        ost = (o.get("order_status") or "").strip().lower()
        method = (o.get("payment_method") or "").strip().lower()
        pstat = (o.get("payment_status") or "").strip().lower()
        if item_filtered and oid is not None:
            amt = float(order_item_totals.get(int(oid), (0.0, 0))[0])
        else:
            amt = order_net_payment_amount(o)

        is_cancelled_ord = ost in ("cancelled", "rejected", "payment_rejected")
        is_rejected_pay = pstat in ("rejected", "failed", "payment_rejected") or ost == "payment_rejected"
        if is_rejected_pay:
            rejected_pay_cnt += 1
            rejected_pay_amt = round(rejected_pay_amt + amt, 2)
            if method == "qr":
                qr_bucket["rejected_count"] += 1
            elif method == "cash":
                cash_bucket["rejected_count"] += 1
            continue
        if is_cancelled_ord:
            if pstat in ("verified", "paid"):
                cancelled_verified_cnt += 1
                cancelled_verified_amt = round(cancelled_verified_amt + amt, 2)
            continue

        if method not in ("qr", "cash"):
            continue
        tb = qr_bucket if method == "qr" else cash_bucket
        tb["count"] += 1
        if (method == "qr" and pstat in ("verified", "paid")) or (method == "cash" and pstat == "paid"):
            tb["verified_count"] += 1
            tb["realized_amount"] = round(tb["realized_amount"] + amt, 2)
            verified_pay_cnt += 1
            verified_pay_amt = round(verified_pay_amt + amt, 2)
        elif method == "cash" and pstat in ("payment_due", "pending", "unpaid"):
            tb["pending_count"] += 1
            tb["pending_amount"] = round(tb["pending_amount"] + amt, 2)
            cod_due_cnt += 1
            cod_due_amt = round(cod_due_amt + amt, 2)
        else:
            tb["pending_count"] += 1
            tb["pending_amount"] = round(tb["pending_amount"] + amt, 2)
            pending_qr_cnt += 1
            pending_qr_amt = round(pending_qr_amt + amt, 2)

    active_pay_total = qr_bucket["count"] + cash_bucket["count"]
    if active_pay_total > 0:
        qr_bucket["pct"] = round((qr_bucket["count"] / active_pay_total) * 100.0, 1)
        cash_bucket["pct"] = round((cash_bucket["count"] / active_pay_total) * 100.0, 1)

    pay_note_parts = [
        f"QR awaiting admin verification: {pending_qr_cnt} (₱{pending_qr_amt:,.2f}).",
        f"COD payment due on delivery: {cod_due_cnt} (₱{cod_due_amt:,.2f}).",
    ]
    if cancelled_verified_cnt > 0:
        pay_note_parts.append(
            f"{cancelled_verified_cnt} cancelled order(s) (₱{cancelled_verified_amt:,.2f}) are excluded from realized revenue."
        )
    pay_note_parts.append("Unverified QR and unpaid COD are excluded from Total Sales.")

    payment_summary = {
        "verified_count": verified_pay_cnt,
        "verified_amount": verified_pay_amt,
        "pending_count": pending_qr_cnt,
        "pending_amount": pending_qr_amt,
        "cod_due_count": cod_due_cnt,
        "cod_due_amount": cod_due_amt,
        "rejected_count": rejected_pay_cnt,
        "rejected_amount": rejected_pay_amt,
        "cancelled_verified_count": cancelled_verified_cnt,
        "cancelled_verified_amount": cancelled_verified_amt,
        "qr": qr_bucket,
        "cash": cash_bucket,
        "has_data": bool(active_pay_total > 0 or rejected_pay_cnt > 0),
        "note": " ".join(pay_note_parts),
    }

    # 3. Inventory & Delivery Contextual Insights (Curated Cross-Domain Selection, max 1 card per domain when diverse alerts exist)
    net_ch = int(mov.get("net_change") or 0)
    s_in = int(mov.get("total_stock_in") or 0)
    s_out = int(mov.get("total_stock_out") or 0)

    # 4. Delivery Trend & Cohort Analytics
    delivery_trend = _build_delivery_trend_bars(conn, start_s, end_s, cat_s, prod_s)
    deliv = delivery_analytics

    # 5. Structured Cross-Domain Business Insights (Inventory + Orders/Payments + Sales + Delivery)
    oos_demand_rows = sorted(
        [r for r in all_rows if r["stock_quantity"] <= 0 and (r["units_sold"] > 0 or r["projected_demand"] > 0)],
        key=lambda x: (-x["projected_demand"], -x["units_sold"], x["name"].lower()),
    )
    stocked_short = sorted(
        [r for r in all_rows if r["stock_quantity"] > 0 and r["projected_demand"] > r["stock_quantity"]],
        key=lambda x: (x["stock_difference"], -x["projected_demand"], x["name"].lower()),
    )

    inventory_candidates = []
    if oos_demand_rows and stocked_short:
        oos_names = " & ".join(r["name"] for r in oos_demand_rows[:2])
        lead = stocked_short[0]
        short_q = lead["projected_demand"] - lead["stock_quantity"]
        lu = _format_unit_word(lead["unit"], short_q)
        inventory_candidates.append({
            "category": "INVENTORY",
            "tone": "red",
            "priority": "Critical",
            "finding": f"{oos_names} out of stock; {lead['name']} short {short_q:,} {lu} ({horizon}d).",
            "recommended_action": "Restock zero-stock SKUs first, then cover projected deficits.",
        })
    elif oos_demand_rows:
        oos_names = ", ".join(r["name"] for r in oos_demand_rows[:3])
        inventory_candidates.append({
            "category": "INVENTORY",
            "tone": "red",
            "priority": "Critical",
            "finding": f"{oos_names} out of stock with active demand.",
            "recommended_action": "Restock blocked SKUs before taking new orders.",
        })
    elif stocked_short:
        lead = stocked_short[0]
        short_q = lead["projected_demand"] - lead["stock_quantity"]
        lu = _format_unit_word(lead["unit"], short_q)
        inventory_candidates.append({
            "category": "INVENTORY",
            "tone": "amber",
            "priority": "High",
            "finding": f"{lead['name']} short {short_q:,} {lu} vs. {horizon}d pace{' (+' + str(len(stocked_short) - 1) + ' more)' if len(stocked_short) > 1 else ''}.",
            "recommended_action": f"Plan restock of {short_q:,} {lu}{' (preliminary)' if dq.get('is_preliminary') else ''}.",
        })
    elif mov.get("has_data") and net_ch < 0:
        inventory_candidates.append({
            "category": "INVENTORY",
            "tone": "amber",
            "priority": "Medium",
            "finding": f"Stock out ({s_out:,}) exceeded stock in ({s_in:,}).",
            "recommended_action": "Check upcoming restocks against warehouse outflows.",
        })

    # Live payment queue insight uses un-filtered live queue unless item filter is active
    pay_qr_cnt = live_records["live_ops"]["pending_qr_count"] if not item_filtered else pending_qr_cnt
    pay_qr_amt = live_records["live_ops"]["pending_qr_amount"] if not item_filtered else pending_qr_amt
    pay_cod_cnt = live_records["live_ops"]["cod_due_count"] if not item_filtered else cod_due_cnt
    pay_cod_amt = live_records["live_ops"]["cod_due_amount"] if not item_filtered else cod_due_amt

    orders_payments_insight = None
    if pay_qr_cnt > 0 or pay_cod_cnt > 0:
        if pay_qr_cnt > 0 and pay_cod_cnt > 0:
            op_finding = f"₱{pay_qr_amt:,.2f} QR pending review; ₱{pay_cod_amt:,.2f} COD due on delivery."
            op_action = "Verify QR queue to schedule orders and track COD remittance."
        elif pay_qr_cnt > 0:
            op_finding = f"{pay_qr_cnt} QR submission(s) (₱{pay_qr_amt:,.2f}) awaiting verification."
            op_action = "Approve or reject proofs in Payments to unblock scheduling."
        else:
            op_finding = f"{pay_cod_cnt} COD order(s) (₱{pay_cod_amt:,.2f}) pending collection."
            op_action = "Confirm COD payment collection on delivery completion."
        orders_payments_insight = {
            "category": "ORDERS & PAYMENTS",
            "tone": "amber" if pay_qr_cnt > 0 else "blue",
            "priority": "High" if pay_qr_cnt > 0 else "Medium",
            "finding": op_finding,
            "recommended_action": op_action,
        }
    elif cancelled_cnt > 0 and total_ord > 0:
        orders_payments_insight = {
            "category": "ORDERS & PAYMENTS",
            "tone": "blue",
            "priority": "Info",
            "finding": f"{cancelled_cnt} of {total_ord} orders ({cancelled_pct}%) cancelled or rejected.",
            "recommended_action": "Review cancellation reasons in Orders.",
        }

    sales_insight = None
    if top_products_enriched:
        top_p = top_products_enriched[0]
        share_pct = float(top_p.get("share_pct") or 0.0)
        if sales_cmp.get("has_valid_pct"):
            trend_word = "up" if sales_cmp["pct_change"] > 0 else ("down" if sales_cmp["pct_change"] < 0 else "flat")
            s_find = f"Sales {trend_word} {abs(sales_cmp['pct_change'])}% vs. prior; {top_p['name']} holds {share_pct}% share."
        else:
            s_find = f"{top_p['name']} leads at {share_pct}% of item sales (₱{float(top_p.get('revenue') or 0.0):,.2f})."
        sales_insight = {
            "category": "SALES",
            "tone": "blue",
            "priority": "Info",
            "finding": s_find,
            "recommended_action": "Maintain buffer stock for top-revenue SKUs.",
        }

    delivery_insight = None
    if deliv.get("has_data"):
        delayed_d = int(deliv.get("delayed_count") or 0)
        pend_d = int(deliv.get("pending_deliveries") or 0)
        on_time_r = deliv.get("on_time_rate_pct")
        if delayed_d > 0:
            delivery_insight = {
                "category": "DELIVERY",
                "tone": "amber",
                "priority": "High",
                "finding": f"{delayed_d} deliver{'y' if delayed_d == 1 else 'ies'} delayed ({on_time_r}% on-time).",
                "recommended_action": "Adjust dispatch slots and vehicle routes in Deliveries.",
            }
        elif pend_d > 0:
            on_time_clause = f" ({on_time_r}% on-time)" if on_time_r is not None else ""
            delivery_insight = {
                "category": "DELIVERY",
                "tone": "blue",
                "priority": "Medium",
                "finding": f"{pend_d} dispatch{'es' if pend_d != 1 else ''} pending completion{on_time_clause}.",
                "recommended_action": "Assign drivers and authorize runs in Deliveries.",
            }

    # Assemble balanced 4-domain insights prioritized by severity
    bi_findings = []
    for candidate in (inventory_candidates[:1] + [orders_payments_insight, sales_insight, delivery_insight]):
        if candidate is not None:
            bi_findings.append(candidate)

    # Secondary inventory flow note only if fewer than 4 cross-domain cards exist and flow wasn't already chosen
    if len(bi_findings) < 4 and mov.get("has_data") and net_ch < 0 and oos_demand_rows:
        bi_findings.append({
            "category": "INVENTORY FLOW",
            "tone": "amber",
            "priority": "Medium",
            "finding": f"Net stock change is {net_ch:,} units ({s_out:,} out vs. {s_in:,} in).",
            "recommended_action": "Match outgoing demand against pending supplier restocks.",
        })

    return {
        "overview": overview_cards,
        "sales": {
            "headline": sales_headline,
            "observation": sales_observation,
            "peak_sales_point": peak_sales_pt,
            "peak_volume_point": peak_vol_pt,
            "active_days_count": len(active_pts),
            "total_orders": total_ord,
            "completed_orders": completed_ord_cnt,
            "completion_rate_pct": completion_ord_pct,
            "cancelled_count": cancelled_cnt,
            "cancelled_pct": cancelled_pct,
            "order_vol_peak": order_vol_peak,
            "top_selling": top_products_enriched,
            "payment_summary": payment_summary,
            "combo_charts": combo_charts,
            "order_status_donut": order_status_donut,
        },
        "operations": {
            "recent_orders": live_records["recent_orders"],
            "recent_completed_deliveries": live_records["recent_completed_deliveries"],
        },
        "inventory": {
            "mixed_unit_count": len(mixed_unit_products),
            "mixed_unit_products": mixed_unit_products,
        },
        "delivery": {
            "analytics": delivery_analytics,
            "trend": delivery_trend,
        },
        "findings": bi_findings[:4],
        "reliability": {
            "history_scope": ops_f.get("period_label", "All Available History"),
            "forecast_horizon_label": f"Next {horizon} days (moving average)",
            "inventory_snapshot_note": "Current stock counts reflect live warehouse balances and are unaffected by historical date filters.",
            "causal_limit_note": "System logs record transaction timestamps and quantities but do not record external market drivers or delivery delay causes.",
        },
    }
