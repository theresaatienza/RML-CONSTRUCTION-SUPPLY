import os
import re
import sqlite3
from werkzeug.security import generate_password_hash
from config import Config

try:
    import psycopg2
    import psycopg2.pool
    HAS_PSYCOPG2 = True
    DB_INTEGRITY_ERRORS = (sqlite3.IntegrityError, psycopg2.IntegrityError)
except ImportError:
    psycopg2 = None
    HAS_PSYCOPG2 = False
    DB_INTEGRITY_ERRORS = (sqlite3.IntegrityError,)

DB_PATH = Config.DATABASE_PATH
_PG_POOL = None
_PG_FALLBACK_SQLITE = False


def _get_database_url():
    return (os.environ.get("DATABASE_URL") or getattr(Config, "DATABASE_URL", "") or "").strip()


def _is_postgres():
    if _PG_FALLBACK_SQLITE and not getattr(Config, "IS_PRODUCTION", False):
        return False
    url = _get_database_url()
    return url.startswith("postgres://") or url.startswith("postgresql://")


class PgRow:
    """Hybrid row supporting both key lookup (row['col']) and positional indexing (row[0])."""

    def __init__(self, columns, values):
        self._columns = list(columns)
        self._values = tuple(values)
        self._map = {col: idx for idx, col in enumerate(self._columns)}

    def __getitem__(self, key):
        if isinstance(key, (int, slice)):
            return self._values[key]
        return self._values[self._map[key]]

    def get(self, key, default=None):
        idx = self._map.get(key)
        return self._values[idx] if idx is not None else default

    def keys(self):
        return self._columns

    def __iter__(self):
        return iter(self._values)

    def __len__(self):
        return len(self._values)

    def __contains__(self, key):
        return key in self._map

    def __repr__(self):
        return repr(dict(zip(self._columns, self._values)))


def _replace_qmarks_outside_quotes(sql):
    """Replace SQLite '?' parameter placeholders with PostgreSQL '%s' outside single-quoted literals."""
    out = []
    in_single = False
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if ch == "'":
            out.append(ch)
            if in_single and i + 1 < n and sql[i + 1] == "'":
                out.append("'")
                i += 2
                continue
            in_single = not in_single
        elif ch == "?" and not in_single:
            out.append("%s")
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def _replace_two_arg_max(sql):
    """Convert SQLite 2-arg scalar MAX(a, b) to PostgreSQL GREATEST(a, b), leaving 1-arg aggregate MAX(x) intact."""
    out = []
    i = 0
    n = len(sql)
    pattern = re.compile(r"\bMAX\s*\(", re.IGNORECASE)
    while i < n:
        m = pattern.search(sql, i)
        if not m:
            out.append(sql[i:])
            break
        out.append(sql[i:m.start()])
        # Scan balanced parentheses starting after '('
        j = m.end()
        depth = 1
        in_single = False
        has_top_level_comma = False
        while j < n and depth > 0:
            ch = sql[j]
            if ch == "'":
                if in_single and j + 1 < n and sql[j + 1] == "'":
                    j += 2
                    continue
                in_single = not in_single
            elif not in_single:
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                elif ch == "," and depth == 1:
                    has_top_level_comma = True
            j += 1
        inner = sql[m.end():j - 1] if depth == 0 else sql[m.end():j]
        if has_top_level_comma:
            out.append(f"GREATEST({_replace_two_arg_max(inner)})")
        else:
            out.append(f"MAX({_replace_two_arg_max(inner)})")
        i = j
    return "".join(out)


def _translate_sql_to_pg(sql):
    """Translate SQLite SQL dialects into PostgreSQL-compatible SQL."""
    s = sql.strip()
    if not s:
        return s

    # Replace SQLite datetime('now', 'localtime') with Manila local timestamp string
    s = re.sub(
        r"datetime\s*\(\s*'now'\s*,\s*'localtime'\s*\)",
        "to_char(CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Manila', 'YYYY-MM-DD HH24:MI:SS')",
        s,
        flags=re.IGNORECASE,
    )
    s = re.sub(
        r"INTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT",
        "SERIAL PRIMARY KEY",
        s,
        flags=re.IGNORECASE,
    )
    s = re.sub(r"\bREAL\b", "DOUBLE PRECISION", s, flags=re.IGNORECASE)

    # Convert SQLite 2-arg scalar MAX(a, b) -> GREATEST(a, b)
    s = _replace_two_arg_max(s)

    # Convert SQLite date(expr) -> SUBSTRING(CAST(expr AS TEXT) FROM 1 FOR 10)
    s = re.sub(
        r"\bdate\s*\(\s*([^()]+?)\s*\)",
        r"SUBSTRING(CAST(\1 AS TEXT) FROM 1 FOR 10)",
        s,
        flags=re.IGNORECASE,
    )

    # Convert INSERT OR IGNORE INTO ... -> INSERT INTO ... ON CONFLICT DO NOTHING
    if re.match(r"^\s*INSERT\s+OR\s+IGNORE\s+INTO\b", s, flags=re.IGNORECASE):
        s = re.sub(r"^\s*INSERT\s+OR\s+IGNORE\s+INTO\b", "INSERT INTO", s, flags=re.IGNORECASE)
        if "ON CONFLICT" not in s.upper():
            s = s.rstrip(";") + " ON CONFLICT DO NOTHING"

    s = _replace_qmarks_outside_quotes(s)
    return s


def _split_sql_statements(script):
    """Split a multi-statement SQL script into individual statements outside quotes."""
    stmts = []
    buf = []
    in_single = False
    i = 0
    n = len(script)
    while i < n:
        ch = script[i]
        if ch == "'":
            buf.append(ch)
            if in_single and i + 1 < n and script[i + 1] == "'":
                buf.append("'")
                i += 2
                continue
            in_single = not in_single
        elif ch == ";" and not in_single:
            stmt = "".join(buf).strip()
            if stmt:
                stmts.append(stmt)
            buf = []
        else:
            buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        stmts.append(tail)
    return stmts


class PgCursor:
    """SQLite-compatible cursor wrapper over psycopg2 cursor."""

    def __init__(self, raw_cursor):
        self._cur = raw_cursor
        self.lastrowid = None

    def execute(self, sql, params=None):
        pg_sql = _translate_sql_to_pg(sql)
        if not pg_sql or pg_sql.upper().startswith("PRAGMA"):
            return self

        # Auto-capture inserted id for INSERT statements without RETURNING
        is_insert = bool(re.match(r"^\s*INSERT\b", pg_sql, flags=re.IGNORECASE))
        has_returning = bool(re.search(r"\bRETURNING\b", pg_sql, flags=re.IGNORECASE))
        has_on_conflict = bool(re.search(r"\bON\s+CONFLICT\b", pg_sql, flags=re.IGNORECASE))
        skip_returning = bool(re.search(r"^\s*INSERT\s+INTO\s+delivery_settings\b", pg_sql, flags=re.IGNORECASE))

        if is_insert and not has_returning and not has_on_conflict and not skip_returning:
            pg_sql = pg_sql.rstrip(";") + " RETURNING id"
            if params:
                pg_sql = re.sub(r"%(?!s)", "%%", pg_sql)
                self._cur.execute(pg_sql, params)
            else:
                self._cur.execute(pg_sql)
            row = self._cur.fetchone()
            self.lastrowid = row[0] if row else None
            return self

        if params:
            pg_sql = re.sub(r"%(?!s)", "%%", pg_sql)
            self._cur.execute(pg_sql, params)
        else:
            self._cur.execute(pg_sql)
        self.lastrowid = None
        return self

    def executemany(self, sql, seq_of_params):
        pg_sql = _translate_sql_to_pg(sql)
        self._cur.executemany(pg_sql, seq_of_params)
        return self

    def executescript(self, script):
        for stmt in _split_sql_statements(script):
            clean = "\n".join(line for line in stmt.splitlines() if not line.strip().startswith("--")).strip()
            if not clean or clean.upper().startswith("PRAGMA"):
                continue
            self.execute(clean)
        return self

    def fetchone(self):
        row = self._cur.fetchone()
        if row is None:
            return None
        cols = [d[0] for d in self._cur.description]
        return PgRow(cols, row)

    def fetchall(self):
        rows = self._cur.fetchall()
        if not rows:
            return []
        cols = [d[0] for d in self._cur.description]
        return [PgRow(cols, r) for r in rows]

    @property
    def rowcount(self):
        return self._cur.rowcount

    def close(self):
        self._cur.close()


class PgConnection:
    """SQLite-compatible connection wrapper over a pooled psycopg2 connection."""

    def __init__(self, pool_obj, raw_conn):
        self._pool = pool_obj
        self._conn = raw_conn
        self._closed = False

    def cursor(self):
        return PgCursor(self._conn.cursor())

    def execute(self, sql, params=None):
        cur = self.cursor()
        cur.execute(sql, params)
        return cur

    def executescript(self, script):
        cur = self.cursor()
        cur.executescript(script)
        return cur

    def executemany(self, sql, seq_of_params):
        cur = self.cursor()
        cur.executemany(sql, seq_of_params)
        return cur

    def commit(self):
        self._conn.commit()

    def rollback(self):
        self._conn.rollback()

    def close(self):
        if not self._closed:
            self._closed = True
            try:
                self._conn.rollback()
            except Exception:
                pass
            self._pool.putconn(self._conn)


def _get_pg_pool():
    global _PG_POOL
    if _PG_POOL is None:
        if not HAS_PSYCOPG2:
            raise RuntimeError("psycopg2-binary is required for PostgreSQL/Supabase connections.")
        db_url = _get_database_url()
        if "sslmode=" not in db_url:
            sep = "&" if "?" in db_url else "?"
            db_url = f"{db_url}{sep}sslmode=require"
        _PG_POOL = psycopg2.pool.ThreadedConnectionPool(1, 15, dsn=db_url)
    return _PG_POOL


def get_db():
    """Return a database connection (Supabase PostgreSQL when DATABASE_URL is set, else SQLite3)."""
    global _PG_FALLBACK_SQLITE
    if getattr(Config, "IS_TESTING", False) and _is_postgres():
        raise RuntimeError("Test mode refuses remote PostgreSQL connections.")
    if _is_postgres():
        try:
            pool_obj = _get_pg_pool()
            raw_conn = pool_obj.getconn()
            if getattr(raw_conn, "closed", 0):
                try:
                    pool_obj.putconn(raw_conn, close=True)
                except Exception:
                    pass
                raw_conn = pool_obj.getconn()
            return PgConnection(pool_obj, raw_conn)
        except Exception as exc:
            if not getattr(Config, "IS_PRODUCTION", False) and HAS_PSYCOPG2 and isinstance(exc, psycopg2.OperationalError):
                _PG_FALLBACK_SQLITE = True
                os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
            else:
                raise

    conn = sqlite3.connect(DB_PATH, timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA busy_timeout = 15000;")
    return conn


CATALOG_PRODUCTS = []


def seed_catalog(cur):
    """Seed official product catalog and variations extracted from rml.docx."""
    from app.models.catalog_data import OFFICIAL_CATALOG

    new_categories = [
        ("Paints & Thinners", "Paints, thinners, varnishes, and wood preservatives"),
        ("Lighting & Fixtures", "LED bulbs, fluorescent tubes, fixtures, and enclosures"),
        ("Adhesives & Sealants", "Contact cement, silicones, gap fillers, and pipe cements"),
        ("Tapes, Wires & Fasteners", "Electrical tapes, masking tapes, tie wire, and teflon"),
        ("Cement & Aggregates", "Cement, sand, gravel, and bulk filling aggregates"),
        ("Boards & Lumber", "Plywood, shena boards, and framing sheets"),
        ("Steel & Rebar", "Deformed steel bars, plain sheets, yero, and welding rods"),
        ("Plumbing & Fittings", "Neltex PVC pipes, bio pipes, elbows, tees, wyes, cleanouts, and fittings"),
        ("Tools, Hardware & Safety", "Hinges, brushes, blades, safety helmets, gloves, and bibcock faucets"),
    ]
    for cat_name, cat_desc in new_categories:
        cur.execute("INSERT OR IGNORE INTO categories (name, description) VALUES (?, ?)", (cat_name, cat_desc))

    cat_map = {row[1]: row[0] for row in cur.execute("SELECT id, name FROM categories").fetchall()}

    # Mark legacy products not in official catalog as inactive (preserving existing order references)
    cur.execute("UPDATE products SET is_active = 0")

    for p_data in OFFICIAL_CATALOG:
        cid = cat_map.get(p_data["category"])
        if not cid:
            continue
        p_name = p_data["name"].strip()
        p_desc = p_data["description"].strip()
        p_unit = p_data["unit"].strip()
        p_img = p_data.get("image_url", "")

        variations = p_data.get("variations", [])
        if variations:
            base_price = min(v["price"] for v in variations)
            total_stock = sum(50 for _ in variations)
        else:
            base_price = p_data["price"]
            total_stock = 50

        existing = cur.execute("SELECT id FROM products WHERE LOWER(name) = LOWER(?)", (p_name,)).fetchone()
        if existing:
            pid = existing[0]
            cur.execute("""
                UPDATE products
                SET category_id = ?, description = ?, unit = ?, price = ?,
                    image_url = ?, is_active = 1, stock_quantity = MAX(stock_quantity, ?)
                WHERE id = ?
            """, (cid, p_desc, p_unit, base_price, p_img, total_stock, pid))
        else:
            cur.execute("""
                INSERT INTO products (category_id, name, description, unit, price, stock_quantity, low_stock_threshold, image_url, is_active)
                VALUES (?, ?, ?, ?, ?, ?, 20, ?, 1)
            """, (cid, p_name, p_desc, p_unit, base_price, total_stock, p_img))
            pid = cur.lastrowid

        for v in variations:
            v_name = v["name"].strip()
            v_price = float(v["price"])
            v_unit = v.get("unit", p_unit).strip()
            v_img = v.get("image_url")

            v_exist = cur.execute(
                "SELECT id FROM product_variations WHERE product_id = ? AND LOWER(variation_name) = LOWER(?)",
                (pid, v_name)
            ).fetchone()
            if v_exist:
                cur.execute("""
                    UPDATE product_variations
                    SET price = ?, unit = ?, image_url = COALESCE(?, image_url), is_available = 1
                    WHERE id = ?
                """, (v_price, v_unit, v_img, v_exist[0]))
            else:
                cur.execute("""
                    INSERT INTO product_variations (product_id, variation_name, price, unit, stock_quantity, image_url, is_available)
                    VALUES (?, ?, ?, ?, 50, ?, 1)
                """, (pid, v_name, v_price, v_unit, v_img))


def init_db(seed_demo=None):
    """Create tables if they do not exist, run migrations, and optionally seed demo data."""
    if seed_demo is None:
        env_mode = (os.environ.get("FLASK_ENV") or os.environ.get("APP_ENV") or "development").strip().lower()
        seed_demo = env_mode != "production"
    conn = get_db()
    cur = conn.cursor()

    cur.executescript(
        """
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            staff_id TEXT UNIQUE,
            name TEXT NOT NULL,
            email TEXT UNIQUE NOT NULL,
            phone TEXT,
            address TEXT,
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL CHECK(role IN ('admin', 'customer', 'driver', 'staff')),
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
        );

        CREATE TABLE IF NOT EXISTS categories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            description TEXT
        );

        CREATE TABLE IF NOT EXISTS products (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            category_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            description TEXT,
            unit TEXT NOT NULL,
            price REAL NOT NULL,
            stock_quantity INTEGER NOT NULL DEFAULT 0,
            low_stock_threshold INTEGER NOT NULL DEFAULT 20,
            image_url TEXT,
            FOREIGN KEY (category_id) REFERENCES categories(id)
        );

        CREATE TABLE IF NOT EXISTS product_variations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            product_id INTEGER NOT NULL,
            variation_name TEXT NOT NULL,
            price REAL NOT NULL,
            unit TEXT,
            stock_quantity INTEGER NOT NULL DEFAULT 50,
            image_url TEXT,
            is_available INTEGER NOT NULL DEFAULT 1,
            created_at TEXT DEFAULT (datetime('now', 'localtime')),
            FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS inventory_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            product_id INTEGER NOT NULL,
            movement_type TEXT NOT NULL CHECK(movement_type IN ('stock_in', 'stock_out', 'adjustment')),
            quantity INTEGER NOT NULL,
            remarks TEXT,
            created_by INTEGER,
            created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
            FOREIGN KEY (product_id) REFERENCES products(id),
            FOREIGN KEY (created_by) REFERENCES users(id)
        );

        CREATE TABLE IF NOT EXISTS trucks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            truck_code TEXT NOT NULL UNIQUE,
            plate_number TEXT NOT NULL UNIQUE,
            capacity TEXT,
            status TEXT NOT NULL DEFAULT 'available' CHECK(status IN ('available', 'in_transit', 'maintenance'))
        );

        CREATE TABLE IF NOT EXISTS orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_code TEXT NOT NULL UNIQUE,
            customer_id INTEGER NOT NULL,
            recipient_name TEXT NOT NULL,
            phone TEXT NOT NULL,
            delivery_address TEXT NOT NULL,
            preferred_date TEXT,
            delivery_slot TEXT,
            special_instructions TEXT,
            subtotal REAL NOT NULL DEFAULT 0,
            delivery_fee REAL NOT NULL DEFAULT 1500,
            vat_amount REAL NOT NULL DEFAULT 0,
            total_amount REAL NOT NULL DEFAULT 0,
            order_status TEXT NOT NULL DEFAULT 'pending_scheduling'
                CHECK(order_status IN ('pending', 'pending_review', 'pending_scheduling', 'for_scheduling', 'awaiting_confirmation', 'schedule_confirmed', 'pending_payment', 'pending_payment_verification', 'payment_verified', 'ready_for_dispatch', 'scheduled', 'payment_pending', 'out_for_delivery', 'delivered', 'cancelled', 'approved', 'rejected', 'payment_rejected', 'preparing', 'in_transit')),
            assigned_date TEXT,
            assigned_time_slot TEXT,
            schedule_confirmed_at TEXT,
            schedule_status TEXT NOT NULL DEFAULT 'unassigned',
            rejection_reason TEXT,
            approval_notes TEXT,
            authorized_by INTEGER,
            authorized_at TEXT,
            created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
            FOREIGN KEY (customer_id) REFERENCES users(id),
            FOREIGN KEY (authorized_by) REFERENCES users(id)
        );

        CREATE TABLE IF NOT EXISTS order_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id INTEGER NOT NULL,
            product_id INTEGER NOT NULL,
            quantity INTEGER NOT NULL,
            unit_price REAL NOT NULL,
            subtotal REAL NOT NULL,
            FOREIGN KEY (order_id) REFERENCES orders(id) ON DELETE CASCADE,
            FOREIGN KEY (product_id) REFERENCES products(id)
        );

        CREATE TABLE IF NOT EXISTS payments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id INTEGER NOT NULL UNIQUE,
            method TEXT NOT NULL CHECK(method IN ('cash', 'qr')),
            reference_number TEXT,
            receipt_note TEXT,
            payer_name TEXT,
            bank_used TEXT,
            proof_file TEXT,
            amount REAL NOT NULL,
            payment_status TEXT NOT NULL DEFAULT 'pending'
                CHECK(payment_status IN ('pending', 'pending_verification', 'verified', 'rejected', 'payment_due', 'unpaid', 'paid', 'refunded', 'failed')),
            paid_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
            verified_by INTEGER,
            verified_at TEXT,
            rejection_reason TEXT,
            collected_by INTEGER,
            collected_at TEXT,
            FOREIGN KEY (order_id) REFERENCES orders(id) ON DELETE CASCADE,
            FOREIGN KEY (verified_by) REFERENCES users(id),
            FOREIGN KEY (collected_by) REFERENCES users(id)
        );

        CREATE TABLE IF NOT EXISTS deliveries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            delivery_code TEXT NOT NULL UNIQUE,
            order_id INTEGER NOT NULL UNIQUE,
            driver_id INTEGER,
            truck_id INTEGER,
            delivery_window TEXT,
            delivery_status TEXT NOT NULL DEFAULT 'queued'
                CHECK(delivery_status IN ('pending_schedule', 'queued', 'assigned', 'proposed', 'reserved', 'confirmed', 'authorized', 'ready_for_dispatch', 'loading', 'en_route', 'delivered', 'cancelled')),
            current_lat REAL DEFAULT 13.9411,
            current_lng REAL DEFAULT 121.1631,
            last_gps_update TEXT,
            recipient_received_by TEXT,
            recipient_role TEXT,
            delivery_notes TEXT,
            quantity_received TEXT,
            completion_time TEXT,
            recipient_acknowledged INTEGER DEFAULT 0,
            proof_file TEXT,
            delivered_at TEXT,
            authorized_by INTEGER,
            authorized_at TEXT,
            FOREIGN KEY (order_id) REFERENCES orders(id) ON DELETE CASCADE,
            FOREIGN KEY (driver_id) REFERENCES users(id),
            FOREIGN KEY (truck_id) REFERENCES trucks(id),
            FOREIGN KEY (authorized_by) REFERENCES users(id)
        );
        """
    )

    # Migrations for existing tables if columns are missing
    table_migrations = [
        ("users", "reset_token", "TEXT"),
        ("users", "reset_token_expires_at", "TEXT"),
        ("users", "failed_login_attempts", "INTEGER DEFAULT 0"),
        ("users", "locked_until", "TEXT"),
        ("users", "is_verified", "INTEGER DEFAULT 1"),
        ("users", "verification_token", "TEXT"),
        ("users", "google_id", "TEXT"),
        ("users", "avatar_url", "TEXT"),
        ("users", "auth_provider", "TEXT DEFAULT 'local'"),
        ("products", "is_active", "INTEGER NOT NULL DEFAULT 1"),
        ("product_variations", "image_url", "TEXT"),
        ("order_items", "variation_id", "INTEGER"),
        ("order_items", "variation_name", "TEXT"),
        ("orders", "approval_notes", "TEXT"),
        ("orders", "assigned_date", "TEXT"),
        ("orders", "assigned_time_slot", "TEXT"),
        ("orders", "schedule_confirmed_at", "TEXT"),
        ("orders", "schedule_status", "TEXT DEFAULT 'unassigned'"),
        ("orders", "authorized_by", "INTEGER"),
        ("orders", "authorized_at", "TEXT"),
        ("orders", "reservation_expires_at", "TEXT"),
        ("payments", "payer_name", "TEXT"),
        ("payments", "bank_used", "TEXT"),
        ("payments", "proof_file", "TEXT"),
        ("payments", "verified_by", "INTEGER"),
        ("payments", "verified_at", "TEXT"),
        ("payments", "rejection_reason", "TEXT"),
        ("payments", "collected_by", "INTEGER"),
        ("payments", "collected_at", "TEXT"),
        ("deliveries", "quantity_received", "TEXT"),
        ("deliveries", "completion_time", "TEXT"),
        ("deliveries", "recipient_acknowledged", "INTEGER DEFAULT 0"),
        ("deliveries", "proof_file", "TEXT"),
        ("deliveries", "authorized_by", "INTEGER"),
        ("deliveries", "authorized_at", "TEXT"),
        ("orders", "dest_lat", "REAL"),
        ("orders", "dest_lng", "REAL"),
        ("deliveries", "dest_lat", "REAL"),
        ("deliveries", "dest_lng", "REAL"),
        ("deliveries", "estimated_distance_km", "REAL"),
        ("deliveries", "estimated_duration_min", "INTEGER"),
        ("deliveries", "tracking_active", "INTEGER DEFAULT 0"),
        ("users", "face_descriptor", "TEXT"),
        ("users", "face_enrolled_at", "TEXT"),
        ("users", "id_type", "TEXT"),
        ("users", "id_number", "TEXT"),
        ("users", "id_ocr_name", "TEXT"),
        ("users", "id_ocr_text", "TEXT"),
        ("users", "id_verified", "INTEGER DEFAULT 0"),
        ("users", "id_verified_at", "TEXT"),
        ("users", "birthdate", "TEXT"),
        ("users", "gender", "TEXT"),
        ("users", "first_name", "TEXT"),
        ("users", "middle_name", "TEXT"),
        ("users", "last_name", "TEXT"),
        ("orders", "stock_deducted", "INTEGER NOT NULL DEFAULT 0"),
        ("orders", "stock_restored", "INTEGER NOT NULL DEFAULT 0"),
        ("products", "weight_kg", "REAL NOT NULL DEFAULT 1.0"),
        ("products", "length_cm", "REAL NOT NULL DEFAULT 25.0"),
        ("products", "width_cm", "REAL NOT NULL DEFAULT 20.0"),
        ("products", "height_cm", "REAL NOT NULL DEFAULT 15.0"),
        ("products", "requires_truck", "INTEGER NOT NULL DEFAULT 0"),
        ("product_variations", "weight_kg", "REAL"),
        ("trucks", "vehicle_category", "TEXT NOT NULL DEFAULT 'heavy_truck'"),
        ("trucks", "vehicle_name", "TEXT DEFAULT ''"),
        ("trucks", "max_weight_kg", "REAL NOT NULL DEFAULT 4000.0"),
        ("trucks", "max_length_cm", "REAL NOT NULL DEFAULT 450.0"),
        ("trucks", "max_width_cm", "REAL NOT NULL DEFAULT 200.0"),
        ("trucks", "max_height_cm", "REAL NOT NULL DEFAULT 180.0"),
        ("trucks", "max_volume_cm3", "REAL NOT NULL DEFAULT 16200000.0"),
        ("orders", "vehicle_category", "TEXT"),
        ("orders", "delivery_distance_km", "REAL"),
        ("orders", "total_weight_kg", "REAL DEFAULT 0.0"),
        ("deliveries", "vehicle_category", "TEXT"),
    ]
    for tbl, col, col_def in table_migrations:
        try:
            if _is_postgres():
                cols = [
                    r[0]
                    for r in cur.execute(
                        "SELECT column_name FROM information_schema.columns WHERE table_schema = 'public' AND table_name = ?",
                        (tbl,),
                    ).fetchall()
                ]
            else:
                cols = [r[1] for r in cur.execute(f"PRAGMA table_info({tbl})").fetchall()]
            if col not in cols:
                pg_col_def = _translate_sql_to_pg(col_def) if _is_postgres() else col_def
                cur.execute(f"ALTER TABLE {tbl} ADD COLUMN {col} {pg_col_def}")
        except Exception:
            if _is_postgres():
                conn.rollback()

    # Ensure delivery_availability table exists
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS delivery_availability (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            delivery_date TEXT NOT NULL,
            time_slot TEXT NOT NULL,
            max_capacity INTEGER NOT NULL DEFAULT 3,
            is_available INTEGER NOT NULL DEFAULT 1,
            notes TEXT,
            created_at TEXT DEFAULT (datetime('now', 'localtime')),
            UNIQUE(delivery_date, time_slot)
        );
        """
    )

    # Ensure delivery_settings table exists
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS delivery_settings (
            setting_key TEXT PRIMARY KEY,
            setting_value TEXT NOT NULL
        );
        """
    )

    # Ensure notifications table exists
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS notifications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            order_id INTEGER,
            title TEXT NOT NULL,
            message TEXT NOT NULL,
            notification_type TEXT NOT NULL DEFAULT 'general',
            is_read INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
            FOREIGN KEY (order_id) REFERENCES orders(id) ON DELETE SET NULL
        );
        """
    )

    # Ensure cart_items table exists
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS cart_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            product_id INTEGER NOT NULL,
            variation_id INTEGER,
            quantity INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
            updated_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
            FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE CASCADE,
            FOREIGN KEY (variation_id) REFERENCES product_variations(id) ON DELETE CASCADE
        );
        """
    )
    cur.execute("CREATE INDEX IF NOT EXISTS idx_cart_items_user ON cart_items(user_id);")

    # Ensure access_logs table exists for access & role management audit
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS access_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            action TEXT NOT NULL,
            affected_user_id INTEGER,
            affected_user_name TEXT,
            affected_user_email TEXT,
            affected_user_role TEXT,
            performed_by INTEGER,
            performed_by_name TEXT,
            details TEXT,
            ip_address TEXT,
            created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
            FOREIGN KEY (affected_user_id) REFERENCES users(id) ON DELETE SET NULL,
            FOREIGN KEY (performed_by) REFERENCES users(id) ON DELETE SET NULL
        );
        """
    )
    cur.execute("CREATE INDEX IF NOT EXISTS idx_access_logs_created ON access_logs(created_at);")

    # Ensure delivery_locations tracking history table exists
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS delivery_locations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            delivery_id INTEGER NOT NULL,
            driver_id INTEGER NOT NULL,
            latitude REAL NOT NULL,
            longitude REAL NOT NULL,
            accuracy REAL,
            recorded_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
            FOREIGN KEY (delivery_id) REFERENCES deliveries(id) ON DELETE CASCADE,
            FOREIGN KEY (driver_id) REFERENCES users(id) ON DELETE CASCADE
        );
        """
    )
    cur.execute("CREATE INDEX IF NOT EXISTS idx_deliv_loc_deliv ON delivery_locations(delivery_id);")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_deliv_loc_driver ON delivery_locations(driver_id);")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_deliv_loc_recorded ON delivery_locations(recorded_at);")

    # Preserve payment submission & verification attempt history
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS payment_attempts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id INTEGER NOT NULL,
            method TEXT NOT NULL CHECK(method IN ('cash', 'qr')),
            reference_number TEXT,
            payer_name TEXT,
            bank_used TEXT,
            receipt_note TEXT,
            amount REAL NOT NULL,
            attempt_status TEXT NOT NULL DEFAULT 'submitted',
            rejection_reason TEXT,
            reviewed_by INTEGER,
            reviewed_at TEXT,
            created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
            FOREIGN KEY (order_id) REFERENCES orders(id) ON DELETE CASCADE,
            FOREIGN KEY (reviewed_by) REFERENCES users(id) ON DELETE SET NULL
        );
        """
    )
    cur.execute("CREATE INDEX IF NOT EXISTS idx_payment_attempts_order ON payment_attempts(order_id);")

    # Seed default delivery settings
    cur.executemany(
        "INSERT OR IGNORE INTO delivery_settings (setting_key, setting_value) VALUES (?, ?)",
        [
            ("reservation_timeout_hours", "24"),
            ("payment_timeout_hours", "48"),
            ("default_slot_capacity", "3"),
            ("lead_time_days", "1"),
            ("horizon_days", "14"),
        ],
    )

    # Seed delivery availability for next 14 days if table is empty
    avail_count = cur.execute("SELECT COUNT(*) FROM delivery_availability").fetchone()[0]
    if avail_count == 0:
        from datetime import datetime as dt, timedelta
        today_d = dt.now().date()
        std_slots = ["Morning (08:00 - 12:00)", "Afternoon (13:00 - 17:00)"]
        for i in range(1, 15):
            day_target = today_d + timedelta(days=i)
            day_str = day_target.strftime("%Y-%m-%d")
            # Sunday closed by default
            is_avail = 0 if day_target.weekday() == 6 else 1
            day_note = "Sunday - Closed" if day_target.weekday() == 6 else None
            for s_name in std_slots:
                cur.execute(
                    """
                    INSERT OR IGNORE INTO delivery_availability (delivery_date, time_slot, max_capacity, is_available, notes)
                    VALUES (?, ?, 3, ?, ?)
                    """,
                    (day_str, s_name, is_avail, day_note),
                )

    # Ensure PostgreSQL CHECK constraints on orders, payments, and deliveries include all workflow statuses (one-time)
    if _is_postgres():
        pg_c_flag = cur.execute(
            "SELECT setting_value FROM delivery_settings WHERE setting_key = 'pg_constraints_v1'"
        ).fetchone()
        if not pg_c_flag:
            pg_constraints = [
                (
                    "orders",
                    "orders_order_status_check",
                    "CHECK(order_status IN ('pending', 'pending_review', 'pending_scheduling', 'for_scheduling', 'awaiting_confirmation', 'schedule_confirmed', 'pending_payment', 'pending_payment_verification', 'payment_verified', 'ready_for_dispatch', 'scheduled', 'payment_pending', 'out_for_delivery', 'delivered', 'cancelled', 'approved', 'rejected', 'payment_rejected', 'preparing', 'in_transit'))",
                ),
                (
                    "payments",
                    "payments_payment_status_check",
                    "CHECK(payment_status IN ('pending', 'pending_verification', 'verified', 'rejected', 'payment_due', 'unpaid', 'paid', 'refunded', 'failed'))",
                ),
                (
                    "deliveries",
                    "deliveries_delivery_status_check",
                    "CHECK(delivery_status IN ('pending_schedule', 'queued', 'assigned', 'proposed', 'reserved', 'confirmed', 'authorized', 'ready_for_dispatch', 'loading', 'en_route', 'delivered', 'cancelled'))",
                ),
            ]
            for tbl, cname, cdef in pg_constraints:
                cur.execute(f"ALTER TABLE {tbl} DROP CONSTRAINT IF EXISTS {cname}")
                cur.execute(f"ALTER TABLE {tbl} ADD CONSTRAINT {cname} {cdef}")
            cur.execute(
                "INSERT INTO delivery_settings (setting_key, setting_value) VALUES ('pg_constraints_v1', '1') ON CONFLICT (setting_key) DO UPDATE SET setting_value = '1'"
            )

    # Update CHECK constraint on orders table to support payment verification & dispatch authorization statuses (SQLite only)
    orders_sql = None if _is_postgres() else cur.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='orders'").fetchone()
    if orders_sql and "pending_review" not in orders_sql[0]:
        cur.executescript(
            """
            PRAGMA foreign_keys = OFF;
            DROP TABLE IF EXISTS orders_migrated;
            CREATE TABLE orders_migrated (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_code TEXT NOT NULL UNIQUE,
                customer_id INTEGER NOT NULL,
                recipient_name TEXT NOT NULL,
                phone TEXT NOT NULL,
                delivery_address TEXT NOT NULL,
                preferred_date TEXT,
                delivery_slot TEXT,
                special_instructions TEXT,
                subtotal REAL NOT NULL DEFAULT 0,
                delivery_fee REAL NOT NULL DEFAULT 1500,
                vat_amount REAL NOT NULL DEFAULT 0,
                total_amount REAL NOT NULL DEFAULT 0,
                order_status TEXT NOT NULL DEFAULT 'pending_scheduling'
                    CHECK(order_status IN ('pending', 'pending_review', 'pending_scheduling', 'for_scheduling', 'awaiting_confirmation', 'schedule_confirmed', 'pending_payment', 'pending_payment_verification', 'payment_verified', 'ready_for_dispatch', 'scheduled', 'payment_pending', 'out_for_delivery', 'delivered', 'cancelled', 'approved', 'rejected', 'payment_rejected', 'preparing', 'in_transit')),
                assigned_date TEXT,
                assigned_time_slot TEXT,
                schedule_confirmed_at TEXT,
                schedule_status TEXT NOT NULL DEFAULT 'unassigned',
                rejection_reason TEXT,
                approval_notes TEXT,
                authorized_by INTEGER,
                authorized_at TEXT,
                reservation_expires_at TEXT,
                created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
                FOREIGN KEY (customer_id) REFERENCES users(id),
                FOREIGN KEY (authorized_by) REFERENCES users(id)
            );

            INSERT INTO orders_migrated (
                id, order_code, customer_id, recipient_name, phone, delivery_address,
                preferred_date, delivery_slot, special_instructions,
                subtotal, delivery_fee, vat_amount, total_amount, order_status,
                assigned_date, assigned_time_slot, schedule_confirmed_at, schedule_status,
                rejection_reason, approval_notes, authorized_by, authorized_at, reservation_expires_at, created_at
            )
            SELECT
                id, order_code, customer_id, recipient_name, phone, delivery_address,
                preferred_date, delivery_slot, special_instructions,
                subtotal, delivery_fee, vat_amount, total_amount, order_status,
                assigned_date, assigned_time_slot, schedule_confirmed_at,
                COALESCE(schedule_status, 'unassigned'),
                rejection_reason, approval_notes, authorized_by, authorized_at,
                reservation_expires_at, created_at
            FROM orders;

            DROP TABLE orders;
            ALTER TABLE orders_migrated RENAME TO orders;
            PRAGMA foreign_keys = ON;
            """
        )

    # Update CHECK constraint on payments table to support refunded & failed statuses while preserving all columns (SQLite only)
    payments_sql = None if _is_postgres() else cur.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='payments'").fetchone()
    if payments_sql and "'refunded'" not in payments_sql[0]:
        cur.executescript(
            """
            PRAGMA foreign_keys = OFF;
            DROP TABLE IF EXISTS payments_migrated;
            CREATE TABLE payments_migrated (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id INTEGER NOT NULL UNIQUE,
                method TEXT NOT NULL CHECK(method IN ('cash', 'qr')),
                reference_number TEXT,
                receipt_note TEXT,
                payer_name TEXT,
                bank_used TEXT,
                proof_file TEXT,
                amount REAL NOT NULL,
                payment_status TEXT NOT NULL DEFAULT 'pending'
                    CHECK(payment_status IN ('pending', 'pending_verification', 'verified', 'rejected', 'failed', 'refunded', 'payment_due', 'unpaid', 'paid')),
                paid_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
                verified_by INTEGER,
                verified_at TEXT,
                rejection_reason TEXT,
                collected_by INTEGER,
                collected_at TEXT,
                FOREIGN KEY (order_id) REFERENCES orders(id) ON DELETE CASCADE,
                FOREIGN KEY (verified_by) REFERENCES users(id),
                FOREIGN KEY (collected_by) REFERENCES users(id)
            );

            INSERT INTO payments_migrated (
                id, order_id, method, reference_number, receipt_note, payer_name, bank_used,
                proof_file, amount, payment_status, paid_at, verified_by, verified_at,
                rejection_reason, collected_by, collected_at
            )
            SELECT
                id, order_id, method, reference_number, receipt_note, payer_name, bank_used,
                proof_file, amount, payment_status, paid_at, verified_by, verified_at,
                rejection_reason, collected_by, collected_at
            FROM payments;

            DROP TABLE payments;
            ALTER TABLE payments_migrated RENAME TO payments;
            PRAGMA foreign_keys = ON;
            """
        )

    # Update CHECK constraint on deliveries table to support proposed, reserved, confirmed, authorized statuses (SQLite only)
    deliveries_sql = None if _is_postgres() else cur.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='deliveries'").fetchone()
    if deliveries_sql and "'proposed'" not in deliveries_sql[0]:
        cur.executescript(
            """
            PRAGMA foreign_keys = OFF;
            DROP TABLE IF EXISTS deliveries_migrated;
            CREATE TABLE deliveries_migrated (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                delivery_code TEXT NOT NULL UNIQUE,
                order_id INTEGER NOT NULL UNIQUE,
                driver_id INTEGER,
                truck_id INTEGER,
                delivery_window TEXT,
                delivery_status TEXT NOT NULL DEFAULT 'queued'
                    CHECK(delivery_status IN ('pending_schedule', 'queued', 'assigned', 'proposed', 'reserved', 'confirmed', 'authorized', 'ready_for_dispatch', 'loading', 'en_route', 'delivered', 'cancelled')),
                current_lat REAL DEFAULT 13.9411,
                current_lng REAL DEFAULT 121.1631,
                last_gps_update TEXT,
                recipient_received_by TEXT,
                recipient_role TEXT,
                delivery_notes TEXT,
                quantity_received TEXT,
                completion_time TEXT,
                recipient_acknowledged INTEGER DEFAULT 0,
                proof_file TEXT,
                delivered_at TEXT,
                authorized_by INTEGER,
                authorized_at TEXT,
                FOREIGN KEY (order_id) REFERENCES orders(id) ON DELETE CASCADE,
                FOREIGN KEY (driver_id) REFERENCES users(id),
                FOREIGN KEY (truck_id) REFERENCES trucks(id),
                FOREIGN KEY (authorized_by) REFERENCES users(id)
            );

            INSERT INTO deliveries_migrated (
                id, delivery_code, order_id, driver_id, truck_id, delivery_window, delivery_status,
                current_lat, current_lng, last_gps_update, recipient_received_by, recipient_role,
                delivery_notes, quantity_received, completion_time, recipient_acknowledged, proof_file, delivered_at,
                authorized_by, authorized_at
            )
            SELECT
                id, delivery_code, order_id, driver_id, truck_id, delivery_window, delivery_status,
                current_lat, current_lng, last_gps_update, recipient_received_by, recipient_role,
                delivery_notes, quantity_received, completion_time, recipient_acknowledged, proof_file, delivered_at,
                authorized_by, authorized_at
            FROM deliveries;

            DROP TABLE deliveries;
            ALTER TABLE deliveries_migrated RENAME TO deliveries;
            PRAGMA foreign_keys = ON;
            """
        )

    user_count = cur.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    if user_count == 0 and seed_demo:
        users_seed = [
            ("RML-ADM-001", "RML Admin", "admin@rml.com", "09175550100", "Purok 6, Brgy. Antipolo del Sur, Lipa City, Batangas", generate_password_hash("admin123"), "admin"),
            ("RML-DRV-014", "Juan Dela Cruz", "driver@rml.com", "09175550140", "Brgy. Marawoy, Lipa City, Batangas", generate_password_hash("driver123"), "driver"),
            ("RML-DRV-015", "Ricardo Santos", "ricardo@rml.com", "09175551234", "Brgy. Tambo, Lipa City, Batangas", generate_password_hash("driver123"), "driver"),
            (None, "John Doe", "customer@rml.com", "09123456789", "123 Construction Ave, Lipa City, Batangas", generate_password_hash("customer123"), "customer"),
            (None, "Santos Residence", "santos@example.com", "09175550128", "Lot 12, Purok 3, Brgy. Tambo, Lipa City, Batangas", generate_password_hash("customer123"), "customer"),
            (None, "Mendoza Builders", "mendoza@example.com", "09185550199", "Brgy. Marawoy, Lipa City, Batangas", generate_password_hash("customer123"), "customer"),
        ]
        cur.executemany(
            "INSERT INTO users (staff_id, name, email, phone, address, password_hash, role) VALUES (?, ?, ?, ?, ?, ?, ?)",
            users_seed,
        )

        categories_seed = [
            ("Cement & Aggregates", "Cement, sand, gravel, and concrete mixes"),
            ("Masonry", "Hollow blocks, culverts, and bricks"),
            ("Steel & Rebar", "Deformed steel bars and roofing sheets"),
            ("Boards & Lumber", "Plywood, gypsum boards, and framing"),
            ("Pipes & Electrical", "PVC pipes, fittings, and electrical supplies"),
        ]
        cur.executemany("INSERT INTO categories (name, description) VALUES (?, ?)", categories_seed)

        products_seed = [
            (1, "Portland Cement (40kg)", "Structural Grade Type 1P", "bag", 285.00, 320, 50, "https://images.unsplash.com/photo-1589939705384-5185137a7f0f?w=500&auto=format&fit=crop"),
            (1, "Washed River Sand", "Fine grade per cubic yard", "cu.yd", 1240.00, 45, 10, "https://images.unsplash.com/photo-1508873535684-277a3cbcc4e8?w=500&auto=format&fit=crop"),
            (1, "Crushed Gravel (3/4\")", "Concrete aggregate per ton", "ton", 980.00, 60, 15, "https://images.unsplash.com/photo-1518709268805-4e9042af9f23?w=500&auto=format&fit=crop"),
            (2, "Hollow Blocks (4\")", "Load-bearing unit price", "pc", 18.50, 2400, 300, "https://images.unsplash.com/photo-1590069261209-f8e9b8642343?w=500&auto=format&fit=crop"),
            (3, "Steel Rebar (12mm)", "Deformed bar per 6m length", "pc", 312.00, 18, 25, "https://images.unsplash.com/photo-1535813547-99c456a41d4a?w=500&auto=format&fit=crop"),
            (4, "Gypsum Board (12mm)", "Standard 4'x8' sheet", "sheet", 580.00, 85, 20, "https://images.unsplash.com/photo-1504307651254-35680f356dfd?w=500&auto=format&fit=crop"),
            (5, "PVC Pipe 4\" (Orange)", "Sanitary pipe 3m length", "pc", 420.00, 110, 20, "https://images.unsplash.com/photo-1581092160607-ee22621dd758?w=500&auto=format&fit=crop"),
            (3, "Corrugated Roof Sheet", "Pre-painted GI sheet 8ft", "sheet", 640.00, 14, 20, "https://images.unsplash.com/photo-1513694203232-719a280e022f?w=500&auto=format&fit=crop"),
        ]
        cur.executemany(
            "INSERT INTO products (category_id, name, description, unit, price, stock_quantity, low_stock_threshold, image_url) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            products_seed,
        )

        trucks_seed = [
            ("RML-07", "NCB 4821", "6-Wheeler Dump Truck (10 tons)", "in_transit"),
            ("RML-03", "RML-778", "Flatbed Cargo Truck (8 tons)", "available"),
            ("RML-05", "NAA 3019", "Mini Elf Delivery Truck (4 tons)", "available"),
        ]
        cur.executemany(
            "INSERT INTO trucks (truck_code, plate_number, capacity, status) VALUES (?, ?, ?, ?)",
            trucks_seed,
        )

        cur.executemany(
            "INSERT INTO inventory_logs (product_id, movement_type, quantity, remarks, created_by) VALUES (?, ?, ?, ?, ?)",
            [
                (1, "stock_in", 400, "Weekly cement supplier restock", 1),
                (1, "stock_out", 80, "Order #RML-1051 dispatch", 1),
                (5, "stock_out", 30, "Order #RML-1052 allocation", 1),
            ],
        )

        cur.execute(
            """
            INSERT INTO orders (order_code, customer_id, recipient_name, phone, delivery_address, preferred_date, delivery_slot, subtotal, delivery_fee, vat_amount, total_amount, order_status)
            VALUES ('#RML-9042', 4, 'John Doe', '09123456789', '123 Construction Ave, Lipa City, Batangas', '2026-11-14', 'Morning (08:00 - 12:00)', 16210.00, 1500.00, 0.00, 17710.00, 'in_transit')
            """
        )
        o1 = cur.lastrowid
        cur.executemany(
            "INSERT INTO order_items (order_id, product_id, quantity, unit_price, subtotal) VALUES (?, ?, ?, ?, ?)",
            [(o1, 1, 50, 285.00, 14250.00), (o1, 3, 2, 980.00, 1960.00)],
        )
        cur.execute(
            "INSERT INTO payments (order_id, method, reference_number, amount, payment_status) VALUES (?, 'cash', 'COD-9042', 17710.00, 'pending')",
            (o1,),
        )
        cur.execute(
            """
            INSERT INTO deliveries (delivery_code, order_id, driver_id, truck_id, delivery_window, delivery_status, current_lat, current_lng)
            VALUES ('DLV-1109-02', ?, 2, 1, '09:00 - 10:00', 'en_route', 13.9455, 121.1610)
            """,
            (o1,),
        )

        cur.execute(
            """
            INSERT INTO orders (order_code, customer_id, recipient_name, phone, delivery_address, preferred_date, delivery_slot, subtotal, delivery_fee, vat_amount, total_amount, order_status)
            VALUES ('#1051', 5, 'Engr. Paolo Santos', '09175550128', 'Lot 12, Purok 3, Brgy. Tambo, Lipa City, Batangas', '2026-11-15', 'Morning (08:00 - 12:00)', 22800.00, 1500.00, 0.00, 24300.00, 'approved')
            """
        )
        o2 = cur.lastrowid
        cur.execute(
            "INSERT INTO order_items (order_id, product_id, quantity, unit_price, subtotal) VALUES (?, 1, 80, 285.00, 22800.00)",
            (o2,),
        )
        cur.execute(
            "INSERT INTO payments (order_id, method, reference_number, amount, payment_status) VALUES (?, 'qr', 'GCASH-88342190', 24300.00, 'pending')",
            (o2,),
        )

        cur.execute(
            """
            INSERT INTO orders (order_code, customer_id, recipient_name, phone, delivery_address, preferred_date, delivery_slot, subtotal, delivery_fee, vat_amount, total_amount, order_status)
            VALUES ('#1052', 6, 'Mendoza Builders', '09185550199', 'Brgy. Marawoy, Lipa City, Batangas', '2026-11-14', 'Afternoon (13:00 - 17:00)', 9360.00, 1500.00, 0.00, 10860.00, 'approved')
            """
        )
        o3 = cur.lastrowid
        cur.execute(
            "INSERT INTO order_items (order_id, product_id, quantity, unit_price, subtotal) VALUES (?, 5, 30, 312.00, 9360.00)",
            (o3,),
        )
        cur.execute(
            "INSERT INTO payments (order_id, method, reference_number, amount, payment_status) VALUES (?, 'qr', 'MAYA-901234', 10860.00, 'verified')",
            (o3,),
        )
        cur.execute(
            """
            INSERT INTO deliveries (delivery_code, order_id, driver_id, truck_id, delivery_window, delivery_status, current_lat, current_lng)
            VALUES ('DLV-1109-03', ?, 2, 1, '13:00 - 14:00', 'loading', 13.9411, 121.1631)
            """,
            (o3,),
        )

    # Seed official catalog from rml (1).docx & product_image_reference.pdf when not yet synced (v2)
    seeded_flag = cur.execute(
        "SELECT setting_value FROM delivery_settings WHERE setting_key = 'official_catalog_seeded'"
    ).fetchone()
    if not seeded_flag or seeded_flag[0] != "2":
        seed_catalog(cur)
        cur.execute(
            "INSERT INTO delivery_settings (setting_key, setting_value) VALUES ('official_catalog_seeded', '2') ON CONFLICT (setting_key) DO UPDATE SET setting_value = '2'"
            if _is_postgres()
            else "INSERT OR REPLACE INTO delivery_settings (setting_key, setting_value) VALUES ('official_catalog_seeded', '2')"
        )

    # Create performance indexes for core joins and lookups
    cur.executescript(
        """
        CREATE INDEX IF NOT EXISTS idx_orders_customer ON orders(customer_id);
        CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(order_status);
        CREATE INDEX IF NOT EXISTS idx_order_items_order ON order_items(order_id);
        CREATE INDEX IF NOT EXISTS idx_inventory_logs_product ON inventory_logs(product_id);
        CREATE INDEX IF NOT EXISTS idx_products_cat_active ON products(category_id, is_active);
        CREATE INDEX IF NOT EXISTS idx_variations_product ON product_variations(product_id, is_available);
        """
    )

    # One-time non-destructive data consistency backfill
    backfill_flag = cur.execute(
        "SELECT setting_value FROM delivery_settings WHERE setting_key = 'audit_consistency_v1'"
    ).fetchone()
    if not backfill_flag:
        # 1. Backfill stock_deducted / stock_restored flags on historical orders
        cur.execute("UPDATE orders SET stock_deducted = 1 WHERE order_status NOT IN ('cancelled', 'rejected')")
        cur.execute("UPDATE orders SET stock_deducted = 1, stock_restored = 1 WHERE order_status IN ('cancelled', 'rejected')")

        # 2. Repair any historical order whose payment is already verified/paid while order_status remained pending_payment_verification
        cur.execute(
            """
            UPDATE orders
            SET order_status = 'payment_verified'
            WHERE order_status = 'pending_payment_verification'
              AND id IN (SELECT order_id FROM payments WHERE payment_status IN ('verified', 'paid'))
            """
        )

        # 3. Synchronize parent product stock & starting price with active variations
        active_pids = [r[0] for r in cur.execute("SELECT id FROM products WHERE is_active = 1").fetchall()]
        for pid in active_pids:
            sync_product_from_variations(conn, pid)

        cur.execute(
            "INSERT OR IGNORE INTO delivery_settings (setting_key, setting_value) VALUES ('audit_consistency_v1', '1')"
        )

    # Ensure vehicle_types table exists (Lalamove PH competitive reference rates, admin-configurable)
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS vehicle_types (
            category_key TEXT PRIMARY KEY,
            display_name TEXT NOT NULL,
            sort_order INTEGER NOT NULL DEFAULT 1,
            base_fee REAL NOT NULL DEFAULT 60.0,
            per_km_rate REAL NOT NULL DEFAULT 12.0,
            additional_charge REAL NOT NULL DEFAULT 0.0,
            max_distance_km REAL NOT NULL DEFAULT 40.0,
            default_max_weight_kg REAL NOT NULL DEFAULT 20.0,
            default_max_length_cm REAL NOT NULL DEFAULT 50.0,
            default_max_width_cm REAL NOT NULL DEFAULT 40.0,
            default_max_height_cm REAL NOT NULL DEFAULT 40.0,
            allows_oversized INTEGER NOT NULL DEFAULT 0,
            is_active INTEGER NOT NULL DEFAULT 1,
            description TEXT DEFAULT ''
        );
        """
    )

    cur.executemany(
        """
        INSERT OR IGNORE INTO vehicle_types (
            category_key, display_name, sort_order, base_fee, per_km_rate, additional_charge,
            max_distance_km, default_max_weight_kg, default_max_length_cm, default_max_width_cm,
            default_max_height_cm, allows_oversized, is_active, description
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                "motorcycle",
                "Motorcycle Delivery",
                1,
                60.00,
                12.00,
                0.00,
                35.0,
                20.0,
                50.0,
                40.0,
                40.0,
                0,
                1,
                "Small hardware, electrical accessories, adhesives, and lightweight supplies",
            ),
            (
                "pickup",
                "Pickup Truck",
                2,
                320.00,
                26.00,
                50.00,
                60.0,
                800.0,
                220.0,
                150.0,
                120.0,
                1,
                1,
                "Medium construction supplies, cement bags, paint pails, and medium hardware",
            ),
            (
                "l300",
                "L300 / Utility Van",
                3,
                480.00,
                32.00,
                80.00,
                80.0,
                1000.0,
                265.0,
                160.0,
                135.0,
                1,
                1,
                "Boards, fixtures, and enclosed weather-protected construction materials",
            ),
            (
                "heavy_truck",
                "Heavy Delivery Truck (Elf / Flatbed / Dump)",
                4,
                950.00,
                48.00,
                150.00,
                100.0,
                10000.0,
                620.0,
                230.0,
                200.0,
                1,
                1,
                "Long rebar, PVC pipes, roofing sheets, bulk cement, sand, gravel, and aggregates",
            ),
        ],
    )

    cur.execute(
        "INSERT OR IGNORE INTO delivery_settings (setting_key, setting_value) VALUES ('min_online_order_amount', '2000.00')"
    )

    # One-time non-destructive fleet & catalog physical dimensions upgrade
    veh_upgrade = cur.execute(
        "SELECT setting_value FROM delivery_settings WHERE setting_key = 'delivery_vehicle_upgrade_v1'"
    ).fetchone()
    if not veh_upgrade:
        # 1. Configure exact numeric capacities on existing RML heavy trucks
        cur.execute(
            """
            UPDATE trucks
            SET vehicle_category = 'heavy_truck',
                vehicle_name = '6-Wheeler Dump Truck',
                max_weight_kg = 10000.0,
                max_length_cm = 620.0,
                max_width_cm = 230.0,
                max_height_cm = 200.0,
                max_volume_cm3 = 28520000.0
            WHERE truck_code = 'RML-07'
            """
        )
        cur.execute(
            """
            UPDATE trucks
            SET vehicle_category = 'heavy_truck',
                vehicle_name = 'Flatbed Cargo Truck',
                max_weight_kg = 8000.0,
                max_length_cm = 620.0,
                max_width_cm = 220.0,
                max_height_cm = 180.0,
                max_volume_cm3 = 24552000.0
            WHERE truck_code = 'RML-03'
            """
        )
        cur.execute(
            """
            UPDATE trucks
            SET vehicle_category = 'heavy_truck',
                vehicle_name = 'Mini Elf Delivery Truck',
                max_weight_kg = 4000.0,
                max_length_cm = 450.0,
                max_width_cm = 200.0,
                max_height_cm = 180.0,
                max_volume_cm3 = 16200000.0
            WHERE truck_code = 'RML-05'
            """
        )

        # 2. Seed RML's owned Motorcycles, Pickup, and L300 fleet units
        cur.executemany(
            """
            INSERT OR IGNORE INTO trucks (
                truck_code, plate_number, capacity, status,
                vehicle_category, vehicle_name, max_weight_kg,
                max_length_cm, max_width_cm, max_height_cm, max_volume_cm3
            ) VALUES (?, ?, ?, 'available', ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                ("RML-MC-01", "MC 4102", "Motorcycle Cargo Box (20 kg)", "motorcycle", "Honda TMX Supremo 150 Cargo", 20.0, 50.0, 40.0, 40.0, 80000.0),
                ("RML-MC-02", "MC 4108", "Motorcycle Utility Rack (20 kg)", "motorcycle", "Yamaha YTX 125 Utility", 20.0, 50.0, 40.0, 40.0, 80000.0),
                ("RML-PK-01", "NBD 2214", "Fleet Pickup Truck (800 kg)", "pickup", "Toyota Hilux Single Cab", 800.0, 220.0, 150.0, 120.0, 3960000.0),
                ("RML-L3-01", "NCE 8830", "L300 Utility Van (1,000 kg)", "l300", "Mitsubishi L300 FB Exceed", 1000.0, 265.0, 160.0, 135.0, 5724000.0),
            ],
        )

        # 3. Backfill realistic weights, dimensions, and delivery restrictions across catalog categories & items
        # Default lightweight profile for small items first
        cur.execute(
            """
            UPDATE products
            SET weight_kg = 0.35, length_cm = 18.0, width_cm = 12.0, height_cm = 10.0, requires_truck = 0
            """
        )
        # Category-level defaults
        cat_rows = {r["name"]: r["id"] for r in cur.execute("SELECT id, name FROM categories").fetchall()}
        if "Paints & Thinners" in cat_rows:
            cur.execute(
                "UPDATE products SET weight_kg = 0.85, length_cm = 24.0, width_cm = 10.0, height_cm = 10.0, requires_truck = 0 WHERE category_id = ?",
                (cat_rows["Paints & Thinners"],),
            )
        if "Lighting & Fixtures" in cat_rows:
            cur.execute(
                "UPDATE products SET weight_kg = 0.18, length_cm = 15.0, width_cm = 9.0, height_cm = 9.0, requires_truck = 0 WHERE category_id = ?",
                (cat_rows["Lighting & Fixtures"],),
            )
        if "Adhesives & Sealants" in cat_rows:
            cur.execute(
                "UPDATE products SET weight_kg = 0.45, length_cm = 18.0, width_cm = 12.0, height_cm = 12.0, requires_truck = 0 WHERE category_id = ?",
                (cat_rows["Adhesives & Sealants"],),
            )
        if "Tapes, Wires & Fasteners" in cat_rows:
            cur.execute(
                "UPDATE products SET weight_kg = 0.20, length_cm = 14.0, width_cm = 14.0, height_cm = 5.0, requires_truck = 0 WHERE category_id = ?",
                (cat_rows["Tapes, Wires & Fasteners"],),
            )
        if "Tools, Hardware & Safety" in cat_rows:
            cur.execute(
                "UPDATE products SET weight_kg = 0.35, length_cm = 24.0, width_cm = 16.0, height_cm = 10.0, requires_truck = 0 WHERE category_id = ?",
                (cat_rows["Tools, Hardware & Safety"],),
            )
        if "Plumbing & Fittings" in cat_rows:
            cur.execute(
                "UPDATE products SET weight_kg = 0.22, length_cm = 16.0, width_cm = 12.0, height_cm = 10.0, requires_truck = 0 WHERE category_id = ?",
                (cat_rows["Plumbing & Fittings"],),
            )
        if "Boards & Lumber" in cat_rows:
            cur.execute(
                "UPDATE products SET weight_kg = 15.0, length_cm = 244.0, width_cm = 122.0, height_cm = 1.5, requires_truck = 1 WHERE category_id = ?",
                (cat_rows["Boards & Lumber"],),
            )
        if "Steel & Rebar" in cat_rows:
            cur.execute(
                "UPDATE products SET weight_kg = 8.0, length_cm = 244.0, width_cm = 100.0, height_cm = 3.0, requires_truck = 1 WHERE category_id = ?",
                (cat_rows["Steel & Rebar"],),
            )
        if "Cement & Aggregates" in cat_rows:
            cur.execute(
                "UPDATE products SET weight_kg = 40.0, length_cm = 60.0, width_cm = 40.0, height_cm = 18.0, requires_truck = 1 WHERE category_id = ?",
                (cat_rows["Cement & Aggregates"],),
            )

        # Specific product overrides for physical realism
        product_specs = [
            # Heavy / Oversized / Fragile Long items -> requires_truck = 1
            ("Cement", 40.0, 60.0, 40.0, 18.0, 1),
            ("Portland Cement (40kg)", 40.0, 60.0, 40.0, 18.0, 1),
            ("Backfill Soil", 1800.0, 250.0, 180.0, 100.0, 1),
            ("Panambak", 1800.0, 250.0, 180.0, 100.0, 1),
            ("Boulder M/D", 3500.0, 280.0, 200.0, 110.0, 1),
            ("White Sand", 4500.0, 300.0, 200.0, 120.0, 1),
            ("S1 Sand", 4500.0, 300.0, 200.0, 120.0, 1),
            ("Crushed Gravel", 4500.0, 300.0, 200.0, 120.0, 1),
            ("Deformed Steel Rebar", 6.2, 600.0, 4.0, 4.0, 1),
            ("Bakal", 6.2, 600.0, 4.0, 4.0, 1),
            ("Plain Sheet", 14.0, 244.0, 122.0, 2.0, 1),
            ("Corrugated GI Roofing Sheet", 9.5, 244.0, 90.0, 3.0, 1),
            ("Yero", 9.5, 244.0, 90.0, 3.0, 1),
            ("Neltex pvc pipe (black)", 2.8, 300.0, 12.0, 12.0, 1),
            ("Neltex pvc pipe (orange)", 3.1, 300.0, 12.0, 12.0, 1),
            ("BIO PIPE", 3.5, 300.0, 12.0, 12.0, 1),
            ("Fluorescent Tube", 0.35, 122.0, 6.0, 6.0, 1),
            ("1 Set Fluorescent Fixture", 1.4, 125.0, 12.0, 10.0, 1),
            ("Wire Mesh Sand Sifter", 1.2, 95.0, 35.0, 10.0, 1),
            ("Bistayan", 1.2, 95.0, 35.0, 10.0, 1),
            # Motorcycle-eligible compact items -> requires_truck = 0
            ("Welding Rod", 1.0, 36.0, 8.0, 6.0, 0),
            ("G.I Wire", 1.0, 26.0, 26.0, 6.0, 0),
            ("Solignum Wood Preservative", 1.2, 24.0, 16.0, 16.0, 0),
            ("Helmet", 0.45, 28.0, 22.0, 16.0, 0),
        ]
        for p_name, w_kg, l_cm, wi_cm, h_cm, req_trk in product_specs:
            cur.execute(
                """
                UPDATE products
                SET weight_kg = ?, length_cm = ?, width_cm = ?, height_cm = ?, requires_truck = ?
                WHERE LOWER(name) = LOWER(?)
                """,
                (w_kg, l_cm, wi_cm, h_cm, req_trk, p_name),
            )

        # Variation weight override for 4L Solignum
        cur.execute(
            """
            UPDATE product_variations
            SET weight_kg = 4.2
            WHERE LOWER(variation_name) = '4l'
            """
        )

        cur.execute(
            "INSERT OR IGNORE INTO delivery_settings (setting_key, setting_value) VALUES ('delivery_vehicle_upgrade_v1', '1')"
        )

    pv_flag = cur.execute(
        "SELECT setting_value FROM delivery_settings WHERE setting_key = 'payment_verification_consistency_v1'"
    ).fetchone()
    if not pv_flag:
        cur.execute(
            """
            UPDATE payments
            SET payment_status = 'pending'
            WHERE method = 'cash'
              AND payment_status = 'payment_due'
              AND verified_by IS NULL
              AND order_id IN (SELECT id FROM orders WHERE order_status = 'pending_payment_verification')
            """
        )
        cur.execute(
            "INSERT OR IGNORE INTO delivery_settings (setting_key, setting_value) VALUES ('payment_verification_consistency_v1', '1')"
        )

    # Ensure unique customer identity indexes prevent duplicate Google or email accounts
    cur.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS idx_users_google_id
        ON users(google_id)
        WHERE google_id IS NOT NULL AND google_id != ''
        """
    )
    cur.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email_lower ON users(LOWER(email))"
    )

    # Merge any duplicate cart rows (same user, product, and variation) before enforcing uniqueness
    dup_groups = cur.execute(
        """
        SELECT user_id, product_id, COALESCE(variation_id, 0) AS var_key,
               MIN(id) AS keep_id, SUM(quantity) AS total_qty
        FROM cart_items
        GROUP BY user_id, product_id, COALESCE(variation_id, 0)
        HAVING COUNT(*) > 1
        """
    ).fetchall()
    for dup in dup_groups:
        cur.execute(
            "UPDATE cart_items SET quantity = ? WHERE id = ?",
            (int(dup[4]), int(dup[3])),
        )
        cur.execute(
            """
            DELETE FROM cart_items
            WHERE user_id = ? AND product_id = ? AND COALESCE(variation_id, 0) = ? AND id != ?
            """,
            (int(dup[0]), int(dup[1]), int(dup[2]), int(dup[3])),
        )

    cur.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS idx_cart_items_unique_item
        ON cart_items(user_id, product_id, COALESCE(variation_id, 0))
        """
    )

    conn.commit()
    conn.close()


def sync_product_from_variations(conn, product_id):
    """
    If a product has active variations (is_available = 1), synchronize its parent
    stock_quantity to SUM(variation.stock_quantity) and base price to MIN(variation.price).
    """
    if not product_id:
        return
    var_rows = conn.execute(
        "SELECT stock_quantity, price FROM product_variations WHERE product_id = ? AND is_available = 1",
        (product_id,),
    ).fetchall()
    if var_rows:
        total_stock = sum(max(0, int(v["stock_quantity"] or 0)) for v in var_rows)
        valid_prices = [float(v["price"]) for v in var_rows if v["price"] is not None and float(v["price"]) > 0]
        if valid_prices:
            conn.execute(
                "UPDATE products SET stock_quantity = ?, price = ? WHERE id = ?",
                (total_stock, min(valid_prices), product_id),
            )
        else:
            conn.execute(
                "UPDATE products SET stock_quantity = ? WHERE id = ?",
                (total_stock, product_id),
            )


def deduct_order_inventory(conn, order_id, actor_id=None, reason_prefix="Order"):
    """
    Atomically validate and deduct stock for an order exactly once, recording traceable
    stock_out entries in inventory_logs and synchronizing parent/variation stock.
    Raises ValueError if any item has insufficient stock.
    Returns True if stock was newly deducted, False if already deducted.
    """
    owns_transaction = False
    savepoint = f"deduct_order_inventory_{id(conn)}"
    if isinstance(conn, sqlite3.Connection) and not conn.in_transaction:
        # Reserve SQLite's writer slot before reading/claiming so another connection
        # cannot pass the same order claim while this deduction is in progress.
        conn.execute("BEGIN IMMEDIATE")
        owns_transaction = True

    conn.execute(f"SAVEPOINT {savepoint}")
    try:
        order = conn.execute(
            "SELECT id, order_code FROM orders WHERE id = ?",
            (order_id,),
        ).fetchone()
        if not order:
            raise ValueError("Order not found.")

        claim = conn.execute(
            "UPDATE orders SET stock_deducted = 1, stock_restored = 0 "
            "WHERE id = ? AND COALESCE(stock_deducted, 0) = 0",
            (order_id,),
        )
        claimed_rows = getattr(claim, "rowcount", -1)
        if claimed_rows == 0:
            conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
            conn.execute(f"RELEASE SAVEPOINT {savepoint}")
            if owns_transaction:
                conn.rollback()
            return False
        if claimed_rows != 1:
            raise RuntimeError("Could not claim inventory deduction for this order.")

        code_str = order["order_code"] if str(order["order_code"]).startswith("#") else f"#{order['order_code']}"
        items = conn.execute(
            """
            SELECT oi.*, p.name AS product_name, p.stock_quantity AS product_stock, p.is_active,
                   pv.variation_name, pv.stock_quantity AS variation_stock, pv.is_available AS variation_available
            FROM order_items oi
            JOIN products p ON oi.product_id = p.id
            LEFT JOIN product_variations pv ON oi.variation_id = pv.id
            WHERE oi.order_id = ?
            """,
            (order_id,),
        ).fetchall()

        # Validate availability for all items before mutating stock.
        for item in items:
            qty = int(item["quantity"] or 0)
            if qty <= 0:
                raise ValueError(f"Invalid quantity for {item['product_name']}.")
            if not item["is_active"]:
                raise ValueError(f"{item['product_name']} is no longer active.")
            if item["variation_id"]:
                if not item["variation_available"]:
                    raise ValueError(f"{item['product_name']} ({item['variation_name']}) is no longer available.")
                avail = int(item["variation_stock"] or 0)
                label = f"{item['product_name']} ({item['variation_name']})"
            else:
                avail = int(item["product_stock"] or 0)
                label = item["product_name"]
            if avail < qty:
                raise ValueError(f"Insufficient stock for {label}: requested {qty}, available {avail}.")

        # Apply deductions and log each movement under the same claim savepoint.
        for item in items:
            qty = int(item["quantity"])
            pid = item["product_id"]
            vid = item["variation_id"]
            if vid:
                upd = conn.execute(
                    "UPDATE product_variations SET stock_quantity = stock_quantity - ? WHERE id = ? AND stock_quantity >= ?",
                    (qty, vid, qty),
                )
                if getattr(upd, "rowcount", 1) == 0:
                    raise ValueError(f"Insufficient stock for {item['product_name']} ({item['variation_name']}).")
                sync_product_from_variations(conn, pid)
                var_note = f" ({item['variation_name']})" if item["variation_name"] else ""
            else:
                upd = conn.execute(
                    "UPDATE products SET stock_quantity = stock_quantity - ? WHERE id = ? AND stock_quantity >= ?",
                    (qty, pid, qty),
                )
                if getattr(upd, "rowcount", 1) == 0:
                    raise ValueError(f"Insufficient stock for {item['product_name']}.")
                var_note = ""

            conn.execute(
                """
                INSERT INTO inventory_logs (product_id, movement_type, quantity, remarks, created_by)
                VALUES (?, 'stock_out', ?, ?, ?)
                """,
                (pid, qty, f"{reason_prefix} Order {code_str}{var_note}", actor_id),
            )

        conn.execute(f"RELEASE SAVEPOINT {savepoint}")
        return True
    except BaseException:
        try:
            conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
            conn.execute(f"RELEASE SAVEPOINT {savepoint}")
        finally:
            if owns_transaction:
                conn.rollback()
        raise


def restore_order_inventory(conn, order_id, actor_id=None, reason="Cancelled Order"):
    """
    Atomically restore stock for an order ONLY if stock was previously deducted and has
    not yet been restored. Synchronizes variation and parent stocks and writes inventory_logs.
    Returns True if stock was restored, False otherwise.
    """
    order = conn.execute(
        "SELECT id, order_code, stock_deducted, stock_restored FROM orders WHERE id = ?",
        (order_id,),
    ).fetchone()
    if not order:
        return False

    code_str = order["order_code"] if str(order["order_code"]).startswith("#") else f"#{order['order_code']}"

    # Fallback check for legacy orders where stock_deducted flag might be 0 despite an inventory_log row
    was_deducted = bool(order["stock_deducted"])
    if not was_deducted:
        prior_out = conn.execute(
            "SELECT COUNT(*) FROM inventory_logs WHERE movement_type = 'stock_out' AND remarks LIKE ?",
            (f"%Order {code_str}%",),
        ).fetchone()[0]
        was_deducted = prior_out > 0

    already_restored = bool(order["stock_restored"])
    if not already_restored:
        prior_in = conn.execute(
            "SELECT COUNT(*) FROM inventory_logs WHERE movement_type = 'stock_in' AND remarks LIKE ?",
            (f"%Order {code_str}%",),
        ).fetchone()[0]
        already_restored = prior_in > 0

    if not was_deducted or already_restored:
        return False

    items = conn.execute("SELECT * FROM order_items WHERE order_id = ?", (order_id,)).fetchall()
    for item in items:
        qty = int(item["quantity"] or 0)
        if qty <= 0:
            continue
        pid = item["product_id"]
        vid = item["variation_id"]
        if vid:
            v_exists = conn.execute("SELECT id, is_available FROM product_variations WHERE id = ?", (vid,)).fetchone()
            if v_exists:
                conn.execute(
                    "UPDATE product_variations SET stock_quantity = stock_quantity + ? WHERE id = ?",
                    (qty, vid),
                )
                if v_exists["is_available"]:
                    sync_product_from_variations(conn, pid)
                else:
                    conn.execute("UPDATE products SET stock_quantity = stock_quantity + ? WHERE id = ?", (qty, pid))
            else:
                conn.execute("UPDATE products SET stock_quantity = stock_quantity + ? WHERE id = ?", (qty, pid))
            var_note = f" ({item['variation_name']})" if item["variation_name"] else ""
        else:
            conn.execute("UPDATE products SET stock_quantity = stock_quantity + ? WHERE id = ?", (qty, pid))
            var_note = ""

        conn.execute(
            """
            INSERT INTO inventory_logs (product_id, movement_type, quantity, remarks, created_by)
            VALUES (?, 'stock_in', ?, ?, ?)
            """,
            (pid, qty, f"Restored stock from Order {code_str}{var_note} ({reason})", actor_id),
        )

    conn.execute("UPDATE orders SET stock_restored = 1 WHERE id = ?", (order_id,))
    return True


def create_notification(conn, user_id, title, message, notification_type="general", order_id=None):
    """Insert a notification for a user."""
    if not user_id:
        return
    try:
        conn.execute(
            """
            INSERT INTO notifications (user_id, order_id, title, message, notification_type, is_read, created_at)
            VALUES (?, ?, ?, ?, ?, 0, datetime('now', 'localtime'))
            """,
            (user_id, order_id, title, message, notification_type),
        )
    except Exception as e:
        print(f"Error creating notification: {e}")


_NOTIF_SYNC_CACHE = {}


def sync_customer_notifications(conn, user_id):
    """Ensure customer has initial realistic notifications based on their existing orders."""
    if not user_id:
        return
    import time as _time
    now_ts = _time.monotonic()
    if now_ts - _NOTIF_SYNC_CACHE.get(user_id, 0.0) < 60.0:
        return
    _NOTIF_SYNC_CACHE[user_id] = now_ts
    try:
        count = conn.execute("SELECT COUNT(*) FROM notifications WHERE user_id = ?", (user_id,)).fetchone()[0]
        if count > 0:
            return
        orders = conn.execute(
            """
            SELECT o.id, o.order_code, o.order_status, o.total_amount, o.assigned_date, o.assigned_time_slot,
                   o.created_at, d.delivery_status, d.delivery_code, p.payment_status
            FROM orders o
            LEFT JOIN deliveries d ON d.order_id = o.id
            LEFT JOIN payments p ON p.order_id = o.id
            WHERE o.customer_id = ?
            ORDER BY o.created_at ASC
            """,
            (user_id,),
        ).fetchall()

        for o in orders:
            # Order submitted notification
            conn.execute(
                """
                INSERT INTO notifications (user_id, order_id, title, message, notification_type, is_read, created_at)
                VALUES (?, ?, ?, ?, 'order', 1, ?)
                """,
                (user_id, o["id"], "Order Submitted Successfully", f"Order {o['order_code']} was placed and received by our depot.", o["created_at"]),
            )
            # Schedule proposed or confirmed
            if o["assigned_date"]:
                conn.execute(
                    """
                    INSERT INTO notifications (user_id, order_id, title, message, notification_type, is_read, created_at)
                    VALUES (?, ?, ?, ?, 'schedule', 1, ?)
                    """,
                    (user_id, o["id"], "Delivery Schedule Assigned", f"Delivery scheduled for {o['assigned_date']} ({o['assigned_time_slot']}).", o["created_at"]),
                )
            # Payment status
            if o["payment_status"] == "verified":
                conn.execute(
                    """
                    INSERT INTO notifications (user_id, order_id, title, message, notification_type, is_read, created_at)
                    VALUES (?, ?, ?, ?, 'payment', 1, ?)
                    """,
                    (user_id, o["id"], "Payment Verified", f"Payment for order {o['order_code']} has been verified and confirmed.", o["created_at"]),
                )
            # Delivery status
            if o["delivery_status"] == "delivered" or o["order_status"] == "delivered":
                conn.execute(
                    """
                    INSERT INTO notifications (user_id, order_id, title, message, notification_type, is_read, created_at)
                    VALUES (?, ?, ?, ?, 'delivery', 1, ?)
                    """,
                    (user_id, o["id"], "Order Delivered", f"Order {o['order_code']} has been successfully delivered and acknowledged at your site.", o["created_at"]),
                )
            elif o["order_status"] == "cancelled":
                conn.execute(
                    """
                    INSERT INTO notifications (user_id, order_id, title, message, notification_type, is_read, created_at)
                    VALUES (?, ?, ?, ?, 'order', 1, ?)
                    """,
                    (user_id, o["id"], "Order Cancelled", f"Order {o['order_code']} has been cancelled.", o["created_at"]),
                )
        conn.commit()
    except Exception as e:
        print(f"Error syncing notifications: {e}")

