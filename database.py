"""
ShelfLife Database Module
Supports persistent PostgreSQL (via DATABASE_URL in production) and local SQLite
(in development) with unified query execution, schema initialization, sample data
seeding, expiry calculations, and CRUD operations.
"""

from __future__ import annotations

import math
import os
import sqlite3
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

try:
    import psycopg
    from psycopg.rows import dict_row
except ImportError:
    psycopg = None
    dict_row = None

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_DIR = os.path.join(BASE_DIR, "database")
DB_PATH = os.path.join(DB_DIR, "shelflife.db")

ALLOWED_CATEGORIES = [
    "vegetables",
    "fruits",
    "dairy",
    "grains",
    "spices",
    "meat",
    "beverages",
    "others",
]

ALLOWED_UNITS = [
    "kg",
    "g",
    "litres",
    "ml",
    "pieces",
    "packets",
    "cups",
    "tbsp",
    "tsp",
    "cans",
    "bottles",
    "bunches",
    "loaves",
    "dozens",
]

DEFAULT_SETTINGS = {
    "household_name": "My Kitchen",
    "stale_days_threshold": "14",
    "default_unit": "pieces",
    "show_recipe_suggestions": "true",
}


def _get_database_url(db_path: Optional[str] = None) -> Optional[str]:
    """Return PostgreSQL URL if configured and no explicit SQLite file path is passed."""
    if db_path:
        return None
    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        return None
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://") :]
    return url


class UnifiedDB:
    """Thin database wrapper providing identical dict-row access for SQLite and PostgreSQL."""

    def __init__(self, db_path: Optional[str] = None) -> None:
        pg_url = _get_database_url(db_path)
        if pg_url:
            if psycopg is None:
                raise RuntimeError("psycopg is required when DATABASE_URL is set.")
            self.backend = "postgres"
            self.conn = psycopg.connect(pg_url, row_factory=dict_row)
        else:
            self.backend = "sqlite"
            target = db_path or DB_PATH
            os.makedirs(os.path.dirname(target), exist_ok=True)
            self.conn = sqlite3.connect(target, timeout=10.0)
            self.conn.row_factory = sqlite3.Row
            self.conn.execute("PRAGMA journal_mode = WAL;")
            self.conn.execute("PRAGMA foreign_keys = ON;")

    def _adapt_sql(self, sql: str) -> str:
        if self.backend == "postgres":
            return sql.replace("?", "%s")
        return sql

    def execute(self, sql: str, params: Tuple[Any, ...] | List[Any] = ()) -> Any:
        adapted = self._adapt_sql(sql)
        cur = self.conn.cursor()
        cur.execute(adapted, tuple(params))
        return cur

    def fetchone(self, sql: str, params: Tuple[Any, ...] | List[Any] = ()) -> Optional[Dict[str, Any]]:
        cur = self.execute(sql, params)
        row = cur.fetchone()
        return dict(row) if row is not None else None

    def fetchall(self, sql: str, params: Tuple[Any, ...] | List[Any] = ()) -> List[Dict[str, Any]]:
        cur = self.execute(sql, params)
        rows = cur.fetchall()
        return [dict(r) for r in rows]

    def insert_returning_id(self, sql: str, params: Tuple[Any, ...] | List[Any] = ()) -> int:
        if self.backend == "postgres":
            adapted = self._adapt_sql(sql).rstrip().rstrip(";") + " RETURNING id"
            cur = self.conn.cursor()
            cur.execute(adapted, tuple(params))
            row = cur.fetchone()
            return int(row["id"])
        cur = self.execute(sql, params)
        return int(cur.lastrowid)

    def commit(self) -> None:
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()


def init_db(db_path: Optional[str] = None, seed: bool = True) -> None:
    """Create database tables if missing and optionally seed sample data."""
    db = UnifiedDB(db_path)
    try:
        if db.backend == "postgres":
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS pantry_items (
                    id SERIAL PRIMARY KEY,
                    name TEXT NOT NULL,
                    quantity DOUBLE PRECISION NOT NULL CHECK(quantity > 0),
                    unit TEXT NOT NULL,
                    category TEXT NOT NULL,
                    purchase_date TEXT NOT NULL,
                    expiry_date TEXT NOT NULL,
                    notes TEXT DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS grocery_items (
                    id SERIAL PRIMARY KEY,
                    name TEXT NOT NULL,
                    quantity DOUBLE PRECISION NOT NULL DEFAULT 1 CHECK(quantity > 0),
                    unit TEXT NOT NULL DEFAULT 'pieces',
                    category TEXT NOT NULL DEFAULT 'others',
                    purchased INTEGER NOT NULL DEFAULT 0 CHECK(purchased IN (0, 1)),
                    source TEXT DEFAULT 'manual',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS waste_log (
                    id SERIAL PRIMARY KEY,
                    item_name TEXT NOT NULL,
                    quantity DOUBLE PRECISION NOT NULL,
                    unit TEXT NOT NULL,
                    category TEXT NOT NULL,
                    action TEXT NOT NULL CHECK(action IN ('rescued', 'consumed', 'discarded')),
                    days_remaining INTEGER NOT NULL,
                    recorded_at TEXT NOT NULL
                )
                """
            )
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )
            for key, value in DEFAULT_SETTINGS.items():
                db.execute(
                    "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT (key) DO NOTHING",
                    (key, value),
                )
        else:
            db.conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS pantry_items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    quantity REAL NOT NULL CHECK(quantity > 0),
                    unit TEXT NOT NULL,
                    category TEXT NOT NULL,
                    purchase_date TEXT NOT NULL,
                    expiry_date TEXT NOT NULL,
                    notes TEXT DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS grocery_items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    quantity REAL NOT NULL DEFAULT 1 CHECK(quantity > 0),
                    unit TEXT NOT NULL DEFAULT 'pieces',
                    category TEXT NOT NULL DEFAULT 'others',
                    purchased INTEGER NOT NULL DEFAULT 0 CHECK(purchased IN (0, 1)),
                    source TEXT DEFAULT 'manual',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS waste_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    item_name TEXT NOT NULL,
                    quantity REAL NOT NULL,
                    unit TEXT NOT NULL,
                    category TEXT NOT NULL,
                    action TEXT NOT NULL CHECK(action IN ('rescued', 'consumed', 'discarded')),
                    days_remaining INTEGER NOT NULL,
                    recorded_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )
            for key, value in DEFAULT_SETTINGS.items():
                db.execute(
                    "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                    (key, value),
                )

        db.commit()

        if seed:
            pantry_count = db.fetchone("SELECT COUNT(*) AS cnt FROM pantry_items")["cnt"]
            grocery_count = db.fetchone("SELECT COUNT(*) AS cnt FROM grocery_items")["cnt"]
            waste_count = db.fetchone("SELECT COUNT(*) AS cnt FROM waste_log")["cnt"]
            if pantry_count == 0 and grocery_count == 0 and waste_count == 0:
                seed_sample_data(db)
    finally:
        db.close()


def seed_sample_data(db: UnifiedDB) -> None:
    """Populate realistic household pantry, grocery, and waste-reduction records."""
    today = date.today()
    now_iso = datetime.now().isoformat(timespec="seconds")

    def day_str(offset: int) -> str:
        return (today + timedelta(days=offset)).isoformat()

    sample_pantry = [
        ("Baby Spinach", 200, "g", "vegetables", day_str(-4), day_str(0), "Washed, ready for salads or sautéing"),
        ("Whole Milk", 1, "litres", "dairy", day_str(-5), day_str(1), "Opened bottle in fridge door"),
        ("Chicken Breast", 500, "g", "meat", day_str(-2), day_str(2), "Boneless skinless fillets"),
        ("Roma Tomatoes", 6, "pieces", "vegetables", day_str(-4), day_str(3), "Ripe on the counter"),
        ("Greek Yogurt", 400, "g", "dairy", day_str(-7), day_str(-1), "Check smell before using"),
        ("Fresh Strawberries", 250, "g", "fruits", day_str(-5), day_str(2), "Great for oatmeal or smoothies"),
        ("Free-Range Eggs", 12, "pieces", "dairy", day_str(-6), day_str(10), "Medium brown eggs"),
        ("Garlic", 2, "pieces", "vegetables", day_str(-16), day_str(20), "Whole bulbs in pantry basket"),
        ("Yellow Onions", 4, "pieces", "vegetables", day_str(-18), day_str(18), "Dry storage"),
        ("Penne Pasta", 500, "g", "grains", day_str(-25), day_str(180), "Unopened durum wheat box"),
        ("Basmati Rice", 1.5, "kg", "grains", day_str(-30), day_str(240), "Airtight glass jar"),
        ("Cheddar Cheese", 250, "g", "dairy", day_str(-6), day_str(12), "Mature cheddar block"),
        ("Lemons", 3, "pieces", "fruits", day_str(-3), day_str(7), "For dressings and marinades"),
        ("Ground Cumin", 1, "packets", "spices", day_str(-45), day_str(150), "Spice rack"),
        ("Orange Juice", 1, "litres", "beverages", day_str(-3), day_str(4), "100% cold-pressed"),
    ]

    for name, qty, unit, cat, purchase, expiry, notes in sample_pantry:
        db.execute(
            """
            INSERT INTO pantry_items
            (name, quantity, unit, category, purchase_date, expiry_date, notes, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (name, qty, unit, cat, purchase, expiry, notes, now_iso, now_iso),
        )

    sample_groceries = [
        ("Olive Oil", 1, "bottles", "others", 0, "manual"),
        ("Bell Peppers", 3, "pieces", "vegetables", 0, "manual"),
        ("Sourdough Bread", 1, "loaves", "grains", 1, "manual"),
        ("Fresh Basil", 1, "bunches", "vegetables", 0, "manual"),
        ("Honey", 1, "bottles", "others", 1, "manual"),
    ]

    for name, qty, unit, cat, purchased, source in sample_groceries:
        db.execute(
            """
            INSERT INTO grocery_items
            (name, quantity, unit, category, purchased, source, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (name, qty, unit, cat, purchased, source, now_iso, now_iso),
        )

    sample_waste_logs = [
        ("Avocados", 2, "pieces", "fruits", "rescued", 1, (today - timedelta(days=2)).isoformat()),
        ("Heavy Cream", 250, "ml", "dairy", "rescued", 0, (today - timedelta(days=1)).isoformat()),
        ("Mushrooms", 200, "g", "vegetables", "rescued", 2, today.isoformat()),
    ]

    for name, qty, unit, cat, action, days_rem, rec_at in sample_waste_logs:
        db.execute(
            """
            INSERT INTO waste_log
            (item_name, quantity, unit, category, action, days_remaining, recorded_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (name, qty, unit, cat, action, days_rem, rec_at),
        )

    db.commit()


def reset_to_sample_data(db_path: Optional[str] = None) -> None:
    """Clear user tables and re-seed fresh sample data."""
    db = UnifiedDB(db_path)
    try:
        db.execute("DELETE FROM pantry_items")
        db.execute("DELETE FROM grocery_items")
        db.execute("DELETE FROM waste_log")
        db.commit()
        seed_sample_data(db)
    finally:
        db.close()


def calculate_expiry_info(expiry_date_str: str, reference_date: Optional[date] = None) -> Dict[str, Any]:
    """Dynamically calculate days remaining and expiry status from expiry_date."""
    today = reference_date or date.today()
    exp_date = date.fromisoformat(expiry_date_str)
    days_remaining = (exp_date - today).days

    if days_remaining < 0:
        status = "Expired"
        status_code = "expired"
        urgency_rank = 0
        days_abs = abs(days_remaining)
        label = f"Expired {days_abs} day{'s' if days_abs != 1 else ''} ago"
    elif days_remaining == 0:
        status = "Expiring Today"
        status_code = "expiring_today"
        urgency_rank = 1
        label = "Expires today"
    elif days_remaining <= 5:
        status = "Use Soon"
        status_code = "use_soon"
        urgency_rank = 2
        label = f"{days_remaining} day{'s' if days_remaining != 1 else ''} left"
    else:
        status = "Fresh"
        status_code = "fresh"
        urgency_rank = 3
        label = f"{days_remaining} days left"

    return {
        "days_remaining": days_remaining,
        "status": status,
        "status_code": status_code,
        "urgency_rank": urgency_rank,
        "expiry_label": label,
    }


def enrich_pantry_row(row: Dict[str, Any], stale_threshold: int = 14) -> Dict[str, Any]:
    """Convert a database pantry row into a JSON-serializable dict with computed expiry fields."""
    item = dict(row)
    qty = float(item["quantity"])
    item["quantity"] = round(qty, 2) if qty % 1 else int(qty)

    expiry_info = calculate_expiry_info(item["expiry_date"])
    item.update(expiry_info)

    today = date.today()
    purchase_dt = date.fromisoformat(item["purchase_date"])
    days_since_purchase = (today - purchase_dt).days
    item["days_since_purchase"] = max(0, days_since_purchase)
    item["is_long_unused"] = days_since_purchase >= stale_threshold
    return item


def validate_pantry_payload(data: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Validate and sanitize pantry item input."""
    if not isinstance(data, dict):
        return None, "Invalid request payload."

    name = str(data.get("name", "")).strip()
    if not name:
        return None, "Ingredient name is required."
    if len(name) > 100:
        return None, "Ingredient name must be 100 characters or fewer."

    raw_qty = data.get("quantity")
    try:
        quantity = float(raw_qty)
    except (TypeError, ValueError):
        return None, "Quantity must be a valid positive number."
    if not math.isfinite(quantity) or quantity <= 0 or quantity > 100000:
        return None, "Quantity must be greater than 0 and reasonable."

    unit = str(data.get("unit", "")).strip().lower()
    if not unit:
        return None, "Please select a unit."
    if len(unit) > 25:
        return None, "Unit must be 25 characters or fewer."

    category = str(data.get("category", "")).strip().lower()
    if category not in ALLOWED_CATEGORIES:
        return None, f"Category must be one of: {', '.join(ALLOWED_CATEGORIES)}."

    purchase_date_str = str(data.get("purchase_date", "")).strip()
    expiry_date_str = str(data.get("expiry_date", "")).strip()
    if not purchase_date_str or not expiry_date_str:
        return None, "Both purchase date and expiry date are required."

    try:
        purchase_dt = date.fromisoformat(purchase_date_str)
        expiry_dt = date.fromisoformat(expiry_date_str)
    except ValueError:
        return None, "Dates must be valid in YYYY-MM-DD format."

    if purchase_dt > date.today() + timedelta(days=7):
        return None, "Purchase date cannot be far in the future."
    if expiry_dt < purchase_dt:
        return None, "Expiry date cannot be earlier than the purchase date."

    notes = str(data.get("notes", "") or "").strip()
    if len(notes) > 300:
        return None, "Notes must be 300 characters or fewer."

    return {
        "name": name,
        "quantity": round(quantity, 2) if quantity % 1 else int(quantity),
        "unit": unit,
        "category": category,
        "purchase_date": purchase_dt.isoformat(),
        "expiry_date": expiry_dt.isoformat(),
        "notes": notes,
    }, None


def validate_grocery_payload(data: Dict[str, Any], partial: bool = False) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Validate and sanitize grocery list item input."""
    if not isinstance(data, dict):
        return None, "Invalid request payload."

    cleaned: Dict[str, Any] = {}

    if not partial or "name" in data:
        name = str(data.get("name", "")).strip()
        if not name:
            return None, "Grocery item name is required."
        if len(name) > 120:
            return None, "Grocery item name must be 120 characters or fewer."
        cleaned["name"] = name

    if not partial or "quantity" in data:
        raw_qty = data.get("quantity", 1)
        try:
            qty = float(raw_qty)
        except (TypeError, ValueError):
            return None, "Quantity must be a valid positive number."
        if not math.isfinite(qty) or qty <= 0 or qty > 10000:
            return None, "Quantity must be greater than 0."
        cleaned["quantity"] = round(qty, 2) if qty % 1 else int(qty)

    if not partial or "unit" in data:
        unit = str(data.get("unit", "pieces") or "pieces").strip().lower()
        if len(unit) > 25:
            return None, "Unit must be 25 characters or fewer."
        cleaned["unit"] = unit or "pieces"

    if not partial or "category" in data:
        category = str(data.get("category", "others") or "others").strip().lower()
        if category not in ALLOWED_CATEGORIES:
            category = "others"
        cleaned["category"] = category

    if "purchased" in data:
        raw_purchased = data.get("purchased")
        if isinstance(raw_purchased, bool):
            cleaned["purchased"] = 1 if raw_purchased else 0
        elif isinstance(raw_purchased, (int, float)):
            cleaned["purchased"] = 1 if raw_purchased else 0
        else:
            cleaned["purchased"] = 1 if str(raw_purchased).strip().lower() in ("true", "1", "yes") else 0

    if not partial or "source" in data:
        source = str(data.get("source", "manual") or "manual").strip()
        cleaned["source"] = source[:100]

    return cleaned, None


def _upsert_setting(db: UnifiedDB, key: str, value: str) -> None:
    if db.backend == "postgres":
        db.execute(
            """
            INSERT INTO settings (key, value) VALUES (?, ?)
            ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
            """,
            (key, value),
        )
    else:
        db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, value))


def get_settings(db_path: Optional[str] = None) -> Dict[str, str]:
    """Return all saved application settings merged with defaults."""
    db = UnifiedDB(db_path)
    try:
        rows = db.fetchall("SELECT key, value FROM settings")
        result = dict(DEFAULT_SETTINGS)
        for row in rows:
            result[row["key"]] = row["value"]
        return result
    finally:
        db.close()


def update_settings(updates: Dict[str, Any], db_path: Optional[str] = None) -> Tuple[Optional[Dict[str, str]], Optional[str]]:
    """Persist validated settings updates."""
    if not isinstance(updates, dict):
        return None, "Invalid settings payload."

    if "household_name" in updates:
        val = str(updates["household_name"] or "").strip()
        if not val:
            return None, "Kitchen / Household name cannot be empty."
        if len(val) > 60:
            return None, "Kitchen name must be 60 characters or fewer."

    if "stale_days_threshold" in updates:
        try:
            days = int(updates["stale_days_threshold"])
        except (TypeError, ValueError):
            return None, "Unused threshold must be a whole number of days."
        if not (3 <= days <= 180):
            return None, "Unused threshold must be between 3 and 180 days."

    db = UnifiedDB(db_path)
    try:
        if "household_name" in updates:
            _upsert_setting(db, "household_name", str(updates["household_name"]).strip()[:60])
        if "stale_days_threshold" in updates:
            _upsert_setting(db, "stale_days_threshold", str(int(updates["stale_days_threshold"])))
        if "default_unit" in updates:
            unit = str(updates["default_unit"] or "").strip().lower()[:25]
            if not unit:
                return None, "Default unit cannot be empty."
            _upsert_setting(db, "default_unit", unit)
        if "show_recipe_suggestions" in updates:
            raw_show = updates["show_recipe_suggestions"]
            is_true = raw_show is True or str(raw_show).strip().lower() in ("true", "1", "yes", "on")
            _upsert_setting(db, "show_recipe_suggestions", "true" if is_true else "false")
        db.commit()
    finally:
        db.close()
    return get_settings(db_path), None


def list_pantry_items(
    search: str = "",
    category: str = "all",
    sort_by: str = "expiry_asc",
    status_filter: str = "all",
    db_path: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Retrieve pantry items with computed expiry data, filtering, and sorting."""
    settings = get_settings(db_path)
    try:
        stale_days = int(settings.get("stale_days_threshold", "14"))
    except ValueError:
        stale_days = 14

    db = UnifiedDB(db_path)
    try:
        query = "SELECT * FROM pantry_items WHERE 1=1"
        params: List[Any] = []

        if search.strip():
            query += " AND (LOWER(name) LIKE ? OR LOWER(notes) LIKE ?)"
            term = f"%{search.strip().lower()}%"
            params.extend([term, term])

        if category and category != "all":
            query += " AND category = ?"
            params.append(category.lower())

        rows = db.fetchall(query, params)
    finally:
        db.close()

    items = [enrich_pantry_row(row, stale_threshold=stale_days) for row in rows]

    if status_filter and status_filter != "all":
        items = [i for i in items if i["status_code"] == status_filter]

    if sort_by == "expiry_desc":
        items.sort(key=lambda x: (-x["days_remaining"], x["name"].lower()))
    elif sort_by == "name_asc":
        items.sort(key=lambda x: x["name"].lower())
    elif sort_by == "recent":
        items.sort(key=lambda x: (x["created_at"], x["id"]), reverse=True)
    else:
        items.sort(key=lambda x: (x["days_remaining"], x["name"].lower()))

    return items


def get_pantry_item(item_id: int, db_path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Fetch a single pantry item by ID."""
    settings = get_settings(db_path)
    stale_days = int(settings.get("stale_days_threshold", "14"))
    db = UnifiedDB(db_path)
    try:
        row = db.fetchone("SELECT * FROM pantry_items WHERE id = ?", (item_id,))
        return enrich_pantry_row(row, stale_threshold=stale_days) if row else None
    finally:
        db.close()


def create_pantry_item(data: Dict[str, Any], db_path: Optional[str] = None) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Validate and insert a new pantry item."""
    cleaned, error = validate_pantry_payload(data)
    if error:
        return None, error

    now_iso = datetime.now().isoformat(timespec="seconds")
    db = UnifiedDB(db_path)
    try:
        new_id = db.insert_returning_id(
            """
            INSERT INTO pantry_items
            (name, quantity, unit, category, purchase_date, expiry_date, notes, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                cleaned["name"],
                cleaned["quantity"],
                cleaned["unit"],
                cleaned["category"],
                cleaned["purchase_date"],
                cleaned["expiry_date"],
                cleaned["notes"],
                now_iso,
                now_iso,
            ),
        )
        db.commit()
    finally:
        db.close()

    return get_pantry_item(new_id, db_path), None


def update_pantry_item(item_id: int, data: Dict[str, Any], db_path: Optional[str] = None) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Validate and update an existing pantry item."""
    existing = get_pantry_item(item_id, db_path)
    if not existing:
        return None, "Ingredient not found."

    cleaned, error = validate_pantry_payload(data)
    if error:
        return None, error

    now_iso = datetime.now().isoformat(timespec="seconds")
    db = UnifiedDB(db_path)
    try:
        db.execute(
            """
            UPDATE pantry_items
            SET name = ?, quantity = ?, unit = ?, category = ?,
                purchase_date = ?, expiry_date = ?, notes = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                cleaned["name"],
                cleaned["quantity"],
                cleaned["unit"],
                cleaned["category"],
                cleaned["purchase_date"],
                cleaned["expiry_date"],
                cleaned["notes"],
                now_iso,
                item_id,
            ),
        )
        db.commit()
    finally:
        db.close()

    return get_pantry_item(item_id, db_path), None


def delete_pantry_item(item_id: int, db_path: Optional[str] = None) -> bool:
    """Delete a pantry item permanently."""
    db = UnifiedDB(db_path)
    try:
        cur = db.execute("DELETE FROM pantry_items WHERE id = ?", (item_id,))
        db.commit()
        return cur.rowcount > 0
    finally:
        db.close()


def record_pantry_outcome(item_id: int, outcome: str, db_path: Optional[str] = None) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """
    Consume or discard a pantry item and record the outcome in waste_log.
    - If consumed while days_remaining <= 5 and >= 0, logs as 'rescued'.
    - If consumed with days_remaining > 5, logs as 'consumed'.
    - If discarded (e.g. expired), logs as 'discarded'.
    """
    item = get_pantry_item(item_id, db_path)
    if not item:
        return None, "Ingredient not found."

    if outcome not in ("use", "discard"):
        return None, "Invalid action."

    days_rem = item["days_remaining"]
    if outcome == "use":
        action = "rescued" if 0 <= days_rem <= 5 else "consumed"
    else:
        action = "discarded"

    db = UnifiedDB(db_path)
    try:
        db.execute(
            """
            INSERT INTO waste_log
            (item_name, quantity, unit, category, action, days_remaining, recorded_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                item["name"],
                item["quantity"],
                item["unit"],
                item["category"],
                action,
                days_rem,
                date.today().isoformat(),
            ),
        )
        db.execute("DELETE FROM pantry_items WHERE id = ?", (item_id,))
        db.commit()
    finally:
        db.close()

    return {"item_name": item["name"], "action": action, "days_remaining": days_rem}, None


def list_grocery_items(status_filter: str = "all", db_path: Optional[str] = None) -> List[Dict[str, Any]]:
    """Retrieve grocery shopping list items."""
    db = UnifiedDB(db_path)
    try:
        query = "SELECT * FROM grocery_items WHERE 1=1"
        if status_filter == "pending":
            query += " AND purchased = 0"
        elif status_filter == "purchased":
            query += " AND purchased = 1"
        query += " ORDER BY purchased ASC, id DESC"
        rows = db.fetchall(query)
        result = []
        for r in rows:
            qty = float(r["quantity"])
            r["quantity"] = round(qty, 2) if qty % 1 else int(qty)
            r["purchased"] = bool(r["purchased"])
            result.append(r)
        return result
    finally:
        db.close()


def create_grocery_item(data: Dict[str, Any], db_path: Optional[str] = None) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Add a grocery item (or merge/increment if exact pending item exists)."""
    cleaned, error = validate_grocery_payload(data, partial=False)
    if error:
        return None, error

    now_iso = datetime.now().isoformat(timespec="seconds")
    db = UnifiedDB(db_path)
    try:
        existing = db.fetchone(
            """
            SELECT * FROM grocery_items
            WHERE LOWER(name) = LOWER(?) AND LOWER(unit) = LOWER(?) AND purchased = 0
            LIMIT 1
            """,
            (cleaned["name"], cleaned["unit"]),
        )

        if existing:
            new_qty = float(existing["quantity"]) + float(cleaned["quantity"])
            new_qty = round(new_qty, 2) if new_qty % 1 else int(new_qty)
            db.execute(
                "UPDATE grocery_items SET quantity = ?, updated_at = ? WHERE id = ?",
                (new_qty, now_iso, existing["id"]),
            )
            db.commit()
            row = db.fetchone("SELECT * FROM grocery_items WHERE id = ?", (existing["id"],))
            row["quantity"] = new_qty
            row["purchased"] = bool(row["purchased"])
            row["merged"] = True
            return row, None

        new_id = db.insert_returning_id(
            """
            INSERT INTO grocery_items (name, quantity, unit, category, purchased, source, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                cleaned["name"],
                cleaned["quantity"],
                cleaned["unit"],
                cleaned["category"],
                cleaned.get("purchased", 0),
                cleaned["source"],
                now_iso,
                now_iso,
            ),
        )
        db.commit()
        row = db.fetchone("SELECT * FROM grocery_items WHERE id = ?", (new_id,))
        qty = float(row["quantity"])
        row["quantity"] = round(qty, 2) if qty % 1 else int(qty)
        row["purchased"] = bool(row["purchased"])
        row["merged"] = False
        return row, None
    finally:
        db.close()


def update_grocery_item(item_id: int, data: Dict[str, Any], db_path: Optional[str] = None) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Update quantity, name, unit, or purchased status of a grocery item."""
    db = UnifiedDB(db_path)
    try:
        existing = db.fetchone("SELECT * FROM grocery_items WHERE id = ?", (item_id,))
        if not existing:
            return None, "Grocery item not found."

        cleaned, error = validate_grocery_payload(data, partial=True)
        if error:
            return None, error
        if not cleaned:
            return None, "No fields provided to update."

        now_iso = datetime.now().isoformat(timespec="seconds")
        fields = []
        params: List[Any] = []
        for col in ("name", "quantity", "unit", "category", "purchased", "source"):
            if col in cleaned:
                fields.append(f"{col} = ?")
                params.append(cleaned[col])
        fields.append("updated_at = ?")
        params.append(now_iso)
        params.append(item_id)

        db.execute(f"UPDATE grocery_items SET {', '.join(fields)} WHERE id = ?", params)
        db.commit()
        row = db.fetchone("SELECT * FROM grocery_items WHERE id = ?", (item_id,))
        qty = float(row["quantity"])
        row["quantity"] = round(qty, 2) if qty % 1 else int(qty)
        row["purchased"] = bool(row["purchased"])
        return row, None
    finally:
        db.close()


def delete_grocery_item(item_id: int, db_path: Optional[str] = None) -> bool:
    """Delete a single grocery item."""
    db = UnifiedDB(db_path)
    try:
        cur = db.execute("DELETE FROM grocery_items WHERE id = ?", (item_id,))
        db.commit()
        return cur.rowcount > 0
    finally:
        db.close()


def clear_purchased_groceries(db_path: Optional[str] = None) -> int:
    """Remove all purchased items from the grocery list."""
    db = UnifiedDB(db_path)
    try:
        cur = db.execute("DELETE FROM grocery_items WHERE purchased = 1")
        db.commit()
        return cur.rowcount
    finally:
        db.close()


def get_waste_summary(db_path: Optional[str] = None) -> Dict[str, Any]:
    """Build factual food waste reduction metrics from recorded pantry and waste_log data."""
    all_items = list_pantry_items(sort_by="expiry_asc", db_path=db_path)
    consume_first = [i for i in all_items if i["status_code"] in ("expiring_today", "use_soon")]
    expired_items = [i for i in all_items if i["status_code"] == "expired"]
    long_unused = [
        i for i in all_items
        if i["is_long_unused"] and i["status_code"] not in ("expired",)
    ]
    long_unused.sort(key=lambda x: x["days_since_purchase"], reverse=True)

    db = UnifiedDB(db_path)
    try:
        logs = db.fetchall("SELECT * FROM waste_log ORDER BY id DESC LIMIT 30")
        counts = db.fetchall(
            """
            SELECT action, COUNT(*) AS total
            FROM waste_log
            GROUP BY action
            """
        )
    finally:
        db.close()

    count_map = {r["action"]: r["total"] for r in counts}
    rescued_count = count_map.get("rescued", 0)
    consumed_count = count_map.get("consumed", 0)
    discarded_count = count_map.get("discarded", 0)

    return {
        "consume_first": consume_first,
        "expired_items": expired_items,
        "long_unused": long_unused,
        "rescued_count": rescued_count,
        "consumed_count": consumed_count,
        "discarded_count": discarded_count,
        "recent_logs": logs,
    }


def get_dashboard_summary(db_path: Optional[str] = None) -> Dict[str, Any]:
    """Aggregate live metrics and highlights for the Dashboard."""
    items = list_pantry_items(sort_by="expiry_asc", db_path=db_path)
    groceries = list_grocery_items(db_path=db_path)
    recent_items = list_pantry_items(sort_by="recent", db_path=db_path)[:5]

    approaching = [i for i in items if i["status_code"] in ("expiring_today", "use_soon")]
    expired = [i for i in items if i["status_code"] == "expired"]
    fresh = [i for i in items if i["status_code"] == "fresh"]
    pending_groceries = [g for g in groceries if not g["purchased"]]
    use_these_first = [i for i in items if i["status_code"] in ("expiring_today", "use_soon", "expired")][:6]

    waste = get_waste_summary(db_path=db_path)

    return {
        "stats": {
            "total_pantry": len(items),
            "approaching_expiry": len(approaching),
            "expired": len(expired),
            "fresh": len(fresh),
            "total_groceries": len(groceries),
            "pending_groceries": len(pending_groceries),
            "rescued_count": waste["rescued_count"],
        },
        "use_these_first": use_these_first,
        "recently_added": recent_items,
    }


if __name__ == "__main__":
    init_db(seed=True)
    print("Database initialized successfully.")