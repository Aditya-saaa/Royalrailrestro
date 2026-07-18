from dotenv import load_dotenv

load_dotenv()

import os
import secrets
from datetime import datetime, timedelta
from functools import wraps
from flask import Flask, render_template, request, redirect, url_for, session, flash, abort

import storage
from db import (
    get_db, init_db, now_ist, MENU_CATEGORY_ORDER, ORDER_STATUSES, STATUS_LABELS,
    get_settings, is_feature_enabled, log_activity, get_homepage_sections, section_visible,
    get_seo_meta, RESERVATION_STATUSES, RESERVATION_STATUS_LABELS,
)
from werkzeug.security import check_password_hash, generate_password_hash

app = Flask(__name__)

# --- Secret key -------------------------------------------------------------
# No hardcoded fallback in source. If SECRET_KEY isn't set in the environment,
# generate a random one for this process only (sessions won't survive a
# restart, but that's far safer than a fixed key anyone reading the code
# could use to forge admin sessions). Set SECRET_KEY before deploying.
_secret_key = os.environ.get("SECRET_KEY")
if not _secret_key:
    _secret_key = secrets.token_hex(32)
    print("=" * 66)
    print("WARNING: SECRET_KEY not set. Using a random key for this run only.")
    print("Sessions (cart + admin login) will reset on every restart.")
    print("Set the SECRET_KEY environment variable before deploying.")
    print("=" * 66)
app.secret_key = _secret_key

app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    # Only send cookies over HTTPS once you're actually serving over HTTPS -
    # turning this on before then will silently break logins.
    SESSION_COOKIE_SECURE=os.environ.get("FORCE_HTTPS", "0") == "1",
    MAX_CONTENT_LENGTH=8 * 1024 * 1024,  # 8MB max upload size (Cloudinary handles storage; this just caps request size)
)

# Create tables / seed data on import, so this works whether the app is
# started directly (`python app.py`) or via a WSGI server (`gunicorn app:app`).
init_db()

OPEN_HOUR, CLOSE_HOUR = 11, 23  # 11:00 - 23:00 IST, all week
RESTAURANT_LAT, RESTAURANT_LNG = 24.785691, 84.993823


# --- CSRF protection ---------------------------------------------------------
# Lightweight synchronizer-token pattern (no Flask-WTF dependency): one
# per-session token, embedded as a hidden field in every POST form, checked
# on every POST request.
def get_csrf_token():
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_hex(32)
    return session["csrf_token"]


@app.before_request
def csrf_protect():
    if request.method == "POST":
        sent = request.form.get("csrf_token", "")
        expected = session.get("csrf_token", "")
        if not expected or not secrets.compare_digest(sent, expected):
            abort(400)


@app.context_processor
def inject_globals():
    cart = session.get("cart", {})
    t = now_ist()
    s = get_settings()
    seo = get_seo_meta(request.endpoint or "")
    return dict(
        cart_count=sum(cart.values()) if cart else 0,
        is_open_now=OPEN_HOUR <= t.hour < CLOSE_HOUR,
        restaurant_phone=s["phone"],
        restaurant_address=s["address"],
        settings=s,
        seo=seo,
        now_year=t.year,
        csrf_token=get_csrf_token,
        feature_enabled=is_feature_enabled,
        customer_id=session.get("customer_id"),
        customer_name=session.get("customer_name"),
    )


def login_required(view):
    @wraps(view)
    def wrapped(*a, **kw):
        if not session.get("admin_id"):
            return redirect(url_for("admin_login", next=request.path))
        return view(*a, **kw)
    return wrapped


def customer_login_required(view):
    @wraps(view)
    def wrapped(*a, **kw):
        if not session.get("customer_id"):
            return redirect(url_for("customer_login", next=request.path))
        return view(*a, **kw)
    return wrapped


def feature_required(key):
    def decorator(view):
        @wraps(view)
        def wrapped(*a, **kw):
            if not is_feature_enabled(key):
                abort(404)
            return view(*a, **kw)
        return wrapped
    return decorator


# ---------------------------------------------------------------- helpers --

def fetch_menu(conn, only_available=True):
    q = "SELECT * FROM menu_items"
    if only_available:
        q += " WHERE is_available = 1"
    q += " ORDER BY sort_order, name"
    rows = conn.execute(q).fetchall()
    grouped = {}
    for r in rows:
        grouped.setdefault(r["category"], []).append(r)
    ordered = [(c, grouped[c]) for c in MENU_CATEGORY_ORDER if c in grouped]
    for c in grouped:
        if c not in MENU_CATEGORY_ORDER:
            ordered.append((c, grouped[c]))
    return ordered


def get_cart_lines(conn):
    cart = session.get("cart", {})
    if not cart:
        return [], 0
    ids = [int(i) for i in cart.keys()]
    placeholders = ",".join("?" * len(ids))
    rows = conn.execute(f"SELECT * FROM menu_items WHERE id IN ({placeholders})", ids).fetchall()
    by_id = {r["id"]: r for r in rows}
    lines, total, valid_cart = [], 0, {}
    for id_str, qty in cart.items():
        item = by_id.get(int(id_str))
        if not item or not item["is_available"]:
            continue
        subtotal = item["price"] * qty
        total += subtotal
        lines.append({"id": item["id"], "name": item["name"], "price": item["price"], "qty": qty, "subtotal": subtotal})
        valid_cart[id_str] = qty
    if valid_cart != cart:
        session["cart"] = valid_cart
        session.modified = True
    return lines, total


def _save_menu_item(form, item_id=None, image_file=None):
    name = form.get("name", "").strip()
    description = form.get("description", "").strip()
    try:
        price = float(form.get("price", 0) or 0)
    except ValueError:
        price = 0
    category = form.get("category", "Starters")
    is_veg = 1 if form.get("is_veg") == "on" else 0
    is_signature = 1 if form.get("is_signature") == "on" else 0

    conn = get_db()

    old_public_id = None
    if item_id and image_file and image_file.filename:
        existing = conn.execute("SELECT image_public_id FROM menu_items WHERE id = ?", (item_id,)).fetchone()
        old_public_id = existing["image_public_id"] if existing else None

    image_url, image_public_id = (None, None)
    if image_file and image_file.filename:
        image_url, image_public_id = storage.upload_image(image_file, "menu")
        if not image_url:
            flash("Photo upload failed (bad file type or a Cloudinary error) - the dish was saved without changing the photo.", "error")

    if item_id:
        if image_url:
            conn.execute(
                "UPDATE menu_items SET name=?, description=?, price=?, category=?, is_veg=?, is_signature=?, image_path=?, image_public_id=? WHERE id=?",
                (name, description, price, category, is_veg, is_signature, image_url, image_public_id, item_id),
            )
        else:
            conn.execute(
                "UPDATE menu_items SET name=?, description=?, price=?, category=?, is_veg=?, is_signature=? WHERE id=?",
                (name, description, price, category, is_veg, is_signature, item_id),
            )
    else:
        max_sort = conn.execute("SELECT COALESCE(MAX(sort_order),0) m FROM menu_items").fetchone()["m"]
        conn.execute(
            "INSERT INTO menu_items (name, description, price, category, is_veg, is_available, is_signature, sort_order, image_path, image_public_id) "
            "VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?, ?)",
            (name, description, price, category, is_veg, is_signature, max_sort + 1, image_url or "", image_public_id or ""),
        )
    conn.commit()
    conn.close()
    # Only delete the old asset once the new row has safely committed, so a
    # mid-request failure never leaves the dish with no photo at all.
    if old_public_id and image_url:
        storage.delete_asset(old_public_id)
    log_activity(session.get("admin_username", "admin"), "Edited menu item" if item_id else "Added menu item", name)


# ----------------------------------------------------------- public routes --

@app.route("/")
def home():
    conn = get_db()
    signature_items = conn.execute(
        "SELECT * FROM menu_items WHERE is_signature = 1 AND is_available = 1 ORDER BY sort_order LIMIT 6"
    ).fetchall()
    upcoming_events = []
    if is_feature_enabled("events"):
        today = now_ist().date().isoformat()
        upcoming_events = conn.execute(
            "SELECT * FROM events WHERE is_active = 1 AND event_date >= ? ORDER BY event_date LIMIT 4", (today,)
        ).fetchall()
    conn.close()
    sections = get_homepage_sections()
    return render_template(
        "index.html", signature_items=signature_items, upcoming_events=upcoming_events,
        sections=sections, section_visible=section_visible,
    )


@app.route("/menu")
def menu():
    conn = get_db()
    grouped_menu = fetch_menu(conn)
    conn.close()
    return render_template("menu.html", grouped_menu=grouped_menu, ordering_open=is_feature_enabled("online_ordering"))


@app.route("/cart/add", methods=["POST"])
def cart_add():
    if not is_feature_enabled("online_ordering"):
        flash("Online ordering is temporarily paused. Please call us to order.", "error")
        return redirect(url_for("menu"))
    item_id = request.form.get("item_id")
    try:
        qty = max(1, int(request.form.get("qty", 1)))
    except (TypeError, ValueError):
        qty = 1
    if not item_id:
        abort(400)
    conn = get_db()
    item = conn.execute("SELECT * FROM menu_items WHERE id = ? AND is_available = 1", (item_id,)).fetchone()
    conn.close()
    if not item:
        flash("That item isn't available right now.", "error")
        return redirect(request.referrer or url_for("menu"))
    cart = session.get("cart", {})
    cart[item_id] = cart.get(item_id, 0) + qty
    session["cart"] = cart
    session.modified = True
    flash(f"Added {item['name']} to your cart.", "success")
    return redirect(request.referrer or url_for("menu"))


@app.route("/cart")
def cart_view():
    conn = get_db()
    lines, total = get_cart_lines(conn)
    conn.close()
    return render_template("cart.html", lines=lines, total=total)


@app.route("/cart/update", methods=["POST"])
def cart_update():
    item_id = request.form.get("item_id")
    try:
        qty = int(request.form.get("qty", 1))
    except (TypeError, ValueError):
        qty = 1
    cart = session.get("cart", {})
    if item_id in cart:
        if qty <= 0:
            cart.pop(item_id)
        else:
            cart[item_id] = qty
        session["cart"] = cart
        session.modified = True
    return redirect(url_for("cart_view"))


@app.route("/cart/remove", methods=["POST"])
def cart_remove():
    item_id = request.form.get("item_id")
    cart = session.get("cart", {})
    cart.pop(item_id, None)
    session["cart"] = cart
    session.modified = True
    return redirect(url_for("cart_view"))


@app.route("/checkout", methods=["GET", "POST"])
def checkout():
    if not is_feature_enabled("online_ordering"):
        flash("Online ordering is temporarily paused. Please call us to order.", "error")
        return redirect(url_for("menu"))

    if is_feature_enabled("require_login_to_order") and not session.get("customer_id"):
        flash("Please sign in or create an account to place your order.", "error")
        return redirect(url_for("customer_login", next=url_for("checkout")))

    conn = get_db()
    lines, total = get_cart_lines(conn)
    if not lines:
        conn.close()
        flash("Your cart is empty - add something from the menu first.", "error")
        return redirect(url_for("menu"))

    account = None
    if session.get("customer_id"):
        account = conn.execute("SELECT * FROM customers WHERE id = ?", (session["customer_id"],)).fetchone()

    if request.method == "POST":
        name = request.form.get("customer_name", "").strip()
        phone = request.form.get("customer_phone", "").strip()
        order_type = request.form.get("order_type", "takeaway")
        address = request.form.get("address", "").strip()
        payment_method = request.form.get("payment_method", "cod")
        instructions = request.form.get("special_instructions", "").strip()

        errors = []
        if not name:
            errors.append("Please enter your name.")
        if not phone or len(phone) < 10:
            errors.append("Please enter a valid 10-digit phone number.")
        if order_type == "delivery" and not address:
            errors.append("Please enter a delivery address.")

        if errors:
            conn.close()
            for e in errors:
                flash(e, "error")
            return render_template("checkout.html", lines=lines, total=total, form=request.form)

        created = now_ist().strftime("%Y-%m-%d %H:%M:%S")
        cur = conn.execute(
            "INSERT INTO orders (order_number, customer_id, customer_name, customer_phone, order_type, address, "
            "payment_method, special_instructions, status, total_amount, created_at) "
            "VALUES ('', ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?) RETURNING id",
            (session.get("customer_id"), name, phone, order_type, address, payment_method, instructions, total, created),
        )
        order_id = cur.lastrowid
        order_number = f"RRR-{now_ist().strftime('%y%m%d')}-{order_id:04d}"
        conn.execute("UPDATE orders SET order_number = ? WHERE id = ?", (order_number, order_id))
        for line in lines:
            conn.execute(
                "INSERT INTO order_items (order_id, item_name, item_price, quantity, subtotal) VALUES (?, ?, ?, ?, ?)",
                (order_id, line["name"], line["price"], line["qty"], line["subtotal"]),
            )
        conn.commit()
        conn.close()
        session["cart"] = {}
        session.modified = True
        return redirect(url_for("order_confirmation", order_number=order_number))

    conn.close()
    prefill = {}
    if account:
        prefill = {"customer_name": account["name"], "customer_phone": account["phone"], "address": account["address"]}
    return render_template("checkout.html", lines=lines, total=total, form=prefill)


@app.route("/order/<order_number>")
def order_confirmation(order_number):
    conn = get_db()
    order = conn.execute("SELECT * FROM orders WHERE order_number = ?", (order_number,)).fetchone()
    if not order:
        conn.close()
        abort(404)
    items = conn.execute("SELECT * FROM order_items WHERE order_id = ?", (order["id"],)).fetchall()
    conn.close()
    return render_template("order_confirmation.html", order=order, items=items, status_labels=STATUS_LABELS)


@app.route("/track", methods=["GET", "POST"])
@feature_required("order_tracking")
def track_order():
    order, items, searched = None, [], False
    if request.method == "POST":
        searched = True
        order_number = request.form.get("order_number", "").strip().upper()
        phone = request.form.get("customer_phone", "").strip()
        conn = get_db()
        order = conn.execute(
            "SELECT * FROM orders WHERE order_number = ? AND customer_phone = ?", (order_number, phone)
        ).fetchone()
        if order:
            items = conn.execute("SELECT * FROM order_items WHERE order_id = ?", (order["id"],)).fetchall()
        conn.close()
    return render_template("track_order.html", order=order, items=items, searched=searched, status_labels=STATUS_LABELS)


@app.route("/contact", methods=["GET", "POST"])
@feature_required("contact_page")
def contact():
    if request.method == "POST":
        if not is_feature_enabled("contact_form"):
            abort(404)
        name = request.form.get("name", "").strip()
        email = request.form.get("email", "").strip()
        phone = request.form.get("phone", "").strip()
        subject = request.form.get("subject", "").strip()
        message = request.form.get("message", "").strip()
        if not name or not message:
            flash("Please enter your name and a message.", "error")
        else:
            conn = get_db()
            conn.execute(
                "INSERT INTO messages (name, email, phone, subject, message, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (name, email, phone, subject, message, now_ist().strftime("%Y-%m-%d %H:%M:%S")),
            )
            conn.commit()
            conn.close()
            flash("Thanks! We've received your message and will get back to you soon.", "success")
        return redirect(url_for("contact"))
    return render_template("contact.html", lat=RESTAURANT_LAT, lng=RESTAURANT_LNG)


@app.route("/about")
@feature_required("about_page")
def about():
    return render_template("about.html")


@app.route("/gallery")
@feature_required("gallery")
def gallery():
    conn = get_db()
    images = conn.execute("SELECT * FROM gallery_images ORDER BY sort_order, id").fetchall()
    conn.close()
    return render_template("gallery.html", images=images)


@app.route("/reservations", methods=["GET", "POST"])
@feature_required("table_reservations")
def reservations():
    conn = get_db()
    account = None
    if session.get("customer_id"):
        account = conn.execute("SELECT * FROM customers WHERE id = ?", (session["customer_id"],)).fetchone()

    if request.method == "POST":
        name = request.form.get("name", "").strip()
        phone = request.form.get("phone", "").strip()
        try:
            party_size = max(1, int(request.form.get("party_size", 2)))
        except (TypeError, ValueError):
            party_size = 2
        res_date = request.form.get("reservation_date", "").strip()
        res_time = request.form.get("reservation_time", "").strip()
        special_requests = request.form.get("special_requests", "").strip()

        errors = []
        if not name:
            errors.append("Please enter your name.")
        if not phone or len(phone) < 10:
            errors.append("Please enter a valid 10-digit phone number.")
        if not res_time:
            errors.append("Please choose a time.")
        try:
            res_date_obj = datetime.strptime(res_date, "%Y-%m-%d").date()
            if res_date_obj < now_ist().date():
                errors.append("Please choose a date that isn't in the past.")
        except ValueError:
            errors.append("Please choose a valid date.")

        if errors:
            conn.close()
            for e in errors:
                flash(e, "error")
            return render_template("reservations.html", form=request.form)

        created = now_ist().strftime("%Y-%m-%d %H:%M:%S")
        cur = conn.execute(
            "INSERT INTO reservations (reservation_number, customer_id, name, phone, party_size, reservation_date, "
            "reservation_time, special_requests, status, created_at) VALUES ('', ?, ?, ?, ?, ?, ?, ?, 'pending', ?) RETURNING id",
            (session.get("customer_id"), name, phone, party_size, res_date, res_time, special_requests, created),
        )
        res_id = cur.lastrowid
        res_number = f"RES-{now_ist().strftime('%y%m%d')}-{res_id:04d}"
        conn.execute("UPDATE reservations SET reservation_number = ? WHERE id = ?", (res_number, res_id))
        conn.commit()
        conn.close()
        return redirect(url_for("reservation_confirmation", reservation_number=res_number))

    conn.close()
    prefill = {}
    if account:
        prefill = {"name": account["name"], "phone": account["phone"]}
    return render_template("reservations.html", form=prefill)


@app.route("/reservations/confirmation/<reservation_number>")
def reservation_confirmation(reservation_number):
    conn = get_db()
    res = conn.execute("SELECT * FROM reservations WHERE reservation_number = ?", (reservation_number,)).fetchone()
    conn.close()
    if not res:
        abort(404)
    return render_template("reservation_confirmation.html", res=res, status_labels=RESERVATION_STATUS_LABELS)


# --------------------------------------------------------- customer accounts --

@app.route("/signup", methods=["GET", "POST"])
def customer_signup():
    if session.get("customer_id"):
        return redirect(url_for("customer_account"))

    if request.method == "POST":
        name = request.form.get("name", "").strip()
        phone = request.form.get("phone", "").strip()
        email = request.form.get("email", "").strip()
        password = request.form.get("password", "")
        confirm = request.form.get("confirm_password", "")

        errors = []
        if not name:
            errors.append("Please enter your name.")
        if not phone or len(phone) < 10:
            errors.append("Please enter a valid 10-digit phone number.")
        if len(password) < 8:
            errors.append("Password must be at least 8 characters.")
        if password != confirm:
            errors.append("Password and confirmation don't match.")

        conn = get_db()
        if not errors:
            existing = conn.execute("SELECT id FROM customers WHERE phone = ?", (phone,)).fetchone()
            if existing:
                errors.append("An account with this phone number already exists. Try signing in instead.")

        if errors:
            conn.close()
            for e in errors:
                flash(e, "error")
            return render_template("signup.html", form=request.form)

        created = now_ist().strftime("%Y-%m-%d %H:%M:%S")
        cur = conn.execute(
            "INSERT INTO customers (name, phone, email, password_hash, created_at) VALUES (?, ?, ?, ?, ?) RETURNING id",
            (name, phone, email, generate_password_hash(password), created),
        )
        conn.commit()
        customer_id = cur.lastrowid
        conn.close()

        session["customer_id"] = customer_id
        session["customer_name"] = name
        flash(f"Welcome, {name.split(' ')[0]}!", "success")
        return redirect(request.args.get("next") or url_for("menu"))

    return render_template("signup.html", form={})


@app.route("/login", methods=["GET", "POST"])
def customer_login():
    if session.get("customer_id"):
        return redirect(url_for("customer_account"))

    if request.method == "POST":
        phone = request.form.get("phone", "").strip()
        password = request.form.get("password", "")
        conn = get_db()
        user = conn.execute("SELECT * FROM customers WHERE phone = ?", (phone,)).fetchone()
        conn.close()
        if user and check_password_hash(user["password_hash"], password):
            session["customer_id"] = user["id"]
            session["customer_name"] = user["name"]
            return redirect(request.args.get("next") or url_for("menu"))
        flash("Incorrect phone number or password.", "error")

    return render_template("login.html", next=request.args.get("next", ""))


@app.route("/logout")
def customer_logout():
    session.pop("customer_id", None)
    session.pop("customer_name", None)
    flash("You've been signed out.", "success")
    return redirect(url_for("home"))


@app.route("/account")
@customer_login_required
def customer_account():
    conn = get_db()
    customer = conn.execute("SELECT * FROM customers WHERE id = ?", (session["customer_id"],)).fetchone()
    orders = conn.execute(
        "SELECT * FROM orders WHERE customer_id = ? ORDER BY id DESC LIMIT 20",
        (session["customer_id"],),
    ).fetchall()
    conn.close()
    return render_template("account.html", customer=customer, orders=orders, status_labels=STATUS_LABELS)


# ------------------------------------------------------------ admin routes --

@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        conn = get_db()
        user = conn.execute("SELECT * FROM admin_users WHERE username = ?", (username,)).fetchone()
        conn.close()
        if user and check_password_hash(user["password_hash"], password):
            session["admin_id"] = user["id"]
            session["admin_username"] = user["username"]
            log_activity(user["username"], "Logged in")
            return redirect(request.args.get("next") or url_for("admin_dashboard"))
        flash("Invalid username or password.", "error")
    return render_template("admin/login.html")


@app.route("/admin/logout")
def admin_logout():
    session.pop("admin_id", None)
    session.pop("admin_username", None)
    return redirect(url_for("admin_login"))


@app.route("/admin/change-password", methods=["GET", "POST"])
@login_required
def admin_change_password():
    if request.method == "POST":
        current = request.form.get("current_password", "")
        new = request.form.get("new_password", "")
        confirm = request.form.get("confirm_password", "")

        conn = get_db()
        user = conn.execute("SELECT * FROM admin_users WHERE id = ?", (session["admin_id"],)).fetchone()

        errors = []
        if not user or not check_password_hash(user["password_hash"], current):
            errors.append("Current password is incorrect.")
        if len(new) < 8:
            errors.append("New password must be at least 8 characters.")
        if new != confirm:
            errors.append("New password and confirmation don't match.")

        if errors:
            conn.close()
            for e in errors:
                flash(e, "error")
            return render_template("admin/change_password.html")

        conn.execute(
            "UPDATE admin_users SET password_hash = ? WHERE id = ?",
            (generate_password_hash(new), session["admin_id"]),
        )
        conn.commit()
        conn.close()
        flash("Password updated.", "success")
        return redirect(url_for("admin_dashboard"))

    return render_template("admin/change_password.html")


SETTINGS_FIELDS = ["restaurant_name", "address", "phone", "whatsapp_number", "instagram_url", "facebook_url", "zomato_url", "about_text", "hero_heading", "hero_subtitle", "footer_tagline"]


@app.route("/admin/settings", methods=["GET", "POST"])
@login_required
def admin_settings():
    if request.method == "POST":
        conn = get_db()
        current = get_settings()
        assets_to_delete = []  # (public_id, resource_type) - deleted only after a successful commit

        for key in SETTINGS_FIELDS:
            value = request.form.get(key, "").strip()
            conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

        def _upsert_setting(conn, key, value):
            conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

        # Logo and hero image: images, uploaded the same way as everywhere else.
        for field in ["logo", "hero_image"]:
            uploaded = request.files.get(field)
            if uploaded and uploaded.filename:
                url, public_id = storage.upload_image(uploaded, "site")
                if url:
                    old_public_id = current.get(f"{field}_public_id")
                    _upsert_setting(conn, f"{field}_path", url)
                    _upsert_setting(conn, f"{field}_public_id", public_id or "")
                    if old_public_id:
                        assets_to_delete.append((old_public_id, "image"))
                else:
                    flash(f"{'Logo' if field == 'logo' else 'Hero image'} upload failed - please use a PNG, JPG, WEBP, or GIF.", "error")

        # Hero video: same pattern, but as a video resource.
        hero_video = request.files.get("hero_video")
        if hero_video and hero_video.filename:
            url, public_id = storage.upload_video(hero_video, "site")
            if url:
                old_public_id = current.get("hero_video_public_id")
                _upsert_setting(conn, "hero_video_path", url)
                _upsert_setting(conn, "hero_video_public_id", public_id or "")
                if old_public_id:
                    assets_to_delete.append((old_public_id, "video"))
            else:
                flash("Hero video upload failed - please use MP4, WEBM, or MOV.", "error")

        conn.commit()
        conn.close()
        # Only delete replaced assets once the new settings have safely
        # committed, so a mid-request failure never leaves a setting
        # pointing at a photo/video that no longer exists.
        for public_id, resource_type in assets_to_delete:
            storage.delete_asset(public_id, resource_type=resource_type)
        log_activity(session.get("admin_username", "admin"), "Updated restaurant settings")
        flash("Restaurant details updated.", "success")
        return redirect(url_for("admin_settings"))

    return render_template("admin/settings.html", settings=get_settings())


SEO_PAGES = [
    ("home", "Home"), ("menu", "Menu"), ("about", "About"), ("contact", "Contact"),
    ("gallery", "Gallery"), ("reservations", "Reservations"), ("track_order", "Track Order"),
]


@app.route("/admin/seo", methods=["GET", "POST"])
@login_required
def admin_seo():
    conn = get_db()
    if request.method == "POST":
        for page_key, _label in SEO_PAGES:
            title = request.form.get(f"{page_key}__title", "").strip()
            desc = request.form.get(f"{page_key}__description", "").strip()
            conn.execute(
                "INSERT INTO seo_meta (page_key, meta_title, meta_description) VALUES (?, ?, ?) "
                "ON CONFLICT(page_key) DO UPDATE SET meta_title = excluded.meta_title, meta_description = excluded.meta_description",
                (page_key, title, desc),
            )
        conn.commit()
        conn.close()
        log_activity(session.get("admin_username", "admin"), "Updated SEO settings")
        flash("SEO details updated.", "success")
        return redirect(url_for("admin_seo"))

    rows = {r["page_key"]: r for r in conn.execute("SELECT * FROM seo_meta").fetchall()}
    conn.close()
    return render_template("admin/seo.html", pages=SEO_PAGES, seo_rows=rows)


@app.route("/admin/features")
@login_required
def admin_features():
    conn = get_db()
    rows = conn.execute("SELECT * FROM feature_flags ORDER BY category, label").fetchall()
    conn.close()
    grouped = {}
    for r in rows:
        grouped.setdefault(r["category"], []).append(r)
    return render_template("admin/features.html", grouped_features=grouped)


@app.route("/admin/features/<key>/toggle", methods=["POST"])
@login_required
def admin_feature_toggle(key):
    conn = get_db()
    row = conn.execute("SELECT enabled FROM feature_flags WHERE key = ?", (key,)).fetchone()
    if row:
        conn.execute("UPDATE feature_flags SET enabled = ? WHERE key = ?", (0 if row["enabled"] else 1, key))
        conn.commit()
        log_activity(session.get("admin_username", "admin"), "Toggled feature", key)
    conn.close()
    return redirect(url_for("admin_features"))


@app.route("/admin/gallery")
@login_required
def admin_gallery():
    conn = get_db()
    images = conn.execute("SELECT * FROM gallery_images ORDER BY sort_order, id").fetchall()
    conn.close()
    return render_template("admin/gallery.html", images=images)


@app.route("/admin/gallery/add", methods=["POST"])
@login_required
def admin_gallery_add():
    caption = request.form.get("caption", "").strip()
    file = request.files.get("image")
    url, public_id = storage.upload_image(file, "gallery")
    if not url:
        flash("Please choose a PNG, JPG, WEBP, or GIF image (upload may also have failed - check Cloudinary is configured).", "error")
        return redirect(url_for("admin_gallery"))
    conn = get_db()
    max_sort = conn.execute("SELECT COALESCE(MAX(sort_order),0) m FROM gallery_images").fetchone()["m"]
    conn.execute(
        "INSERT INTO gallery_images (image_path, image_public_id, caption, sort_order, created_at) VALUES (?, ?, ?, ?, ?)",
        (url, public_id, caption, max_sort + 1, now_ist().strftime("%Y-%m-%d %H:%M:%S")),
    )
    conn.commit()
    conn.close()
    log_activity(session.get("admin_username", "admin"), "Added gallery image", caption)
    flash("Photo added to gallery.", "success")
    return redirect(url_for("admin_gallery"))


@app.route("/admin/gallery/<int:image_id>/delete", methods=["POST"])
@login_required
def admin_gallery_delete(image_id):
    conn = get_db()
    img = conn.execute("SELECT * FROM gallery_images WHERE id = ?", (image_id,)).fetchone()
    if img:
        conn.execute("DELETE FROM gallery_images WHERE id = ?", (image_id,))
        conn.commit()
        storage.delete_asset(img["image_public_id"])
        log_activity(session.get("admin_username", "admin"), "Deleted gallery image", img["caption"])
    conn.close()
    flash("Photo removed.", "success")
    return redirect(url_for("admin_gallery"))


@app.route("/admin/gallery/<int:image_id>/move", methods=["POST"])
@login_required
def admin_gallery_move(image_id):
    direction = request.form.get("direction", "up")
    conn = get_db()
    images = conn.execute("SELECT * FROM gallery_images ORDER BY sort_order, id").fetchall()
    ids = [i["id"] for i in images]
    if image_id in ids:
        idx = ids.index(image_id)
        swap_with = idx - 1 if direction == "up" else idx + 1
        if 0 <= swap_with < len(ids):
            a, b = images[idx], images[swap_with]
            conn.execute("UPDATE gallery_images SET sort_order = ? WHERE id = ?", (b["sort_order"], a["id"]))
            conn.execute("UPDATE gallery_images SET sort_order = ? WHERE id = ?", (a["sort_order"], b["id"]))
            conn.commit()
    conn.close()
    return redirect(url_for("admin_gallery"))


@app.route("/admin/events")
@login_required
def admin_events():
    conn = get_db()
    rows = conn.execute("SELECT * FROM events ORDER BY event_date, sort_order").fetchall()
    conn.close()
    return render_template("admin/events.html", events=rows)


@app.route("/admin/events/add", methods=["GET", "POST"])
@login_required
def admin_events_add():
    if request.method == "POST":
        _save_event(request.form, request.files.get("image"))
        flash("Event added.", "success")
        return redirect(url_for("admin_events"))
    return render_template("admin/event_form.html", event=None)


@app.route("/admin/events/edit/<int:event_id>", methods=["GET", "POST"])
@login_required
def admin_events_edit(event_id):
    conn = get_db()
    event = conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
    conn.close()
    if not event:
        abort(404)
    if request.method == "POST":
        _save_event(request.form, request.files.get("image"), event_id=event_id)
        flash("Event updated.", "success")
        return redirect(url_for("admin_events"))
    return render_template("admin/event_form.html", event=event)


def _save_event(form, image_file, event_id=None):
    title = form.get("title", "").strip()
    description = form.get("description", "").strip()
    event_date = form.get("event_date", "").strip()
    is_active = 1 if form.get("is_active") == "on" else 0

    conn = get_db()

    old_public_id = None
    if event_id and image_file and image_file.filename:
        existing = conn.execute("SELECT image_public_id FROM events WHERE id = ?", (event_id,)).fetchone()
        old_public_id = existing["image_public_id"] if existing else None

    image_url, image_public_id = (None, None)
    if image_file and image_file.filename:
        image_url, image_public_id = storage.upload_image(image_file, "events")
        if not image_url:
            flash("Photo upload failed - the event was saved without changing the photo.", "error")

    if event_id:
        if image_url:
            conn.execute(
                "UPDATE events SET title=?, description=?, event_date=?, is_active=?, image_path=?, image_public_id=? WHERE id=?",
                (title, description, event_date, is_active, image_url, image_public_id, event_id),
            )
        else:
            conn.execute(
                "UPDATE events SET title=?, description=?, event_date=?, is_active=? WHERE id=?",
                (title, description, event_date, is_active, event_id),
            )
    else:
        conn.execute(
            "INSERT INTO events (title, description, event_date, image_path, image_public_id, is_active, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (title, description, event_date, image_url or "", image_public_id or "", is_active, now_ist().strftime("%Y-%m-%d %H:%M:%S")),
        )
    conn.commit()
    conn.close()
    if old_public_id and image_url:
        storage.delete_asset(old_public_id)
    log_activity(session.get("admin_username", "admin"), "Edited event" if event_id else "Added event", title)


@app.route("/admin/events/<int:event_id>/delete", methods=["POST"])
@login_required
def admin_events_delete(event_id):
    conn = get_db()
    event = conn.execute("SELECT image_public_id FROM events WHERE id = ?", (event_id,)).fetchone()
    conn.execute("DELETE FROM events WHERE id = ?", (event_id,))
    conn.commit()
    conn.close()
    if event:
        storage.delete_asset(event["image_public_id"])
    flash("Event deleted.", "success")
    return redirect(url_for("admin_events"))


@app.route("/admin/reservations")
@login_required
def admin_reservations():
    status_filter = request.args.get("status", "all")
    conn = get_db()
    if status_filter != "all":
        rows = conn.execute("SELECT * FROM reservations WHERE status = ? ORDER BY reservation_date, reservation_time", (status_filter,)).fetchall()
    else:
        rows = conn.execute("SELECT * FROM reservations ORDER BY reservation_date, reservation_time").fetchall()
    conn.close()
    return render_template(
        "admin/reservations.html", reservations=rows, status_filter=status_filter,
        statuses=RESERVATION_STATUSES, status_labels=RESERVATION_STATUS_LABELS,
    )


@app.route("/admin/reservations/<int:res_id>/status", methods=["POST"])
@login_required
def admin_reservation_status(res_id):
    new_status = request.form.get("status")
    if new_status not in RESERVATION_STATUSES:
        abort(400)
    conn = get_db()
    conn.execute("UPDATE reservations SET status = ? WHERE id = ?", (new_status, res_id))
    conn.commit()
    conn.close()
    flash("Reservation updated.", "success")
    return redirect(request.referrer or url_for("admin_reservations"))


@app.route("/admin/messages")
@login_required
def admin_messages():
    conn = get_db()
    rows = conn.execute("SELECT * FROM messages ORDER BY id DESC").fetchall()
    conn.close()
    return render_template("admin/messages.html", messages=rows)


@app.route("/admin/messages/<int:msg_id>/toggle-read", methods=["POST"])
@login_required
def admin_message_toggle_read(msg_id):
    conn = get_db()
    row = conn.execute("SELECT is_read FROM messages WHERE id = ?", (msg_id,)).fetchone()
    if row:
        conn.execute("UPDATE messages SET is_read = ? WHERE id = ?", (0 if row["is_read"] else 1, msg_id))
        conn.commit()
    conn.close()
    return redirect(url_for("admin_messages"))


@app.route("/admin/messages/<int:msg_id>/delete", methods=["POST"])
@login_required
def admin_message_delete(msg_id):
    conn = get_db()
    conn.execute("DELETE FROM messages WHERE id = ?", (msg_id,))
    conn.commit()
    conn.close()
    flash("Message deleted.", "success")
    return redirect(url_for("admin_messages"))


@app.route("/admin/")
@login_required
def admin_dashboard():
    conn = get_db()
    today = now_ist().strftime("%Y-%m-%d")
    today_stats = conn.execute(
        "SELECT COUNT(*) c, COALESCE(SUM(total_amount),0) rev FROM orders WHERE created_at LIKE ? AND status != 'cancelled'",
        (f"{today}%",),
    ).fetchone()
    pending_count = conn.execute("SELECT COUNT(*) c FROM orders WHERE status IN ('pending','preparing')").fetchone()["c"]
    menu_count = conn.execute("SELECT COUNT(*) c FROM menu_items").fetchone()["c"]
    pending_reservations = conn.execute("SELECT COUNT(*) c FROM reservations WHERE status = 'pending'").fetchone()["c"]
    unread_messages = conn.execute("SELECT COUNT(*) c FROM messages WHERE is_read = 0").fetchone()["c"]
    customer_count = conn.execute("SELECT COUNT(*) c FROM customers").fetchone()["c"]
    recent_orders = conn.execute("SELECT * FROM orders ORDER BY id DESC LIMIT 8").fetchall()
    conn.close()
    return render_template(
        "admin/dashboard.html",
        today_count=today_stats["c"],
        today_revenue=today_stats["rev"],
        pending_count=pending_count,
        menu_count=menu_count,
        pending_reservations=pending_reservations,
        unread_messages=unread_messages,
        customer_count=customer_count,
        recent_orders=recent_orders,
        status_labels=STATUS_LABELS,
    )


@app.route("/admin/orders")
@login_required
def admin_orders():
    status_filter = request.args.get("status", "all")
    conn = get_db()
    if status_filter != "all":
        orders = conn.execute("SELECT * FROM orders WHERE status = ? ORDER BY id DESC", (status_filter,)).fetchall()
    else:
        orders = conn.execute("SELECT * FROM orders ORDER BY id DESC").fetchall()
    items_by_order = {}
    order_ids = [o["id"] for o in orders]
    if order_ids:
        placeholders = ",".join("?" * len(order_ids))
        rows = conn.execute(f"SELECT * FROM order_items WHERE order_id IN ({placeholders})", order_ids).fetchall()
        for r in rows:
            items_by_order.setdefault(r["order_id"], []).append(r)
    conn.close()
    return render_template(
        "admin/orders.html",
        orders=orders,
        items_by_order=items_by_order,
        status_filter=status_filter,
        statuses=ORDER_STATUSES,
        status_labels=STATUS_LABELS,
    )


@app.route("/admin/orders/<int:order_id>/status", methods=["POST"])
@login_required
def admin_update_status(order_id):
    new_status = request.form.get("status")
    if new_status not in ORDER_STATUSES:
        abort(400)
    conn = get_db()
    order = conn.execute("SELECT order_number FROM orders WHERE id = ?", (order_id,)).fetchone()
    conn.execute("UPDATE orders SET status = ? WHERE id = ?", (new_status, order_id))
    conn.commit()
    conn.close()
    log_activity(session.get("admin_username", "admin"), "Updated order status", f"{order['order_number'] if order else order_id} -> {new_status}")
    flash("Order status updated.", "success")
    return redirect(request.referrer or url_for("admin_orders"))


@app.route("/admin/menu")
@login_required
def admin_menu():
    conn = get_db()
    items = conn.execute("SELECT * FROM menu_items ORDER BY category, sort_order, name").fetchall()
    conn.close()
    return render_template("admin/menu_list.html", items=items)


@app.route("/admin/menu/add", methods=["GET", "POST"])
@login_required
def admin_menu_add():
    if request.method == "POST":
        _save_menu_item(request.form, image_file=request.files.get("image"))
        flash("Menu item added.", "success")
        return redirect(url_for("admin_menu"))
    return render_template("admin/menu_form.html", item=None, categories=MENU_CATEGORY_ORDER)


@app.route("/admin/menu/edit/<int:item_id>", methods=["GET", "POST"])
@login_required
def admin_menu_edit(item_id):
    conn = get_db()
    item = conn.execute("SELECT * FROM menu_items WHERE id = ?", (item_id,)).fetchone()
    if not item:
        conn.close()
        abort(404)
    if request.method == "POST":
        conn.close()
        _save_menu_item(request.form, item_id=item_id, image_file=request.files.get("image"))
        flash("Menu item updated.", "success")
        return redirect(url_for("admin_menu"))
    conn.close()
    return render_template("admin/menu_form.html", item=item, categories=MENU_CATEGORY_ORDER)


@app.route("/admin/menu/delete/<int:item_id>", methods=["POST"])
@login_required
def admin_menu_delete(item_id):
    conn = get_db()
    item = conn.execute("SELECT name, image_public_id FROM menu_items WHERE id = ?", (item_id,)).fetchone()
    conn.execute("DELETE FROM menu_items WHERE id = ?", (item_id,))
    conn.commit()
    conn.close()
    if item and item["image_public_id"]:
        storage.delete_asset(item["image_public_id"])
    log_activity(session.get("admin_username", "admin"), "Deleted menu item", item["name"] if item else str(item_id))
    flash("Menu item deleted.", "success")
    return redirect(url_for("admin_menu"))


@app.route("/admin/menu/<int:item_id>/toggle", methods=["POST"])
@login_required
def admin_menu_toggle(item_id):
    conn = get_db()
    item = conn.execute("SELECT is_available FROM menu_items WHERE id = ?", (item_id,)).fetchone()
    if item:
        conn.execute("UPDATE menu_items SET is_available = ? WHERE id = ?", (0 if item["is_available"] else 1, item_id))
        conn.commit()
    conn.close()
    return redirect(request.referrer or url_for("admin_menu"))


@app.route("/admin/kitchen")
@login_required
def admin_kitchen():
    conn = get_db()
    orders = conn.execute(
        "SELECT * FROM orders WHERE status IN ('pending','preparing') ORDER BY id ASC"
    ).fetchall()
    items_by_order = {}
    order_ids = [o["id"] for o in orders]
    if order_ids:
        placeholders = ",".join("?" * len(order_ids))
        rows = conn.execute(f"SELECT * FROM order_items WHERE order_id IN ({placeholders})", order_ids).fetchall()
        for r in rows:
            items_by_order.setdefault(r["order_id"], []).append(r)
    conn.close()
    return render_template("admin/kitchen.html", orders=orders, items_by_order=items_by_order)


@app.route("/admin/kitchen/<int:order_id>/advance", methods=["POST"])
@login_required
def admin_kitchen_advance(order_id):
    next_status = {"pending": "preparing", "preparing": "ready"}
    conn = get_db()
    order = conn.execute("SELECT status FROM orders WHERE id = ?", (order_id,)).fetchone()
    if order and order["status"] in next_status:
        conn.execute("UPDATE orders SET status = ? WHERE id = ?", (next_status[order["status"]], order_id))
        conn.commit()
    conn.close()
    return redirect(url_for("admin_kitchen"))


@app.route("/admin/orders/<int:order_id>/slip")
@login_required
def admin_order_slip(order_id):
    conn = get_db()
    order = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    if not order:
        conn.close()
        abort(404)
    items = conn.execute("SELECT * FROM order_items WHERE order_id = ?", (order_id,)).fetchall()
    conn.close()
    return render_template("admin/slip.html", order=order, items=items, status_labels=STATUS_LABELS)


@app.route("/admin/analytics")
@login_required
def admin_analytics():
    conn = get_db()
    today = now_ist().date()
    days = [(today - timedelta(days=i)) for i in range(6, -1, -1)]
    day_strs = [d.isoformat() for d in days]
    earliest = day_strs[0]

    rows = conn.execute(
        "SELECT substr(created_at,1,10) AS day, SUM(total_amount) AS revenue, COUNT(*) AS cnt "
        "FROM orders WHERE status != 'cancelled' AND substr(created_at,1,10) >= ? GROUP BY day",
        (earliest,),
    ).fetchall()
    by_day = {r["day"]: r for r in rows}
    revenue_series = [round(by_day[d]["revenue"], 0) if d in by_day else 0 for d in day_strs]
    order_count_series = [by_day[d]["cnt"] if d in by_day else 0 for d in day_strs]
    day_labels = [d.strftime("%a %d") for d in days]

    top_items = conn.execute(
        "SELECT oi.item_name, SUM(oi.quantity) AS total_qty, SUM(oi.subtotal) AS total_revenue "
        "FROM order_items oi JOIN orders o ON oi.order_id = o.id "
        "WHERE o.status != 'cancelled' GROUP BY oi.item_name ORDER BY total_qty DESC LIMIT 5"
    ).fetchall()

    totals = conn.execute(
        "SELECT COUNT(*) c, COALESCE(SUM(total_amount),0) rev FROM orders WHERE status != 'cancelled'"
    ).fetchone()
    conn.close()

    return render_template(
        "admin/analytics.html",
        day_labels=day_labels, revenue_series=revenue_series, order_count_series=order_count_series,
        top_items=top_items, total_orders=totals["c"], total_revenue=totals["rev"],
    )


@app.route("/admin/users")
@login_required
def admin_users():
    q = request.args.get("q", "").strip()
    conn = get_db()
    if q:
        like = f"%{q}%"
        # ILIKE (Postgres-specific) preserves the case-insensitive search
        # behavior SQLite's LIKE gave for free - plain LIKE is case-sensitive
        # in Postgres and would otherwise silently miss "Sunita" on "sunita".
        rows = conn.execute(
            "SELECT c.*, (SELECT COUNT(*) FROM orders o WHERE o.customer_id = c.id) AS order_count "
            "FROM customers c WHERE c.name ILIKE ? OR c.phone ILIKE ? ORDER BY c.id DESC",
            (like, like),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT c.*, (SELECT COUNT(*) FROM orders o WHERE o.customer_id = c.id) AS order_count "
            "FROM customers c ORDER BY c.id DESC"
        ).fetchall()
    conn.close()
    return render_template("admin/users.html", customers=rows, q=q)


@app.route("/admin/activity")
@login_required
def admin_activity():
    conn = get_db()
    rows = conn.execute("SELECT * FROM activity_log ORDER BY id DESC LIMIT 150").fetchall()
    conn.close()
    return render_template("admin/activity.html", logs=rows)


@app.route("/admin/homepage-builder")
@login_required
def admin_homepage_builder():
    sections = get_homepage_sections()
    return render_template("admin/homepage_builder.html", sections=sections)


@app.route("/admin/homepage-builder/<key>/toggle", methods=["POST"])
@login_required
def admin_homepage_toggle(key):
    conn = get_db()
    row = conn.execute("SELECT visible FROM homepage_sections WHERE key = ?", (key,)).fetchone()
    if row:
        conn.execute("UPDATE homepage_sections SET visible = ? WHERE key = ?", (0 if row["visible"] else 1, key))
        conn.commit()
    conn.close()
    return redirect(url_for("admin_homepage_builder"))


@app.route("/admin/homepage-builder/<key>/move", methods=["POST"])
@login_required
def admin_homepage_move(key):
    direction = request.form.get("direction", "up")
    conn = get_db()
    sections = conn.execute("SELECT * FROM homepage_sections ORDER BY sort_order").fetchall()
    keys = [s["key"] for s in sections]
    if key in keys:
        idx = keys.index(key)
        swap_with = idx - 1 if direction == "up" else idx + 1
        if 0 <= swap_with < len(keys):
            a, b = sections[idx], sections[swap_with]
            conn.execute("UPDATE homepage_sections SET sort_order = ? WHERE key = ?", (b["sort_order"], a["key"]))
            conn.execute("UPDATE homepage_sections SET sort_order = ? WHERE key = ?", (a["sort_order"], b["key"]))
            conn.commit()
    conn.close()
    return redirect(url_for("admin_homepage_builder"))


THEME_FONT_CHOICES = ["Rajdhani", "Poppins", "Oswald", "Playfair Display", "Merriweather"]
THEME_BODY_FONT_CHOICES = ["Karla", "Inter", "Lato", "Nunito", "Source Sans 3"]


@app.route("/admin/theme", methods=["GET", "POST"])
@login_required
def admin_theme():
    if request.method == "POST":
        conn = get_db()
        for key in ["theme_primary_color", "theme_accent_color", "theme_font_display", "theme_font_body"]:
            value = request.form.get(key, "").strip()
            if value:
                conn.execute(
                    "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (key, value),
                )
        conn.commit()
        conn.close()
        log_activity(session.get("admin_username", "admin"), "Updated theme")
        flash("Theme updated.", "success")
        return redirect(url_for("admin_theme"))

    return render_template(
        "admin/theme.html", settings=get_settings(),
        font_choices=THEME_FONT_CHOICES, body_font_choices=THEME_BODY_FONT_CHOICES,
    )


@app.errorhandler(404)
def not_found(e):
    return render_template("404.html"), 404


@app.errorhandler(400)
def bad_request(e):
    return render_template("400.html"), 400


if __name__ == "__main__":
    debug_mode = os.environ.get("FLASK_DEBUG", "0") == "1"
    port = int(os.environ.get("PORT", 5000))
    app.run(debug=debug_mode, host="127.0.0.1", port=port)
