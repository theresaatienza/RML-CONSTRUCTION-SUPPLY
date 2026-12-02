from datetime import datetime, timedelta
import re
from xml.sax.saxutils import escape

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _clean_date(val):
    s = (val or "").strip()
    return s if _DATE_RE.match(s) else ""


def _parse_dt(ts_str):
    if not ts_str:
        return None
    raw = str(ts_str).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(raw[: len(fmt)], fmt)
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
    if product_id.isdigit():
        sql += " AND EXISTS (SELECT 1 FROM order_items oi_p WHERE oi_p.order_id = o.id AND oi_p.product_id = ?)"
        params.append(int(product_id))
    elif category_id.isdigit():
        sql += """
            AND EXISTS (
                SELECT 1 FROM order_items oi_f
                JOIN products p_f ON oi_f.product_id = p_f.id
                WHERE oi_f.order_id = o.id AND p_f.category_id = ?
            )
        """
        params.append(int(category_id))
    sql += " ORDER BY o.id DESC"
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def _is_realized_order(o):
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
    elif category_id.isdigit():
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
        "realized_orders": realized,
        "realized_ids": realized_ids,
        "total_revenue": total_revenue,
        "avg_order_value": avg_order_value,
        "avg_units_per_tx": avg_units_per_tx,
        "qualifying_units_sold": qualifying_units,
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


def build_operational_reports(conn, filters):
    """Build executive KPIs, Business Insights, and 2x2 Analytics Charts from live DB records."""
    preset, start_date, end_date, prev_start, prev_end, period_label = _resolve_reporting_dates(
        filters.get("preset"),
        filters.get("start_date"),
        filters.get("end_date"),
    )
    category_id = (filters.get("category_id") or "").strip()
    product_id = (filters.get("product_id") or "").strip()

    orders = _fetch_filtered_orders(conn, start_date, end_date, category_id, product_id)
    kpis = _summarize_period(conn, orders, category_id, product_id)

    prev_kpis = None
    if prev_start and prev_end:
        prev_orders = _fetch_filtered_orders(conn, prev_start, prev_end, category_id, product_id)
        prev_kpis = _summarize_period(conn, prev_orders, category_id, product_id)

    revenue_delta_pct = _pct_change(kpis["total_revenue"], prev_kpis["total_revenue"]) if prev_kpis else None
    completed_delta_pct = _pct_change(kpis["completed_orders"], prev_kpis["completed_orders"]) if prev_kpis else None

    # Chart 1: Top 5 Products by Revenue (Vertical Bar Chart)
    realized_ids = kpis["realized_ids"]
    cat_filter_sql = " AND p.category_id = ?" if category_id.isdigit() else ""
    prod_filter_sql = " AND oi.product_id = ?" if product_id.isdigit() else ""
    item_filter_args = []
    if product_id.isdigit():
        item_filter_args.append(int(product_id))
    elif category_id.isdigit():
        item_filter_args.append(int(category_id))

    top5_products = []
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
            ORDER BY revenue DESC, qty_sold DESC
            LIMIT 5
            """,
            list(realized_ids) + item_filter_args,
        ).fetchall()
        top5_products = [dict(r) for r in rows]

    max_top5_rev = max([float(p["revenue"] or 0) for p in top5_products] or [1.0]) or 1.0
    chart1_bars = []
    if top5_products:
        n1 = len(top5_products)
        slot_w = 420 / n1
        bar_w = min(46, slot_w * 0.55)
        for idx, p in enumerate(top5_products):
            rev = round(float(p["revenue"] or 0), 2)
            bh = max(4.0, round((rev / max_top5_rev) * 125.0, 1)) if rev > 0 else 0.0
            cx = round(55 + idx * slot_w + slot_w / 2, 1)
            chart1_bars.append({
                "name": p["name"],
                "short_name": (p["name"][:14] + "…") if len(p["name"]) > 15 else p["name"],
                "revenue": rev,
                "label": _format_php_short(rev),
                "x": round(cx - bar_w / 2, 1),
                "y": round(150 - bh, 1),
                "w": round(bar_w, 1),
                "h": bh,
                "cx": cx,
            })

    # Chart 3: Sales by Product Category (Vertical Bar Chart)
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

    # Show top 8 categories with revenue (or first 8 if all zero) so labels stay readable
    active_cats = [c for c in cat_sales if float(c["revenue"] or 0) > 0]
    display_cats = (active_cats or cat_sales)[:8]
    max_cat_rev = max([float(c["revenue"] or 0) for c in display_cats] or [1.0]) or 1.0
    chart3_bars = []
    if display_cats:
        n3 = len(display_cats)
        slot_w = 420 / n3
        bar_w = min(40, slot_w * 0.56)
        for idx, c in enumerate(display_cats):
            rev = round(float(c["revenue"] or 0), 2)
            bh = max(4.0, round((rev / max_cat_rev) * 125.0, 1)) if rev > 0 else 2.0
            cx = round(55 + idx * slot_w + slot_w / 2, 1)
            chart3_bars.append({
                "name": c["name"],
                "short_name": (c["name"][:11] + "…") if len(c["name"]) > 12 else c["name"],
                "revenue": rev,
                "label": _format_php_short(rev) if rev > 0 else "₱0",
                "x": round(cx - bar_w / 2, 1),
                "y": round(150 - bh, 1),
                "w": round(bar_w, 1),
                "h": bh,
                "cx": cx,
            })

    # Rolling Last 6 Months for Chart 2 (Realized vs Pending/Cancelled) and Chart 4 (Units Ordered + AOV)
    anchor_dt = datetime.strptime(end_date, "%Y-%m-%d").date() if end_date else datetime.now().date()
    six_months = _last_six_months(anchor_dt)
    six_start = f"{six_months[0][0]}-01"
    six_end = anchor_dt.strftime("%Y-%m-%d") if end_date else ""
    rolling_orders = _fetch_filtered_orders(conn, six_start, six_end, category_id, product_id)
    rolling_item_map = _compute_order_item_totals(conn, [o["id"] for o in rolling_orders], category_id, product_id)
    item_filtered = category_id.isdigit() or product_id.isdigit()

    monthly_buckets = {
        ym: {"ym": ym, "label": lbl, "realized": 0.0, "pending_cancelled": 0.0, "units": 0, "realized_count": 0, "aov": 0.0}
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
        val = rolling_item_map.get(o["id"], (0.0, 0))[0] if item_filtered else float(o["total_amount"] or 0)
        qty = rolling_item_map.get(o["id"], (0.0, 0))[1]
        if _is_realized_order(o):
            b["realized"] = round(b["realized"] + val, 2)
            b["realized_count"] += 1
        else:
            b["pending_cancelled"] = round(b["pending_cancelled"] + val, 2)
        if o["order_status"] not in ("cancelled", "rejected"):
            b["units"] += qty

    for b in monthly_buckets.values():
        b["aov"] = round(b["realized"] / b["realized_count"], 2) if b["realized_count"] else 0.0

    m_list = [monthly_buckets[ym] for ym, _ in six_months]
    max_m_sales = max([max(m["realized"], m["pending_cancelled"]) for m in m_list] or [1.0]) or 1.0
    chart2_groups = []
    slot_w2 = 420 / 6
    bw2 = 22.0
    for idx, m in enumerate(m_list):
        cx = round(55 + idx * slot_w2 + slot_w2 / 2, 1)
        h_real = max(3.0, round((m["realized"] / max_m_sales) * 125.0, 1)) if m["realized"] > 0 else 0.0
        h_pend = max(3.0, round((m["pending_cancelled"] / max_m_sales) * 125.0, 1)) if m["pending_cancelled"] > 0 else 0.0
        chart2_groups.append({
            "label": m["label"],
            "realized": m["realized"],
            "pending_cancelled": m["pending_cancelled"],
            "real_label": _format_php_short(m["realized"]) if m["realized"] > 0 else "",
            "pend_label": _format_php_short(m["pending_cancelled"]) if m["pending_cancelled"] > 0 else "",
            "x1": round(cx - bw2 - 2, 1),
            "y1": round(150 - h_real, 1),
            "h1": h_real,
            "x2": round(cx + 2, 1),
            "y2": round(150 - h_pend, 1),
            "h2": h_pend,
            "bw": bw2,
            "cx": cx,
        })

    max_m_units = max([m["units"] for m in m_list] or [1]) or 1
    max_m_aov = max([m["aov"] for m in m_list] or [1.0]) or 1.0
    chart4_items = []
    aov_points = []
    slot_w4 = 380 / 6
    bw4 = 26.0
    for idx, m in enumerate(m_list):
        cx = round(55 + idx * slot_w4 + slot_w4 / 2, 1)
        uh = max(3.0, round((m["units"] / max_m_units) * 120.0, 1)) if m["units"] > 0 else 0.0
        ay = round(145 - ((m["aov"] / max_m_aov) * 115.0), 1) if m["aov"] > 0 else 148.0
        chart4_items.append({
            "label": m["label"],
            "units": m["units"],
            "aov": m["aov"],
            "aov_label": _format_php_short(m["aov"]) if m["aov"] > 0 else "",
            "bx": round(cx - bw4 / 2, 1),
            "by": round(150 - uh, 1),
            "bw": bw4,
            "bh": uh,
            "cx": cx,
            "ay": ay,
        })
        aov_points.append(f"{cx},{ay}")
    chart4_polyline = " ".join(aov_points)

    # Highest-Demand Product (by quantity sold in non-cancelled orders in period)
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
    if top_cat and kpis["total_revenue"] > 0:
        cat_share = round((float(top_cat["revenue"]) / kpis["total_revenue"]) * 100, 1)
        insights.append({
            "title": "Top-Performing Category",
            "tone": "primary",
            "text": f"{top_cat['name']} generated the highest sales revenue at ₱{float(top_cat['revenue']):,.2f} ({cat_share}% of realized revenue).",
        })

    if highest_demand_product:
        insights.append({
            "title": "Highest-Demand Product",
            "tone": "teal",
            "text": f"{highest_demand_product['name']} recorded the highest volume with {highest_demand_product['qty_sold']} {highest_demand_product['unit']} ordered across {highest_demand_product['order_count']} order(s).",
        })

    if kpis["completed_orders"] > 0 and kpis["purchasing_customers"] > 0:
        insights.append({
            "title": "Repeat Customer Contribution",
            "tone": "emerald",
            "text": f"Repeat customers ({kpis['repeat_customers']} of {kpis['purchasing_customers']} buyers, {kpis['retention_rate']}% retention) contributed {kpis['repeat_share_pct']}% of completed orders ({kpis['repeat_completed_orders']} of {kpis['completed_orders']}).",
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
        "revenue_delta_pct": revenue_delta_pct,
        "completed_delta_pct": completed_delta_pct,
        "insights": insights,
        "chart1_bars": chart1_bars,
        "max_top5_rev": max_top5_rev,
        "chart2_groups": chart2_groups,
        "max_m_sales": max_m_sales,
        "chart3_bars": chart3_bars,
        "max_cat_rev": max_cat_rev,
        "chart4_items": chart4_items,
        "chart4_polyline": chart4_polyline,
        "max_m_units": max_m_units,
        "max_m_aov": max_m_aov,
        "orders": orders,
    }


def _xml_cell(value, is_number=False):
    if is_number and value is not None:
        return f'<Cell><Data ss:Type="Number">{value}</Data></Cell>'
    return f'<Cell><Data ss:Type="String">{escape(str("" if value is None else value))}</Data></Cell>'


def _xml_row(cells):
    return "<Row>" + "".join(cells) + "</Row>"


def build_excel_workbook_xml(report_data):
    """Build multi-sheet SpreadsheetML (.xls) Excel workbook reflecting active filters."""
    f = report_data["filters"]
    k = report_data["kpis"]
    generated_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    sum_rows = [
        _xml_row([_xml_cell("RML Construction Supply - Operational Reports Export")]),
        _xml_row([_xml_cell("Reporting Period"), _xml_cell(f["period_label"])]),
        _xml_row([_xml_cell("Generated At"), _xml_cell(generated_at)]),
        _xml_row([]),
        _xml_row([_xml_cell("KPI Metric"), _xml_cell("Value")]),
        _xml_row([_xml_cell("Total Revenue (PHP)"), _xml_cell(k["total_revenue"], True)]),
        _xml_row([_xml_cell("Average Order Value (PHP)"), _xml_cell(k["avg_order_value"], True)]),
        _xml_row([_xml_cell("Average Units per Transaction"), _xml_cell(k["avg_units_per_tx"], True)]),
        _xml_row([_xml_cell("Customer Retention Rate (%)"), _xml_cell(k["retention_rate"], True)]),
        _xml_row([_xml_cell("Total Completed Orders"), _xml_cell(k["completed_orders"], True)]),
        _xml_row([_xml_cell("Qualifying Units Sold"), _xml_cell(k["qualifying_units_sold"], True)]),
        _xml_row([_xml_cell("COD Awaiting Collection (PHP)"), _xml_cell(k["cod_awaiting_collection"], True)]),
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
            _xml_cell(round(float(o["total_amount"] or 0), 2), True),
        ]))

    sheets = [("Executive KPIs", sum_rows), ("Orders", ord_rows)]
    ws_xml = [f'<Worksheet ss:Name="{escape(name)}"><Table>' + "".join(rows) + "</Table></Worksheet>" for name, rows in sheets]
    return (
        '<?xml version="1.0"?>'
        '<?mso-application progid="Excel.Sheet"?>'
        '<Workbook xmlns="urn:schemas-microsoft-com:office:spreadsheet" '
        'xmlns:ss="urn:schemas-microsoft-com:office:spreadsheet">'
        + "".join(ws_xml)
        + "</Workbook>"
    )
