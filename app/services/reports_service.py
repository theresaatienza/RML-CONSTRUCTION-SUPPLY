from datetime import datetime, timedelta
import math
import re
from xml.sax.saxutils import escape

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _clean_date(val):
    s = (val or "").strip()
    if not _DATE_RE.match(s):
        return ""
    try:
        datetime.strptime(s, "%Y-%m-%d")
    except ValueError:
        return ""
    return s


def _parse_dt(ts_str):
    if not ts_str:
        return None
    raw = str(ts_str).strip()
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return parsed.replace(tzinfo=None)
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(raw[:10] if fmt == "%Y-%m-%d" else raw[:19], fmt)
        except ValueError:
            continue
    return None


def _last_six_months(anchor_date=None):
    """Return list of 6 (YYYY-MM, MMM YY) tuples ending at anchor_date's month."""
    ref = anchor_date or datetime.now().date()
    y, m = ref.year, ref.month
    months = []
    for _ in range(6):
        dt = datetime(y, m, 1)
        months.append((dt.strftime("%Y-%m"), dt.strftime("%b %y")))
        m -= 1
        if m == 0:
            m = 12
            y -= 1
    months.reverse()
    return months


def _resolve_reporting_dates(preset, start_date_in, end_date_in):
    """Resolve (preset, start_date, end_date, prev_start, prev_end, label) for equivalent period comparison."""
    today = datetime.now().date()
    preset = (preset or "").strip().lower()
    sd = _clean_date(start_date_in)
    ed = _clean_date(end_date_in)

    if not preset and not sd and not ed:
        preset = "last30"

    if preset in ("last7", "last30", "last90"):
        days = int(preset[4:])
        end = today
        start = today - timedelta(days=days - 1)
        previous_end = start - timedelta(days=1)
        previous_start = previous_end - timedelta(days=days - 1)
        label = f"Last {days} Days"
        return (
            preset,
            start.strftime("%Y-%m-%d"),
            end.strftime("%Y-%m-%d"),
            previous_start.strftime("%Y-%m-%d"),
            previous_end.strftime("%Y-%m-%d"),
            label,
        )

    if preset in ("today", "daily"):
        s = today
        e = today
        ps = today - timedelta(days=1)
        return "daily", s.strftime("%Y-%m-%d"), e.strftime("%Y-%m-%d"), ps.strftime("%Y-%m-%d"), ps.strftime("%Y-%m-%d"), f"Daily ({s.strftime('%b %d, %Y')})"

    if preset in ("week", "weekly"):
        s = today - timedelta(days=today.weekday())
        e = today
        ps = s - timedelta(days=7)
        pe = e - timedelta(days=7)
        return "weekly", s.strftime("%Y-%m-%d"), e.strftime("%Y-%m-%d"), ps.strftime("%Y-%m-%d"), pe.strftime("%Y-%m-%d"), f"Weekly ({s.strftime('%b %d')} – {e.strftime('%b %d, %Y')})"

    if preset in ("month", "monthly"):
        s = today.replace(day=1)
        e = today
        prev_end_month = s - timedelta(days=1)
        ps = prev_end_month.replace(day=1)
        pe = prev_end_month.replace(day=min(today.day, prev_end_month.day))
        return "monthly", s.strftime("%Y-%m-%d"), e.strftime("%Y-%m-%d"), ps.strftime("%Y-%m-%d"), pe.strftime("%Y-%m-%d"), f"Monthly ({s.strftime('%B %Y')})"

    if preset in ("year", "yearly"):
        s = today.replace(month=1, day=1)
        e = today
        try:
            ps = s.replace(year=today.year - 1)
            pe = e.replace(year=today.year - 1)
        except ValueError:
            ps = s.replace(year=today.year - 1)
            pe = e.replace(year=today.year - 1, day=28)
        return "yearly", s.strftime("%Y-%m-%d"), e.strftime("%Y-%m-%d"), ps.strftime("%Y-%m-%d"), pe.strftime("%Y-%m-%d"), f"Yearly ({s.strftime('%Y')})"

    if sd and ed:
        s_dt = datetime.strptime(sd, "%Y-%m-%d").date()
        e_dt = datetime.strptime(ed, "%Y-%m-%d").date()
        if s_dt > e_dt:
            s_dt, e_dt = e_dt, s_dt
            sd, ed = s_dt.strftime("%Y-%m-%d"), e_dt.strftime("%Y-%m-%d")
        span_days = (e_dt - s_dt).days + 1
        pe_dt = s_dt - timedelta(days=1)
        ps_dt = pe_dt - timedelta(days=span_days - 1)
        return "custom", sd, ed, ps_dt.strftime("%Y-%m-%d"), pe_dt.strftime("%Y-%m-%d"), f"Custom ({sd} to {ed})"

    if sd or ed:
        return "custom", sd, ed, "", "", f"Custom ({sd or 'Start'} to {ed or 'Present'})"

    return "all", "", "", "", "", "All Time"


def _fetch_filtered_orders(conn, start_date, end_date, category_id, product_id):
    sql = """
        SELECT o.*,
               u.name AS customer_name,
               p.method AS payment_method,
               p.payment_status,
               p.amount AS payment_amount
        FROM orders o
        JOIN users u ON o.customer_id = u.id
        LEFT JOIN payments p ON o.id = p.order_id
        WHERE u.role = 'customer'
    """
    params = []
    if start_date:
        sql += " AND date(o.created_at) >= date(?)"
        params.append(start_date)
    if end_date:
        sql += " AND date(o.created_at) <= date(?)"
        params.append(end_date)
    if product_id.isdigit() or category_id.isdigit():
        sql += """
            AND EXISTS (
                SELECT 1 FROM order_items oi_f
                JOIN products p_f ON oi_f.product_id = p_f.id
                WHERE oi_f.order_id = o.id
        """
        if product_id.isdigit():
            sql += " AND oi_f.product_id = ?"
            params.append(int(product_id))
        if category_id.isdigit():
            sql += " AND p_f.category_id = ?"
            params.append(int(category_id))
        sql += ")"
    sql += " ORDER BY o.id DESC"
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def _is_realized_order(o):
    """Revenue rules: exclude cancelled/rejected; QR needs verified/paid; COD needs paid."""
    if o["order_status"] in ("cancelled", "rejected"):
        return False
    if o["payment_method"] == "qr":
        return o["payment_status"] in ("verified", "paid")
    if o["payment_method"] == "cash":
        return o["payment_status"] == "paid"
    return o["payment_status"] in ("verified", "paid")


def _compute_order_item_totals(conn, order_ids, category_id, product_id):
    """Return {order_id: (item_revenue, item_qty)} for exact item-level filtering."""
    if not order_ids:
        return {}
    ph = ",".join("?" for _ in order_ids)
    sql = f"""
        SELECT oi.order_id,
               COALESCE(SUM(oi.subtotal), 0) AS item_rev,
               COALESCE(SUM(oi.quantity), 0) AS item_qty
        FROM order_items oi
        JOIN products p ON oi.product_id = p.id
        WHERE oi.order_id IN ({ph})
    """
    params = list(order_ids)
    if product_id.isdigit():
        sql += " AND oi.product_id = ?"
        params.append(int(product_id))
    if category_id.isdigit():
        sql += " AND p.category_id = ?"
        params.append(int(category_id))
    sql += " GROUP BY oi.order_id"
    return {
        r["order_id"]: (round(float(r["item_rev"] or 0), 2), int(r["item_qty"] or 0))
        for r in conn.execute(sql, params).fetchall()
    }


def _summarize_period(conn, orders, category_id, product_id):
    item_filtered = category_id.isdigit() or product_id.isdigit()
    realized = [o for o in orders if _is_realized_order(o)]
    realized_ids = [o["id"] for o in realized]
    item_map = _compute_order_item_totals(conn, [o["id"] for o in orders], category_id, product_id)

    if item_filtered:
        total_revenue = round(sum(item_map.get(oid, (0.0, 0))[0] for oid in realized_ids), 2)
    else:
        total_revenue = round(sum(float(o["total_amount"] or 0) for o in realized), 2)

    qualifying_units = sum(item_map.get(oid, (0.0, 0))[1] for oid in realized_ids)
    realized_count = len(realized)
    avg_order_value = round(total_revenue / realized_count, 2) if realized_count else 0.0
    avg_units_per_tx = round(qualifying_units / realized_count, 2) if realized_count else 0.0

    completed_orders = [o for o in orders if o["order_status"] == "delivered"]
    cancelled_orders = [o for o in orders if o["order_status"] in ("cancelled", "rejected")]
    non_cancelled_orders = [o for o in orders if o["order_status"] not in ("cancelled", "rejected")]

    cust_counts = {}
    cust_completed = {}
    for o in non_cancelled_orders:
        cid = o["customer_id"]
        cust_counts[cid] = cust_counts.get(cid, 0) + 1
        if o["order_status"] == "delivered":
            cust_completed[cid] = cust_completed.get(cid, 0) + 1

    purchasing_customers = len(cust_counts)
    repeat_customers = sum(1 for cnt in cust_counts.values() if cnt >= 2)
    retention_rate = round((repeat_customers / purchasing_customers) * 100, 1) if purchasing_customers else 0.0
    repeat_completed_orders = sum(cust_completed.get(cid, 0) for cid, cnt in cust_counts.items() if cnt >= 2)
    repeat_share_pct = round((repeat_completed_orders / len(completed_orders)) * 100, 1) if completed_orders else 0.0

    cod_awaiting = round(
        sum(
            float(o["total_amount"] or 0)
            for o in non_cancelled_orders
            if o["payment_method"] == "cash" and o["payment_status"] in ("payment_due", "pending")
        ),
        2,
    )

    return {
        "_order_item_totals": item_map,
        "realized_orders": realized,
        "realized_ids": realized_ids,
        "total_revenue": total_revenue,
        "avg_order_value": avg_order_value,
        "avg_units_per_tx": avg_units_per_tx,
        "qualifying_units_sold": qualifying_units,
        "total_units_sold": qualifying_units,
        "retention_rate": retention_rate,
        "purchasing_customers": purchasing_customers,
        "repeat_customers": repeat_customers,
        "repeat_completed_orders": repeat_completed_orders,
        "repeat_share_pct": repeat_share_pct,
        "total_orders": len(orders),
        "completed_orders": len(completed_orders),
        "cancelled_orders": len(cancelled_orders),
        "cod_awaiting_collection": cod_awaiting,
    }


def _pct_change(cur_v, prev_v):
    if prev_v is None or prev_v == 0:
        return None
    return round(((cur_v - prev_v) / prev_v) * 100, 1)


def _format_php_short(val):
    v = float(val or 0)
    if v >= 1_000_000:
        return f"₱{v / 1_000_000:.1f}M"
    if v >= 1_000:
        return f"₱{v / 1_000:.1f}k"
    return f"₱{v:,.0f}"


def _axis_ticks(max_value, currency=False):
    ticks = []
    seen = set()
    baseline = 190.0
    plot_height = 160.0
    for fraction in (1.0, 0.75, 0.5, 0.25, 0.0):
        value = round(float(max_value or 0) * fraction, 2 if currency else 0)
        if value in seen:
            continue
        seen.add(value)
        label = f"₱{value:,.2f}" if currency and value < 1000 else (
            f"₱{value:,.0f}" if currency else f"{int(value):,}"
        )
        ticks.append({
            "y": round(baseline - fraction * plot_height, 1),
            "label": label,
        })
    return ticks


_STATUS_GROUPS = (
    {
        "key": "completed",
        "label": "Completed",
        "color": "#10A875",
        "statuses": {"delivered"},
    },
    {
        "key": "pending",
        "label": "Pending",
        "color": "#F59E0B",
        "statuses": {
            "pending", "pending_review", "pending_scheduling", "for_scheduling",
            "awaiting_confirmation", "pending_payment", "pending_payment_verification",
            "payment_pending",
        },
    },
    {
        "key": "processing",
        "label": "Processing",
        "color": "#7C3AED",
        "statuses": {
            "approved", "payment_verified", "ready_for_dispatch", "scheduled",
            "schedule_confirmed", "preparing", "out_for_delivery", "in_transit",
        },
    },
    {
        "key": "cancelled",
        "label": "Cancelled",
        "color": "#94A3B8",
        "statuses": {"cancelled"},
    },
    {
        "key": "rejected",
        "label": "Rejected",
        "color": "#EF4444",
        "statuses": {"rejected", "payment_rejected"},
    },
    {
        "key": "other",
        "label": "Other",
        "color": "#0EA5E9",
        "statuses": set(),
    },
)


def _build_status_distribution(orders):
    status_map = {
        status: group["key"]
        for group in _STATUS_GROUPS
        for status in group["statuses"]
    }
    counts = {group["key"]: 0 for group in _STATUS_GROUPS}
    actual_statuses = {group["key"]: set() for group in _STATUS_GROUPS}
    for order in orders:
        status = (order.get("order_status") or "unknown").strip().lower()
        key = status_map.get(status, "other")
        counts[key] += 1
        actual_statuses[key].add(status)

    total = len(orders)
    circumference = 364.42
    offset = 0.0
    distribution = []
    for group in _STATUS_GROUPS:
        count = counts[group["key"]]
        percentage = round(count / total * 100, 1) if total else 0.0
        arc_length = round(circumference * count / total, 2) if total else 0.0
        status_names = sorted(actual_statuses[group["key"]])
        distribution.append({
            "key": group["key"],
            "label": group["label"],
            "color": group["color"],
            "count": count,
            "percentage": percentage,
            "dash_length": arc_length,
            "dash_offset": round(offset, 2),
            "raw_statuses": ", ".join(status_names) if status_names else "None",
        })
        offset += arc_length
    return distribution


def _build_daily_series(
    conn, orders, start_date, end_date, category_id, product_id, item_totals=None
):
    dated_orders = []
    for order in orders:
        parsed = _parse_dt(order.get("created_at"))
        if parsed:
            dated_orders.append((order, parsed.date()))
    if not dated_orders:
        return {
            "points": [],
            "line_points": "",
            "width": 600,
            "max_orders": 0,
            "max_revenue": 0.0,
            "orders_ticks": [],
            "revenue_ticks": [],
            "range_label": "No order dates in this selection",
            "label_step": 1,
        }

    first_order_date = min(order_date for _, order_date in dated_orders)
    last_order_date = max(order_date for _, order_date in dated_orders)
    start = datetime.strptime(start_date, "%Y-%m-%d").date() if start_date else first_order_date
    end = datetime.strptime(end_date, "%Y-%m-%d").date() if end_date else max(datetime.now().date(), last_order_date)
    if end < start:
        return {
            "points": [],
            "line_points": "",
            "width": 600,
            "max_orders": 0,
            "max_revenue": 0.0,
            "orders_ticks": [],
            "revenue_ticks": [],
            "range_label": "No order dates in this selection",
            "label_step": 1,
        }

    daily = {}
    day_count = (end - start).days + 1
    for day_offset in range(day_count):
        day = start + timedelta(days=day_offset)
        daily[day.strftime("%Y-%m-%d")] = {"order_count": 0, "revenue": 0.0}

    if item_totals is None:
        item_totals = _compute_order_item_totals(
            conn, [order["id"] for order, _ in dated_orders], category_id, product_id
        )
    item_filtered = category_id.isdigit() or product_id.isdigit()
    for order, order_date in dated_orders:
        key = order_date.strftime("%Y-%m-%d")
        if key not in daily:
            continue
        daily[key]["order_count"] += 1
        if _is_realized_order(order):
            revenue = (
                item_totals.get(order["id"], (0.0, 0))[0]
                if item_filtered
                else float(order["total_amount"] or 0)
            )
            daily[key]["revenue"] = round(daily[key]["revenue"] + revenue, 2)

    max_orders = max((item["order_count"] for item in daily.values()), default=0)
    max_revenue = max((item["revenue"] for item in daily.values()), default=0.0)
    width = max(600, day_count * 16)
    plot_left = 48.0
    plot_width = width - plot_left - 16.0
    slot_width = plot_width / day_count
    bar_width = min(14.0, slot_width * 0.68)
    plot_height = 160.0
    baseline = 190.0
    label_step = max(1, math.ceil(day_count / 10))
    points = []
    line_coordinates = []
    for index, (day_key, values) in enumerate(daily.items()):
        center = plot_left + (index + 0.5) * slot_width
        order_height = (
            round(values["order_count"] / max_orders * plot_height, 1)
            if max_orders else 0.0
        )
        revenue_y = (
            round(baseline - values["revenue"] / max_revenue * plot_height, 1)
            if max_revenue else baseline
        )
        day = datetime.strptime(day_key, "%Y-%m-%d").date()
        points.append({
            "date": day_key,
            "label": day.strftime("%b %d"),
            "order_count": values["order_count"],
            "revenue": values["revenue"],
            "center": round(center, 1),
            "bar_x": round(center - bar_width / 2, 1),
            "bar_y": round(baseline - order_height, 1),
            "bar_width": round(bar_width, 1),
            "bar_height": order_height,
            "revenue_y": revenue_y,
            "show_label": index % label_step == 0 or index == day_count - 1,
        })
        line_coordinates.append(f"{round(center, 1)},{revenue_y}")

    return {
        "points": points,
        "line_points": " ".join(line_coordinates),
        "width": width,
        "max_orders": max_orders,
        "max_revenue": max_revenue,
        "orders_ticks": _axis_ticks(max_orders),
        "revenue_ticks": _axis_ticks(max_revenue, currency=True),
        "range_label": f"{start.strftime('%b %d, %Y')} – {end.strftime('%b %d, %Y')}",
        "label_step": label_step,
    }


def _build_customer_mix(conn, orders, start_date):
    selected_counts = {}
    for order in orders:
        if order["order_status"] in ("cancelled", "rejected"):
            continue
        customer_id = order["customer_id"]
        selected_counts[customer_id] = selected_counts.get(customer_id, 0) + 1

    customer_ids = list(selected_counts)
    if not customer_ids:
        return {"new": 0, "repeat": 0, "total": 0}

    if start_date:
        placeholders = ",".join("?" for _ in customer_ids)
        previous_orders = conn.execute(
            f"""
            SELECT customer_id, COUNT(*) AS order_count
            FROM orders
            WHERE customer_id IN ({placeholders})
              AND order_status NOT IN ('cancelled', 'rejected')
              AND date(created_at) < date(?)
            GROUP BY customer_id
            """,
            customer_ids + [start_date],
        ).fetchall()
        prior_customer_ids = {row["customer_id"] for row in previous_orders}
        repeat_customers = sum(
            1 for customer_id, count in selected_counts.items()
            if customer_id in prior_customer_ids or count >= 2
        )
    else:
        repeat_customers = sum(1 for count in selected_counts.values() if count >= 2)

    total_customers = len(customer_ids)
    repeat_percentage = round(repeat_customers / total_customers * 100, 1)
    return {
        "new": total_customers - repeat_customers,
        "repeat": repeat_customers,
        "total": total_customers,
        "new_pct": round((total_customers - repeat_customers) / total_customers * 100, 1),
        "repeat_pct": repeat_percentage,
    }


def build_operational_reports(conn, filters):
    """Build filtered operational KPIs, insights, and chart data from live DB records."""
    preset, start_date, end_date, prev_start, prev_end, period_label = _resolve_reporting_dates(
        filters.get("preset"),
        filters.get("start_date"),
        filters.get("end_date"),
    )
    category_id = (filters.get("category_id") or "").strip()
    product_id = (filters.get("product_id") or "").strip()

    orders = _fetch_filtered_orders(conn, start_date, end_date, category_id, product_id)
    kpis = _summarize_period(conn, orders, category_id, product_id)
    order_item_totals = kpis.pop("_order_item_totals")
    status_distribution = _build_status_distribution(orders)
    pending_orders = next(
        (status["count"] for status in status_distribution if status["key"] == "pending"),
        0,
    )
    daily_activity = _build_daily_series(
        conn, orders, start_date, end_date, category_id, product_id, order_item_totals
    )
    customer_mix = _build_customer_mix(conn, orders, start_date)

    prev_kpis = None
    if prev_start and prev_end:
        prev_orders = _fetch_filtered_orders(conn, prev_start, prev_end, category_id, product_id)
        prev_kpis = _summarize_period(conn, prev_orders, category_id, product_id)

    revenue_delta_pct = _pct_change(kpis["total_revenue"], prev_kpis["total_revenue"]) if prev_kpis else None
    completed_delta_pct = _pct_change(kpis["completed_orders"], prev_kpis["completed_orders"]) if prev_kpis else None

    realized_ids = kpis["realized_ids"]
    cat_filter_sql = " AND p.category_id = ?" if category_id.isdigit() else ""
    prod_filter_sql = " AND oi.product_id = ?" if product_id.isdigit() else ""
    item_filter_args = []
    if category_id.isdigit():
        item_filter_args.append(int(category_id))
    if product_id.isdigit():
        item_filter_args.append(int(product_id))

    top5_products = []
    top_selling_products = []
    if realized_ids:
        ph_r = ",".join("?" for _ in realized_ids)
        rows = conn.execute(
            f"""
            SELECT p.id, p.name, p.unit, c.name AS category_name,
                   SUM(oi.quantity) AS qty_sold,
                   SUM(oi.subtotal) AS revenue
            FROM order_items oi
            JOIN products p ON oi.product_id = p.id
            LEFT JOIN categories c ON p.category_id = c.id
            WHERE oi.order_id IN ({ph_r}) {cat_filter_sql} {prod_filter_sql}
            GROUP BY p.id, p.name, p.unit, c.name
            HAVING SUM(oi.subtotal) > 0
            ORDER BY revenue DESC, qty_sold DESC
            LIMIT 5
            """,
            list(realized_ids) + item_filter_args,
        ).fetchall()
        top5_products = [dict(r) for r in rows]

        quantity_rows = conn.execute(
            f"""
            SELECT p.id, p.name, p.unit, c.name AS category_name,
                   SUM(oi.quantity) AS qty_sold,
                   SUM(oi.subtotal) AS revenue
            FROM order_items oi
            JOIN products p ON oi.product_id = p.id
            LEFT JOIN categories c ON p.category_id = c.id
            WHERE oi.order_id IN ({ph_r}) {cat_filter_sql} {prod_filter_sql}
            GROUP BY p.id, p.name, p.unit, c.name
            HAVING SUM(oi.quantity) > 0
            ORDER BY qty_sold DESC, revenue DESC
            LIMIT 5
            """,
            list(realized_ids) + item_filter_args,
        ).fetchall()
        top_selling_products = [dict(r) for r in quantity_rows]
    cat_only_sql = " AND c.id = ?" if category_id.isdigit() else ""
    if realized_ids:
        ph_r = ",".join("?" for _ in realized_ids)
        c_args = list(realized_ids)
        if product_id.isdigit():
            c_args.append(int(product_id))
        if category_id.isdigit():
            c_args.append(int(category_id))
        prod_cond = " AND oi.product_id = ?" if product_id.isdigit() else ""
        cat_rows = conn.execute(
            f"""
            SELECT c.id, c.name, COALESCE(SUM(oi.subtotal), 0) AS revenue, COALESCE(SUM(oi.quantity), 0) AS qty_sold
            FROM categories c
            LEFT JOIN products p ON c.id = p.category_id
            LEFT JOIN order_items oi ON p.id = oi.product_id AND oi.order_id IN ({ph_r}) {prod_cond}
            WHERE 1=1 {cat_only_sql}
            GROUP BY c.id, c.name
            ORDER BY revenue DESC, c.name ASC
            """,
            c_args,
        ).fetchall()
        cat_sales = [dict(r) for r in cat_rows]
    else:
        c_args = [int(category_id)] if category_id.isdigit() else []
        cat_sales = [
            {"id": r["id"], "name": r["name"], "revenue": 0.0, "qty_sold": 0}
            for r in conn.execute(f"SELECT id, name FROM categories c WHERE 1=1 {cat_only_sql} ORDER BY name", c_args).fetchall()
        ]


    category_total_revenue = round(sum(float(c["revenue"] or 0) for c in cat_sales), 2)
    for category in cat_sales:
        category["revenue"] = round(float(category["revenue"] or 0), 2)
        category["percentage"] = (
            round(category["revenue"] / category_total_revenue * 100, 1)
            if category_total_revenue
            else 0.0
        )

    # Keep chart buckets within both the rolling six months and the chosen report dates.
    anchor_dt = datetime.strptime(end_date, "%Y-%m-%d").date() if end_date else datetime.now().date()
    six_months = _last_six_months(anchor_dt)
    six_start = f"{six_months[0][0]}-01"
    six_end = anchor_dt.strftime("%Y-%m-%d") if end_date else ""
    chart_start = max(six_start, start_date) if start_date else six_start
    chart_end = min(six_end, end_date) if six_end and end_date else six_end
    rolling_orders = _fetch_filtered_orders(conn, chart_start, chart_end, category_id, product_id)
    rolling_item_map = {
        order["id"]: order_item_totals.get(order["id"], (0.0, 0))
        for order in rolling_orders
    }
    item_filtered = category_id.isdigit() or product_id.isdigit()

    monthly_buckets = {
        ym: {
            "ym": ym, "label": lbl, "realized": 0.0, "pending": 0.0,
            "cancelled": 0.0, "payment_issue": 0.0, "units": 0,
            "realized_count": 0, "order_count": 0, "aov": 0.0,
        }
        for ym, lbl in six_months
    }
    for o in rolling_orders:
        dt = _parse_dt(o["created_at"])
        if not dt:
            continue
        ym = dt.strftime("%Y-%m")
        if ym not in monthly_buckets:
            continue
        b = monthly_buckets[ym]
        b["order_count"] += 1
        val = rolling_item_map.get(o["id"], (0.0, 0))[0] if item_filtered else float(o["total_amount"] or 0)
        qty = rolling_item_map.get(o["id"], (0.0, 0))[1]
        if _is_realized_order(o):
            b["realized"] = round(b["realized"] + val, 2)
            b["realized_count"] += 1
        elif o["order_status"] in ("cancelled", "rejected"):
            b["cancelled"] = round(b["cancelled"] + val, 2)
        elif o["payment_status"] in ("rejected", "failed", "refunded") or o["order_status"] == "payment_rejected":
            b["payment_issue"] = round(b["payment_issue"] + val, 2)
        else:
            b["pending"] = round(b["pending"] + val, 2)
        if o["order_status"] not in ("cancelled", "rejected"):
            b["units"] += qty

    for b in monthly_buckets.values():
        b["aov"] = round(b["realized"] / b["realized_count"], 2) if b["realized_count"] else 0.0

    m_list = [monthly_buckets[ym] for ym, _ in six_months]
    max_m_sales = max(
        [max(m["realized"], m["pending"], m["cancelled"], m["payment_issue"]) for m in m_list] or [0.0]
    )
    monthly_has_data = any(m["order_count"] for m in m_list)
    chart2_groups = []
    slot_w2 = 420 / 6
    bw2 = 10.0
    for idx, m in enumerate(m_list):
        cx = round(55 + idx * slot_w2 + slot_w2 / 2, 1)
        heights = {
            key: round((m[key] / max_m_sales) * 125.0, 1) if max_m_sales else 0.0
            for key in ("realized", "pending", "cancelled", "payment_issue")
        }
        chart2_groups.append({
            "label": m["label"],
            "realized": m["realized"],
            "pending": m["pending"],
            "cancelled": m["cancelled"],
            "payment_issue": m["payment_issue"],
            "real_label": _format_php_short(m["realized"]) if m["realized"] > 0 else "",
            "x1": round(cx - 22, 1),
            "y1": round(150 - heights["realized"], 1),
            "h1": heights["realized"],
            "x2": round(cx - 11, 1),
            "y2": round(150 - heights["pending"], 1),
            "h2": heights["pending"],
            "x3": round(cx + 1, 1),
            "y3": round(150 - heights["cancelled"], 1),
            "h3": heights["cancelled"],
            "x4": round(cx + 12, 1),
            "y4": round(150 - heights["payment_issue"], 1),
            "h4": heights["payment_issue"],
            "bw": bw2,
            "cx": cx,
        })

    max_m_units = max([m["units"] for m in m_list] or [0])
    max_m_aov = max([m["aov"] for m in m_list] or [0.0])
    chart4_items = []
    slot_w4 = 380 / 6
    bw4 = 26.0
    for idx, m in enumerate(m_list):
        cx = round(55 + idx * slot_w4 + slot_w4 / 2, 1)
        uh = round((m["units"] / max_m_units) * 120.0, 1) if max_m_units else 0.0
        ay = round(145 - ((m["aov"] / max_m_aov) * 115.0), 1) if max_m_aov else 145.0
        chart4_items.append({
            "label": m["label"],
            "units": m["units"],
            "aov": m["aov"],
            "order_count": m["order_count"],
            "aov_count": m["realized_count"],
            "aov_label": f"₱{m['aov']:,.2f}" if m["realized_count"] else "",
            "bx": round(cx - bw4 / 2, 1),
            "by": round(150 - uh, 1),
            "bw": bw4,
            "bh": uh,
            "cx": cx,
            "ay": ay,
        })

    # Highest demand counts quantities ordered in non-cancelled orders, regardless of payment.
    non_cancelled_ids = [o["id"] for o in orders if o["order_status"] not in ("cancelled", "rejected")]
    highest_demand_product = None
    if non_cancelled_ids:
        ph_nc = ",".join("?" for _ in non_cancelled_ids)
        hd_row = conn.execute(
            f"""
            SELECT p.name, p.unit, SUM(oi.quantity) AS qty_sold, COUNT(DISTINCT oi.order_id) AS order_count
            FROM order_items oi
            JOIN products p ON oi.product_id = p.id
            WHERE oi.order_id IN ({ph_nc}) {cat_filter_sql} {prod_filter_sql}
            GROUP BY p.id, p.name, p.unit
            ORDER BY qty_sold DESC
            LIMIT 1
            """,
            list(non_cancelled_ids) + item_filter_args,
        ).fetchone()
        if hd_row:
            highest_demand_product = dict(hd_row)

    # Automated Business Insights (Rule-based, strictly real DB data)
    insights = []
    top_cat = next((c for c in cat_sales if float(c["revenue"] or 0) > 0), None)
    if top_cat and category_total_revenue > 0:
        cat_share = top_cat["percentage"]
        insights.append({
            "title": "Top-Performing Category",
            "tone": "primary",
            "text": f"{top_cat['name']} generated the highest categorized item revenue at ₱{float(top_cat['revenue']):,.2f} ({cat_share}% of categorized realized item revenue).",
        })

    if highest_demand_product:
        insights.append({
            "title": "Highest-Demand Product",
            "tone": "teal",
            "text": f"{highest_demand_product['name']} recorded the highest volume with {highest_demand_product['qty_sold']} {highest_demand_product['unit']} ordered across {highest_demand_product['order_count']} non-cancelled order(s).",
        })

    if kpis["completed_orders"] > 0 and kpis["purchasing_customers"] > 0:
        insights.append({
            "title": "Repeat Customer Contribution",
            "tone": "emerald",
            "text": f"Repeat customers ({kpis['repeat_customers']} of {kpis['purchasing_customers']} buyers, {kpis['retention_rate']}% retention) contributed {kpis['repeat_share_pct']}% of completed orders ({kpis['repeat_completed_orders']} of {kpis['completed_orders']}).",
        })

    if customer_mix["total"]:
        insights.append({
            "title": "New vs. Returning Customers",
            "tone": "teal",
            "text": (
                f"{customer_mix['new']} new and {customer_mix['repeat']} returning customer(s) "
                "placed non-cancelled orders in this selection."
            ),
        })

    if revenue_delta_pct is not None:
        direction = "increased" if revenue_delta_pct > 0 else ("decreased" if revenue_delta_pct < 0 else "remained unchanged")
        insights.append({
            "title": "Period-over-Period Sales",
            "tone": "emerald" if revenue_delta_pct >= 0 else "warning",
            "text": f"Realized revenue {direction} by {abs(revenue_delta_pct)}% (₱{kpis['total_revenue']:,.2f} vs ₱{prev_kpis['total_revenue']:,.2f} in the prior equivalent period).",
        })

    products_dropdown = [dict(r) for r in conn.execute("SELECT id, name FROM products WHERE is_active = 1 ORDER BY name").fetchall()]
    categories_dropdown = [dict(r) for r in conn.execute("SELECT id, name FROM categories ORDER BY name").fetchall()]

    return {
        "filters": {
            "preset": preset,
            "start_date": start_date,
            "end_date": end_date,
            "period_label": period_label,
            "category_id": category_id,
            "product_id": product_id,
        },
        "products_dropdown": products_dropdown,
        "categories_dropdown": categories_dropdown,
        "kpis": kpis,
        "pending_orders": pending_orders,
        "status_distribution": status_distribution,
        "customer_mix": customer_mix,
        "daily_activity": daily_activity,
        "revenue_delta_pct": revenue_delta_pct,
        "completed_delta_pct": completed_delta_pct,
        "insights": insights,
        "top5_products": top5_products,
        "top_selling_products": top_selling_products,
        "max_selling_qty": max(
            [int(product["qty_sold"] or 0) for product in top_selling_products] or [0]
        ),
        "max_top5_rev": max([float(p["revenue"] or 0) for p in top5_products] or [0.0]),
        "category_sales": cat_sales,
        "category_total_revenue": category_total_revenue,
        "max_cat_rev": max([float(c["revenue"] or 0) for c in cat_sales] or [0.0]),
        "chart2_groups": chart2_groups,
        "max_m_sales": max_m_sales,
        "chart4_items": chart4_items,
        "max_m_units": max_m_units,
        "max_m_aov": max_m_aov,
        "monthly_has_data": monthly_has_data,
        "monthly_data": m_list,
        "orders": orders,
    }


def _xml_cell(value, is_number=False, style_id=None):
    style = f' ss:StyleID="{escape(style_id)}"' if style_id else ""
    if is_number and value is not None:
        return f'<Cell{style}><Data ss:Type="Number">{value}</Data></Cell>'
    return f'<Cell{style}><Data ss:Type="String">{escape(str("" if value is None else value))}</Data></Cell>'


def _xml_row(cells):
    return "<Row>" + "".join(cells) + "</Row>"


def build_excel_workbook_xml(report_data):
    """Build multi-sheet SpreadsheetML (.xls) Excel workbook reflecting active filters."""
    f = report_data["filters"]
    k = report_data["kpis"]
    generated_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    product_name = next(
        (p["name"] for p in report_data["products_dropdown"] if str(p["id"]) == f["product_id"]),
        "All Products",
    )
    category_name = next(
        (c["name"] for c in report_data["categories_dropdown"] if str(c["id"]) == f["category_id"]),
        "All Categories",
    )

    sum_rows = [
        _xml_row([_xml_cell("RML Construction Supply - Operational Reports Export")]),
        _xml_row([_xml_cell("Reporting Period"), _xml_cell(f["period_label"])]),
        _xml_row([_xml_cell("Generated At"), _xml_cell(generated_at)]),
        _xml_row([_xml_cell("Product Filter"), _xml_cell(product_name)]),
        _xml_row([_xml_cell("Category Filter"), _xml_cell(category_name)]),
        _xml_row([]),
        _xml_row([_xml_cell("KPI Metric"), _xml_cell("Value")]),
        _xml_row([_xml_cell("Total Orders"), _xml_cell(k["total_orders"], True)]),
        _xml_row([_xml_cell("Pending Orders"), _xml_cell(report_data["pending_orders"], True)]),
        _xml_row([_xml_cell("Total Revenue (PHP)"), _xml_cell(k["total_revenue"], True, "Currency")]),
        _xml_row([_xml_cell("Average Order Value (PHP)"), _xml_cell(k["avg_order_value"], True, "Currency")]),
        _xml_row([_xml_cell("New Customers"), _xml_cell(report_data["customer_mix"]["new"], True)]),
        _xml_row([_xml_cell("Returning Customers"), _xml_cell(report_data["customer_mix"]["repeat"], True)]),
        _xml_row([_xml_cell("Average Units per Transaction"), _xml_cell(k["avg_units_per_tx"], True)]),
        _xml_row([_xml_cell("Repeat Purchasing Customers (%)"), _xml_cell(k["retention_rate"] / 100, True, "Percent")]),
        _xml_row([_xml_cell("Repeat Customers"), _xml_cell(k["repeat_customers"], True)]),
        _xml_row([_xml_cell("Purchasing Customers"), _xml_cell(k["purchasing_customers"], True)]),
        _xml_row([_xml_cell("Total Completed Orders"), _xml_cell(k["completed_orders"], True)]),
        _xml_row([_xml_cell("Cancelled / Rejected Orders"), _xml_cell(k["cancelled_orders"], True)]),
        _xml_row([_xml_cell("Qualifying Units Sold"), _xml_cell(k["total_units_sold"], True)]),
        _xml_row([_xml_cell("COD Awaiting Collection (PHP)"), _xml_cell(k["cod_awaiting_collection"], True, "Currency")]),
        _xml_row([_xml_cell("Revenue Basis"), _xml_cell("Realized non-cancelled orders: verified/paid QR and paid COD; product/category filters use matching item subtotals.")]),
        _xml_row([_xml_cell("Retention Basis"), _xml_cell("Repeat customers with at least two non-cancelled orders divided by unique purchasing customers in the selected filters.")]),
    ]
    product_rows = [
        _xml_row([
            _xml_cell("Rank"), _xml_cell("Product"), _xml_cell("Category"),
            _xml_cell("Quantity Sold"), _xml_cell("Realized Revenue (PHP)"),
        ])
    ]
    for rank, product in enumerate(report_data["top5_products"], start=1):
        product_rows.append(_xml_row([
            _xml_cell(rank, True),
            _xml_cell(product["name"]),
            _xml_cell(product["category_name"] or "Uncategorized"),
            _xml_cell(product["qty_sold"], True),
            _xml_cell(round(float(product["revenue"] or 0), 2), True, "Currency"),
        ]))

    selling_rows = [
        _xml_row([
            _xml_cell("Rank"), _xml_cell("Product"), _xml_cell("Quantity Sold"),
            _xml_cell("Realized Revenue (PHP)"),
        ])
    ]
    for rank, product in enumerate(report_data["top_selling_products"], start=1):
        selling_rows.append(_xml_row([
            _xml_cell(rank, True),
            _xml_cell(product["name"]),
            _xml_cell(product["qty_sold"], True),
            _xml_cell(round(float(product["revenue"] or 0), 2), True, "Currency"),
        ]))

    category_rows = [
        _xml_row([
            _xml_cell("Category"), _xml_cell("Realized Item Revenue (PHP)"),
            _xml_cell("Contribution to Categorized Revenue"),
        ])
    ]
    for category in report_data["category_sales"]:
        category_rows.append(_xml_row([
            _xml_cell(category["name"]),
            _xml_cell(category["revenue"], True, "Currency"),
            _xml_cell(category["percentage"] / 100, True, "Percent"),
        ]))

    monthly_rows = [
        _xml_row([
            _xml_cell("Month"), _xml_cell("Realized Revenue (PHP)"),
            _xml_cell("Pending Value (PHP)"), _xml_cell("Cancelled / Rejected Value (PHP)"),
            _xml_cell("Failed / Refunded Value (PHP)"),
            _xml_cell("Units Ordered"), _xml_cell("Average Order Value (PHP)"),
            _xml_cell("Realized Orders"),
        ])
    ]
    for month in report_data["monthly_data"]:
        monthly_rows.append(_xml_row([
            _xml_cell(month["label"]),
            _xml_cell(month["realized"], True, "Currency"),
            _xml_cell(month["pending"], True, "Currency"),
            _xml_cell(month["cancelled"], True, "Currency"),
            _xml_cell(month["payment_issue"], True, "Currency"),
            _xml_cell(month["units"], True),
            _xml_cell(month["aov"], True, "Currency"),
            _xml_cell(month["realized_count"], True),
        ]))

    daily_rows = [
        _xml_row([
            _xml_cell("Date"), _xml_cell("Order Count"),
            _xml_cell("Realized Revenue (PHP)"),
        ])
    ]
    for point in report_data["daily_activity"]["points"]:
        daily_rows.append(_xml_row([
            _xml_cell(point["date"]),
            _xml_cell(point["order_count"], True),
            _xml_cell(point["revenue"], True, "Currency"),
        ]))

    status_rows = [
        _xml_row([
            _xml_cell("Status Group"), _xml_cell("Order Count"),
            _xml_cell("Share"), _xml_cell("Database Status Values"),
        ])
    ]
    for status in report_data["status_distribution"]:
        status_rows.append(_xml_row([
            _xml_cell(status["label"]),
            _xml_cell(status["count"], True),
            _xml_cell(status["percentage"] / 100, True, "Percent"),
            _xml_cell(status["raw_statuses"]),
        ]))

    customer_rows = [
        _xml_row([_xml_cell("Customer Group"), _xml_cell("Customers")]),
        _xml_row([_xml_cell("New"), _xml_cell(report_data["customer_mix"]["new"], True)]),
        _xml_row([_xml_cell("Returning"), _xml_cell(report_data["customer_mix"]["repeat"], True)]),
        _xml_row([_xml_cell("Retention Rate (%)"), _xml_cell(k["retention_rate"] / 100, True, "Percent")]),
        _xml_row([_xml_cell("Retention Basis"), _xml_cell("Customers with at least two non-cancelled orders in this selection divided by purchasing customers.")]),
    ]

    ord_rows = [
        _xml_row([_xml_cell("Order Code"), _xml_cell("Customer"), _xml_cell("Date Placed"), _xml_cell("Order Status"), _xml_cell("Payment Method"), _xml_cell("Payment Status"), _xml_cell("Total Amount (PHP)")])
    ]
    for o in report_data["orders"]:
        ord_rows.append(_xml_row([
            _xml_cell(o["order_code"]),
            _xml_cell(o["customer_name"] or o["recipient_name"]),
            _xml_cell(o["created_at"]),
            _xml_cell(o["order_status"]),
            _xml_cell((o["payment_method"] or "unselected").upper()),
            _xml_cell(o["payment_status"] or "unpaid"),
            _xml_cell(round(float(o["total_amount"] or 0), 2), True, "Currency"),
        ]))

    sheets = [
        ("Executive KPIs", sum_rows),
        ("Top Products", product_rows),
        ("Top Selling", selling_rows),
        ("Categories", category_rows),
        ("Order Status", status_rows),
        ("Daily Activity", daily_rows),
        ("Customer Insights", customer_rows),
        ("Monthly Sales", monthly_rows),
        ("Orders", ord_rows),
    ]
    ws_xml = [f'<Worksheet ss:Name="{escape(name)}"><Table>' + "".join(rows) + "</Table></Worksheet>" for name, rows in sheets]
    return (
        '<?xml version="1.0"?>'
        '<?mso-application progid="Excel.Sheet"?>'
        '<Workbook xmlns="urn:schemas-microsoft-com:office:spreadsheet" '
        'xmlns:ss="urn:schemas-microsoft-com:office:spreadsheet">'
        '<Styles>'
        '<Style ss:ID="Currency"><NumberFormat ss:Format="&quot;&#8369;&quot;#,##0.00"/></Style>'
        '<Style ss:ID="Percent"><NumberFormat ss:Format="0.0%"/></Style>'
        '</Styles>'
        + "".join(ws_xml)
        + "</Workbook>"
    )
