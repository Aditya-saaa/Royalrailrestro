"""
Database layer for Royal Rail Restro - PostgreSQL (Neon-compatible) via
SQLAlchemy, configured entirely from the DATABASE_URL environment variable.

Design note: the rest of the codebase (app.py) was originally written
against sqlite3's connection/cursor interface - conn.execute(sql, params),
row["col"], cur.lastrowid, conn.commit()/.close(). Rather than rewrite
every one of the ~70 query call sites in app.py (and risk introducing a
mistake I can't catch without a live database to test against), this
module provides a thin compatibility layer (Row / _Cursor / _Connection)
that preserves that exact interface while running on SQLAlchemy + psycopg2
underneath. Only this file changed engines; the query logic elsewhere is
untouched.
"""
import os
import re
import secrets
from datetime import datetime, timedelta

from sqlalchemy import create_engine, text, MetaData, Table, Column, Integer, Float, Text, ForeignKey
from werkzeug.security import generate_password_hash

IST = timedelta(hours=5, minutes=30)


def now_ist():
    """Current time in IST, since the restaurant is in Gaya, Bihar."""
    return datetime.utcnow() + IST


# ============================================================================
# Connection setup
# ============================================================================

def _normalize_database_url(url):
    """Render (and Heroku) sometimes hand out postgres:// URLs; SQLAlchemy
    2.x requires the postgresql:// scheme for the same connection string."""
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    return url


DATABASE_URL = os.environ.get("DATABASE_URL")
if not DATABASE_URL:
    raise RuntimeError(
        "DATABASE_URL environment variable is required - this app runs on "
        "PostgreSQL only. Example (Neon): "
        "postgresql://user:password@host.neon.tech/dbname?sslmode=require"
    )
DATABASE_URL = _normalize_database_url(DATABASE_URL)

# pool_pre_ping: Neon (and most serverless/managed Postgres) will silently
# close idle connections; without this, the first query after a quiet
# period raises "server closed the connection unexpectedly" instead of
# transparently reconnecting. pool_recycle is a belt-and-suspenders backup
# for the same problem.
engine = create_engine(DATABASE_URL, pool_pre_ping=True, pool_recycle=280, future=True)


# ============================================================================
# sqlite3-compatible wrapper around SQLAlchemy, so the rest of the app
# (written against conn.execute(sql, params_tuple), row["col"], cur.lastrowid)
# needs no changes beyond this file.
# ============================================================================

class Row(dict):
    """Dict that also answers attribute access, matching sqlite3.Row well
    enough for both row['col'] (used throughout this codebase) and Jinja's
    {{ row.col }} (which tries getattr, then falls back to __getitem__)."""
    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError:
            raise AttributeError(name)


_QMARK_RE = re.compile(r"\?")


def _to_named_params(sql, params):
    """Convert sqlite-style positional '?' placeholders + a tuple/list of
    values into SQLAlchemy's named ':pN' placeholders + a dict. Dicts and
    None pass through untouched (already-named or no params)."""
    if params is None:
        return sql, {}
    if isinstance(params, dict):
        return sql, params
    placeholder_count = len(_QMARK_RE.findall(sql))
    if placeholder_count != len(params):
        raise ValueError(
            f"SQL has {placeholder_count} '?' placeholders but {len(params)} "
            f"params were given: {sql!r}"
        )
    named = {}
    counter = [0]

    def _replace(_match):
        key = f"p{counter[0]}"
        named[key] = params[counter[0]]
        counter[0] += 1
        return f":{key}"

    new_sql = _QMARK_RE.sub(_replace, sql)
    return new_sql, named


class _Cursor:
    """Mimics the sqlite3 cursor surface this codebase relies on."""
    def __init__(self, result, lastrowid=None):
        self._result = result
        self.lastrowid = lastrowid
        # A statement with a RETURNING clause has already had its one row
        # consumed (for lastrowid) by the time this cursor exists - further
        # fetches would hang/error against a used-up result, so treat it as
        # exhausted. Nothing in this codebase needs both lastrowid AND
        # fetched rows from the same INSERT.
        self._exhausted = lastrowid is not None

    def fetchone(self):
        if self._exhausted:
            return None
        row = self._result.mappings().fetchone()
        return Row(row) if row is not None else None

    def fetchall(self):
        if self._exhausted:
            return []
        return [Row(r) for r in self._result.mappings().fetchall()]


class _Connection:
    """Mimics the sqlite3 connection surface this codebase relies on:
    .execute(sql, params).fetchone()/.fetchall(), .commit(), .close()."""
    def __init__(self, sa_connection):
        self._conn = sa_connection

    def execute(self, sql, params=None):
        new_sql, named = _to_named_params(sql, params)
        has_returning = "RETURNING" in new_sql.upper()
        result = self._conn.execute(text(new_sql), named)
        lastrowid = None
        if has_returning:
            row = result.fetchone()
            lastrowid = row[0] if row is not None else None
        return _Cursor(result, lastrowid=lastrowid)

    def executescript(self, sql):
        for statement in sql.split(";"):
            statement = statement.strip()
            if statement:
                self._conn.execute(text(statement))

    def commit(self):
        self._conn.commit()

    def close(self):
        self._conn.close()


def get_db():
    """Returns a connection-like object with the same interface the rest of
    the app already uses. Caller is responsible for .commit() (on writes)
    and .close() - identical usage pattern to the old sqlite3 version."""
    return _Connection(engine.connect())


# ============================================================================
# Schema (SQLAlchemy Core Table objects, not full ORM models - this keeps
# the query layer above as plain SQL text() while still getting portable,
# dialect-correct DDL out of metadata.create_all() for the initial schema).
#
# Booleans are modelled as Integer (0/1), not native Boolean: the rest of
# the codebase passes plain Python ints (1/0) for these columns throughout
# (is_veg=1, "0 if row['enabled'] else 1", etc.), and Postgres - unlike
# SQLite - does NOT implicitly cast integers to booleans. Keeping them as
# Integer preserves that existing behavior exactly rather than requiring a
# parallel rewrite of every truthy/falsy check in app.py.
# ============================================================================

metadata = MetaData()

menu_items_t = Table(
    "menu_items", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("name", Text, nullable=False),
    Column("description", Text, nullable=False, server_default=""),
    Column("price", Float, nullable=False),
    Column("category", Text, nullable=False),
    Column("is_veg", Integer, nullable=False, server_default="1"),
    Column("is_available", Integer, nullable=False, server_default="1"),
    Column("is_signature", Integer, nullable=False, server_default="0"),
    Column("sort_order", Integer, nullable=False, server_default="0"),
    Column("image_path", Text, server_default=""),
    Column("image_public_id", Text, server_default=""),
)

admin_users_t = Table(
    "admin_users", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("username", Text, unique=True, nullable=False),
    Column("password_hash", Text, nullable=False),
)

customers_t = Table(
    "customers", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("name", Text, nullable=False),
    Column("phone", Text, unique=True, nullable=False),
    Column("email", Text, server_default=""),
    Column("address", Text, server_default=""),
    Column("password_hash", Text, nullable=False),
    Column("created_at", Text, nullable=False),
)

orders_t = Table(
    "orders", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("order_number", Text, unique=True, nullable=False),
    Column("customer_id", Integer, ForeignKey("customers.id")),
    Column("customer_name", Text, nullable=False),
    Column("customer_phone", Text, nullable=False),
    Column("order_type", Text, nullable=False, server_default="takeaway"),
    Column("address", Text, server_default=""),
    Column("payment_method", Text, nullable=False, server_default="cod"),
    Column("special_instructions", Text, server_default=""),
    Column("status", Text, nullable=False, server_default="pending"),
    Column("total_amount", Float, nullable=False, server_default="0"),
    Column("created_at", Text, nullable=False),
)

order_items_t = Table(
    "order_items", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("order_id", Integer, ForeignKey("orders.id", ondelete="CASCADE"), nullable=False),
    Column("item_name", Text, nullable=False),
    Column("item_price", Float, nullable=False),
    Column("quantity", Integer, nullable=False),
    Column("subtotal", Float, nullable=False),
)

settings_t = Table(
    "settings", metadata,
    Column("key", Text, primary_key=True),
    Column("value", Text, nullable=False, server_default=""),
)

feature_flags_t = Table(
    "feature_flags", metadata,
    Column("key", Text, primary_key=True),
    Column("label", Text, nullable=False),
    Column("description", Text, nullable=False, server_default=""),
    Column("enabled", Integer, nullable=False, server_default="1"),
    Column("category", Text, nullable=False, server_default="general"),
)

gallery_images_t = Table(
    "gallery_images", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("image_path", Text, nullable=False),
    Column("image_public_id", Text, server_default=""),
    Column("caption", Text, nullable=False, server_default=""),
    Column("sort_order", Integer, nullable=False, server_default="0"),
    Column("created_at", Text, nullable=False),
)

reservations_t = Table(
    "reservations", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("reservation_number", Text, unique=True, nullable=False),
    Column("customer_id", Integer, ForeignKey("customers.id")),
    Column("name", Text, nullable=False),
    Column("phone", Text, nullable=False),
    Column("party_size", Integer, nullable=False, server_default="2"),
    Column("reservation_date", Text, nullable=False),
    Column("reservation_time", Text, nullable=False),
    Column("special_requests", Text, server_default=""),
    Column("status", Text, nullable=False, server_default="pending"),
    Column("created_at", Text, nullable=False),
)

messages_t = Table(
    "messages", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("name", Text, nullable=False),
    Column("email", Text, server_default=""),
    Column("phone", Text, server_default=""),
    Column("subject", Text, server_default=""),
    Column("message", Text, nullable=False),
    Column("is_read", Integer, nullable=False, server_default="0"),
    Column("created_at", Text, nullable=False),
)

activity_log_t = Table(
    "activity_log", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("actor", Text, nullable=False),
    Column("action", Text, nullable=False),
    Column("details", Text, server_default=""),
    Column("created_at", Text, nullable=False),
)

events_t = Table(
    "events", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("title", Text, nullable=False),
    Column("description", Text, server_default=""),
    Column("event_date", Text, nullable=False),
    Column("image_path", Text, server_default=""),
    Column("image_public_id", Text, server_default=""),
    Column("is_active", Integer, nullable=False, server_default="1"),
    Column("sort_order", Integer, nullable=False, server_default="0"),
    Column("created_at", Text, nullable=False),
)

seo_meta_t = Table(
    "seo_meta", metadata,
    Column("page_key", Text, primary_key=True),
    Column("meta_title", Text, server_default=""),
    Column("meta_description", Text, server_default=""),
)

homepage_sections_t = Table(
    "homepage_sections", metadata,
    Column("key", Text, primary_key=True),
    Column("label", Text, nullable=False),
    Column("visible", Integer, nullable=False, server_default="1"),
    Column("sort_order", Integer, nullable=False, server_default="0"),
)


DEFAULT_SETTINGS = {
    "restaurant_name": "Royal Rail Restro",
    "address": "1st Floor, Dev Raj Tower, Gewalbigha, Gaya, Bihar 823001",
    "phone": "+91 82925 46517",
    "whatsapp_number": "+91 82925 46517",
    "instagram_url": "https://www.instagram.com/royalrailrestro/",
    "facebook_url": "",
    "zomato_url": "https://www.zomato.com/gaya/royal-rail-restro-gaya-locality/order",
    "about_text": "Royal Rail Restro serves North Indian and Chinese food in a warm, "
                   "lively setting - live music, a cosy fireplace, and a menu that runs "
                   "from tandoori starters to wok-tossed Chinese mains.",
    "hero_heading": "Royal Rail Restro",
    "hero_subtitle": "North Indian & Chinese, served with warmth — live music, a fireplace, "
                      "and a lively atmosphere in the heart of Gaya.",
    "footer_tagline": "North Indian & Chinese, Gewalbigha, Gaya.",
    # Cloudinary-backed - "_path" holds the secure_url, "_public_id" holds
    # the Cloudinary public_id (needed to delete the asset on replacement).
    "logo_path": "",
    "logo_public_id": "",
    "hero_image_path": "",
    "hero_image_public_id": "",
    "hero_video_path": "",
    "hero_video_public_id": "",
    "theme_primary_color": "#16324A",
    "theme_accent_color": "#C1272D",
    "theme_font_display": "Rajdhani",
    "theme_font_body": "Karla",
}

DEFAULT_FEATURES = [
    # key, label, description, enabled, category
    ("online_ordering", "Online Ordering", "Allow customers to browse the menu and place orders. Turning this off shows a paused-ordering notice instead.", 1, "ordering"),
    ("require_login_to_order", "Require Sign-In to Order", "Customers must create an account and sign in before checking out.", 1, "accounts"),
    ("order_tracking", "Order Tracking", "Show the Track Order page and nav link.", 1, "ordering"),
    ("contact_page", "Contact Page", "Show the Find Us / Contact page and nav link.", 1, "pages"),
    ("about_page", "About Page", "Show the About page and nav link.", 1, "pages"),
    ("gallery", "Gallery", "Show the Gallery page and nav link.", 1, "pages"),
    ("table_reservations", "Table Reservations", "Show the table reservation page and nav link.", 1, "pages"),
    ("contact_form", "Contact Message Form", "Show the \"send us a message\" form on the Contact page.", 1, "pages"),
    ("events", "Events", "Show upcoming events on the homepage.", 1, "pages"),
]

DEFAULT_HOMEPAGE_SECTIONS = [
    # key, label, visible, sort_order
    ("hero", "Hero Banner", 1, 0),
    ("ribbon", "Announcement Ribbon", 1, 1),
    ("highlights", "Highlights (Live Music, Fireplace, etc.)", 1, 2),
    ("events", "Upcoming Events", 1, 3),
    ("popular_dishes", "Popular Dishes", 1, 4),
    ("story", "Our Story & Testimonials", 1, 5),
    ("cta", "Ready to Order CTA", 1, 6),
]

# Realistic menu built from the restaurant's actual cuisine profile
# (North Indian + Chinese, live research: Gewalbigha, Gaya) - swap in the
# real menu/prices from the owner whenever they're ready.
SEED_MENU = [
    # name, description, price, category, is_veg, is_signature
    ("Chilli Potato", "Crisp-fried potato tossed in a tangy chilli-garlic glaze", 150, "Starters", 1, 1),
    ("Veg Manchurian (Dry)", "Vegetable dumplings wok-tossed in a spiced Indo-Chinese sauce", 180, "Starters", 1, 0),
    ("Paneer Chilli (Dry)", "Cottage cheese cubes tossed with onion, capsicum and chilli", 220, "Starters", 1, 1),
    ("Paneer Tikka", "Char-grilled cottage cheese marinated in yoghurt and spices", 240, "Starters", 1, 0),
    ("Spring Roll", "Crisp rolls stuffed with julienned vegetables", 160, "Starters", 1, 0),
    ("Chicken Lollipop", "Frenched chicken wings, deep-fried and tossed in a chilli glaze", 260, "Starters", 0, 1),
    ("Chicken 65", "Spicy, deep-fried Chettinad-style chicken bites", 250, "Starters", 0, 0),
    ("Chilli Chicken (Dry)", "Boneless chicken wok-tossed with onion, capsicum and soy", 240, "Starters", 0, 0),
    ("Fish Fingers", "Batter-fried fish strips served with tartar dip", 280, "Starters", 0, 0),

    ("Dal Makhani", "Black lentils and kidney beans, slow-cooked with butter and cream", 200, "Main Course", 1, 1),
    ("Paneer Butter Masala", "Cottage cheese in a velvety tomato-butter gravy", 260, "Main Course", 1, 1),
    ("Shahi Paneer", "Cottage cheese in a rich, mildly-sweet cashew gravy", 260, "Main Course", 1, 0),
    ("Kadai Vegetable", "Mixed vegetables tossed in a coarsely-ground kadai masala", 220, "Main Course", 1, 0),
    ("Butter Chicken", "Tandoori chicken simmered in a buttery tomato gravy", 320, "Main Course", 0, 1),
    ("Kadai Chicken", "Chicken cooked with capsicum in a bold kadai masala", 300, "Main Course", 0, 0),
    ("Mutton Rogan Josh", "Slow-braised mutton in an aromatic Kashmiri-style gravy", 380, "Main Course", 0, 0),

    ("Veg Hakka Noodles", "Wok-tossed noodles with julienned vegetables", 180, "Chinese & Rice", 1, 0),
    ("Veg Fried Rice", "Wok-tossed rice with mixed vegetables", 180, "Chinese & Rice", 1, 0),
    ("Chicken Hakka Noodles", "Wok-tossed noodles with shredded chicken", 220, "Chinese & Rice", 0, 0),
    ("Chicken Fried Rice", "Wok-tossed rice with diced chicken", 220, "Chinese & Rice", 0, 0),
    ("Veg Manchurian (Gravy)", "Vegetable dumplings in a glossy Indo-Chinese sauce, served with rice", 200, "Chinese & Rice", 1, 0),

    ("Tandoori Roti", "Whole-wheat bread from the clay oven", 25, "Breads", 1, 0),
    ("Butter Naan", "Leavened bread brushed with butter", 45, "Breads", 1, 0),
    ("Garlic Naan", "Leavened bread topped with garlic and coriander", 60, "Breads", 1, 0),
    ("Laccha Paratha", "Multi-layered whole-wheat flatbread", 50, "Breads", 1, 0),

    ("Cold Coffee", "Blended chilled coffee, a Royal Rail favourite", 120, "Beverages", 1, 1),
    ("Masala Chaas", "Spiced buttermilk, served chilled", 80, "Beverages", 1, 0),
    ("Fresh Lime Soda", "Sweet, salted or plain - your call", 90, "Beverages", 1, 0),
    ("Soft Drinks", "Assorted aerated beverages, 300ml", 60, "Beverages", 1, 0),
    ("Tea / Coffee", "Freshly brewed, served hot", 50, "Beverages", 1, 0),

    ("Gulab Jamun (2 pc)", "Soft milk-solid dumplings soaked in rose-cardamom syrup", 100, "Desserts", 1, 0),
    ("Kulfi", "Traditional Indian-style clotted-cream ice cream", 100, "Desserts", 1, 0),
    ("Ice Cream (2 scoops)", "Ask your server for today's flavours", 90, "Desserts", 1, 0),
]


def init_db(reset=False):
    """Create tables (if they don't exist) and seed initial data (if empty).
    Set reset=True to drop and recreate everything - use with care."""
    if reset:
        metadata.drop_all(engine)
    metadata.create_all(engine)

    conn = get_db()

    count = conn.execute("SELECT COUNT(*) c FROM menu_items").fetchone()["c"]
    if count == 0:
        for i, (name, desc, price, cat, veg, sig) in enumerate(SEED_MENU):
            conn.execute(
                "INSERT INTO menu_items (name, description, price, category, is_veg, is_available, is_signature, sort_order) "
                "VALUES (?, ?, ?, ?, ?, 1, ?, ?)",
                (name, desc, price, cat, veg, sig, i),
            )

    admin_count = conn.execute("SELECT COUNT(*) c FROM admin_users").fetchone()["c"]
    first_time = admin_count == 0
    if admin_count == 0:
        initial_password = os.environ.get("ADMIN_INITIAL_PASSWORD")
        generated = initial_password is None
        if generated:
            initial_password = secrets.token_urlsafe(9)  # ~12 random characters
        conn.execute(
            "INSERT INTO admin_users (username, password_hash) VALUES (?, ?)",
            ("admin", generate_password_hash(initial_password)),
        )
        if generated:
            print("=" * 66)
            print("First-run admin account created:")
            print("  Username: admin")
            print(f"  Password: {initial_password}")
            print("This won't be shown again - save it now. Change it anytime")
            print("from Admin -> Change Password once logged in.")
            print("=" * 66)

    settings_count = conn.execute("SELECT COUNT(*) c FROM settings").fetchone()["c"]
    if settings_count == 0:
        for key, value in DEFAULT_SETTINGS.items():
            conn.execute("INSERT INTO settings (key, value) VALUES (?, ?)", (key, value))
    else:
        # Add any newly-introduced settings keys (e.g. Cloudinary public_id
        # fields added after first deploy) without touching values already set.
        existing_keys = {r["key"] for r in conn.execute("SELECT key FROM settings").fetchall()}
        for key, value in DEFAULT_SETTINGS.items():
            if key not in existing_keys:
                conn.execute("INSERT INTO settings (key, value) VALUES (?, ?)", (key, value))

    features_count = conn.execute("SELECT COUNT(*) c FROM feature_flags").fetchone()["c"]
    if features_count == 0:
        for key, label, desc, enabled, category in DEFAULT_FEATURES:
            conn.execute(
                "INSERT INTO feature_flags (key, label, description, enabled, category) VALUES (?, ?, ?, ?, ?)",
                (key, label, desc, enabled, category),
            )
    else:
        existing_keys = {r["key"] for r in conn.execute("SELECT key FROM feature_flags").fetchall()}
        for key, label, desc, enabled, category in DEFAULT_FEATURES:
            if key not in existing_keys:
                conn.execute(
                    "INSERT INTO feature_flags (key, label, description, enabled, category) VALUES (?, ?, ?, ?, ?)",
                    (key, label, desc, enabled, category),
                )

    sections_count = conn.execute("SELECT COUNT(*) c FROM homepage_sections").fetchone()["c"]
    if sections_count == 0:
        for key, label, visible, sort_order in DEFAULT_HOMEPAGE_SECTIONS:
            conn.execute(
                "INSERT INTO homepage_sections (key, label, visible, sort_order) VALUES (?, ?, ?, ?)",
                (key, label, visible, sort_order),
            )

    conn.commit()
    conn.close()
    return first_time


def get_settings():
    """Return all settings as a dict, with defaults filled in for any missing key."""
    conn = get_db()
    rows = conn.execute("SELECT key, value FROM settings").fetchall()
    conn.close()
    result = dict(DEFAULT_SETTINGS)
    result.update({r["key"]: r["value"] for r in rows})
    return result


def is_feature_enabled(key, default=True):
    conn = get_db()
    row = conn.execute("SELECT enabled FROM feature_flags WHERE key = ?", (key,)).fetchone()
    conn.close()
    if row is None:
        return default
    return bool(row["enabled"])


def log_activity(actor, action, details=""):
    conn = get_db()
    conn.execute(
        "INSERT INTO activity_log (actor, action, details, created_at) VALUES (?, ?, ?, ?)",
        (actor, action, details, now_ist().strftime("%Y-%m-%d %H:%M:%S")),
    )
    conn.commit()
    conn.close()


def get_homepage_sections():
    conn = get_db()
    rows = conn.execute("SELECT * FROM homepage_sections ORDER BY sort_order").fetchall()
    conn.close()
    return rows


def section_visible(sections, key):
    for s in sections:
        if s["key"] == key:
            return bool(s["visible"])
    return True


def get_seo_meta(page_key):
    conn = get_db()
    row = conn.execute("SELECT * FROM seo_meta WHERE page_key = ?", (page_key,)).fetchone()
    conn.close()
    return row


MENU_CATEGORY_ORDER = ["Starters", "Main Course", "Chinese & Rice", "Breads", "Beverages", "Desserts"]
ORDER_STATUSES = ["pending", "preparing", "ready", "completed", "cancelled"]
STATUS_LABELS = {
    "pending": "Pending",
    "preparing": "Preparing",
    "ready": "Ready",
    "completed": "Completed",
    "cancelled": "Cancelled",
}

RESERVATION_STATUSES = ["pending", "confirmed", "seated", "completed", "cancelled", "no_show"]
RESERVATION_STATUS_LABELS = {
    "pending": "Pending",
    "confirmed": "Confirmed",
    "seated": "Seated",
    "completed": "Completed",
    "cancelled": "Cancelled",
    "no_show": "No-Show",
}
