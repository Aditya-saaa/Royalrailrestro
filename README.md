# Royal Rail Restro — Website + Ordering System + Full Admin Platform

Full-stack site for Royal Rail Restro (Gewalbigha, Gaya, Bihar) — online
ordering, table reservations, a gallery, customer accounts, and a complete
admin platform (kitchen view, analytics, CMS, theme editor, and more).

**Stack:** Flask + PostgreSQL (Neon) + Cloudinary. No local database file
and no local file storage — both live in managed cloud services, which is
what makes this deployable on Render (or any host with an ephemeral/
read-only filesystem) without losing data on every restart or deploy.

## Required environment variables

The app will not start without these three:

| Variable | Where to get it |
|---|---|
| `DATABASE_URL` | Neon dashboard → your project → Connection Details. Must include `?sslmode=require`. |
| `CLOUDINARY_CLOUD_NAME` | Cloudinary dashboard → Account Details. |
| `CLOUDINARY_API_KEY` | Same page. |
| `CLOUDINARY_API_SECRET` | Same page. |

See `.env.example` for the full list including optional ones (`SECRET_KEY`,
`ADMIN_INITIAL_PASSWORD`, `FORCE_HTTPS`, `FLASK_DEBUG`, `PORT`).

## Run it locally

```bash
pip install -r requirements.txt
export DATABASE_URL="postgresql://user:password@host.neon.tech/dbname?sslmode=require"
export CLOUDINARY_CLOUD_NAME="your-cloud-name"
export CLOUDINARY_API_KEY="your-api-key"
export CLOUDINARY_API_SECRET="your-api-secret"
python app.py
```

Open **http://localhost:5000**. On first run, the app connects to your Neon
database and creates every table automatically (`init_db()` runs at import
time — no separate migration command to remember, and this also means it
works correctly under `gunicorn app:app`, not just `python app.py`).

A starter menu (33 dishes) and a random admin password are also created on
first run — the password prints once to your terminal, so scroll back and
save it.

## Admin dashboard

Visit **http://localhost:5000/admin/login** — username `admin`, password
from the terminal on first run (or set `ADMIN_INITIAL_PASSWORD` beforehand
to choose your own). Change it anytime from **Admin → Change Password**.

## What changed in this migration

Nothing about the UI, routes, features, or business logic changed — this
was purely a storage-layer swap, done in two independent halves:

### Database: SQLite → PostgreSQL (Neon)

- `db.py` was rewritten around SQLAlchemy Core, connecting via `DATABASE_URL`.
- All 14 tables (menu_items, orders, order_items, customers, admin_users,
  settings, feature_flags, gallery_images, reservations, messages,
  activity_log, events, seo_meta, homepage_sections) are defined as
  SQLAlchemy `Table` objects and created automatically with
  `metadata.create_all()` — no manual schema step, no Alembic migration
  files to run by hand.
- **`app.py`'s ~70 query call sites were deliberately left untouched.**
  Rather than rewrite every `conn.execute(sql, params)` / `row["col"]` /
  `cur.lastrowid` call across the whole app (and risk introducing a mistake
  in business logic that was explicitly not supposed to change), `db.py`
  provides a thin compatibility layer that preserves that exact sqlite3-style
  interface while running on SQLAlchemy + psycopg2 underneath. Only the
  engine changed; the query logic reads identically to before.
- A handful of small, necessary adjustments where SQLite and Postgres
  genuinely behave differently:
  - **`RETURNING id`** added to the three `INSERT` statements that read
    back `cursor.lastrowid` (new order, new reservation, new customer
    signup) — SQLite populates `lastrowid` automatically; Postgres via
    psycopg2 requires it explicitly, or the app would silently break on
    order/reservation/signup creation.
  - **`ILIKE` instead of `LIKE`** in the admin customer search — SQLite's
    `LIKE` is case-insensitive for ASCII by default, Postgres's isn't.
    Without this, searching "sunita" would stop finding "Sunita Devi".
  - Boolean-style columns (`is_veg`, `is_available`, `enabled`, `visible`,
    etc.) are modeled as `Integer`, not native `Boolean` — the app passes
    plain `0`/`1` for these throughout, and Postgres (unlike SQLite)
    doesn't implicitly coerce integers to booleans. Keeping them as
    `Integer` preserves the exact existing behavior everywhere those
    values are checked, assigned, or toggled.
  - Verified compatible without changes: `substr()`, `ON CONFLICT ... DO
    UPDATE SET x = excluded.x` upserts, `GROUP BY <alias>`, `COALESCE`,
    foreign keys, and every other query pattern already in use.

### File storage: local disk (`static/uploads/`) → Cloudinary

- New `storage.py` module wraps the Cloudinary SDK with three functions:
  `upload_image()`, `upload_video()`, `delete_asset()`. All three catch
  every exception internally and return a clear "didn't work" signal
  (`None, None`) rather than raising — a Cloudinary hiccup degrades the one
  admin action that triggered it (with a flash message), not the whole site.
- Every upload path (menu item photos, gallery photos, event photos, logo,
  hero image, hero video) now calls `storage.upload_image()` /
  `upload_video()` and stores the returned `secure_url` **and**
  `public_id` — the URL is what templates render directly; the public_id
  is what lets old assets be found and deleted later.
- **Old assets are deleted automatically when replaced or removed** — every
  upload path fetches the previous `public_id` before saving the new one,
  and calls `storage.delete_asset()` on it. This is done *after* the
  database commit succeeds, never before — so if anything fails partway
  through, you're left with an orphaned Cloudinary file at worst, never a
  menu item or setting pointing at a photo that no longer exists.
- Deleting a menu item or gallery photo now also deletes its Cloudinary
  asset (gallery already did; menu-item deletion previously left the photo
  orphaned in local storage even before this migration — that gap is
  closed now).
- Uploads are validated by extension before ever reaching Cloudinary
  (images: png/jpg/jpeg/webp/gif; hero video: mp4/webm/mov) — matching the
  validation the local-storage version already had.
- Templates were updated to render the stored value directly as an `<img
  src="...">` / video URL instead of wrapping it in
  `url_for('static', filename=...)`, since the value is now a full
  Cloudinary URL, not a relative local path.

### What was already there and didn't need to change

Debug mode off by default, CSRF tokens on every form, hashed passwords, no
hardcoded secrets, `init_db()` running at import time (not just under
`python app.py`) — all from an earlier production-hardening pass, all still
in place and unaffected by this migration.

## Deploying on Render

1. Create a **Neon** Postgres database, copy its connection string.
2. Create a **Cloudinary** account (free tier is enough to start), copy the
   cloud name, API key, and API secret from the dashboard.
3. On Render, create a **Web Service** from this repo:
   - Build command: `pip install -r requirements.txt`
   - Start command: `gunicorn -w 4 -b 0.0.0.0:$PORT app:app`
4. Add environment variables in Render's dashboard: `DATABASE_URL`,
   `CLOUDINARY_CLOUD_NAME`, `CLOUDINARY_API_KEY`, `CLOUDINARY_API_SECRET`,
   `SECRET_KEY` (generate with `python3 -c "import secrets;
   print(secrets.token_hex(32))"`), and `FORCE_HTTPS=1` (Render terminates
   HTTPS for you). Optionally `ADMIN_INITIAL_PASSWORD`.
5. Deploy. First boot creates every table and seeds the starter menu +
   admin account automatically — nothing to run by hand.

Because the database and file storage both live outside the container, this
works correctly with Render's ephemeral filesystem: redeploys, restarts,
and scaling to multiple instances no longer lose data or uploaded photos
the way a local SQLite file / local `static/uploads/` folder would have.

## Honest testing note

This migration was built and reviewed in a sandboxed environment with no
network access — meaning `pip install` for SQLAlchemy/psycopg2/cloudinary
wasn't possible here, and neither was connecting to a real Neon database or
Cloudinary account to run it end-to-end. What *was* done: careful manual
review of every query against Postgres semantics (see the list of specific
fixes above), full Python syntax validation, and isolated logic testing of
the SQL-translation layer in `db.py` (placeholder conversion, the `Row`
wrapper, URL normalization) using plain Python with no database involved.

**Before you trust this in production, please do a real smoke test** with
your actual Neon + Cloudinary credentials: sign up, place an order, upload
a menu photo, submit a reservation, check the admin dashboard. Everything
above was built to be correct on inspection, but "reviewed carefully" and
"tested against a live database" are different things, and only the second
one is fully conclusive.

## Good next steps

- Swap the seed menu for the real one (Admin → Menu).
- Add real photos via Admin → Gallery / Menu / Settings.
- Hook up a real payment gateway (Razorpay/UPI deep link) — "COD/UPI" at
  checkout is currently just a label; no money moves through the site.
- Add SMS/email notifications for orders and reservations.
- Add rate-limiting on `/admin/login` and `/login`.
- Consider Alembic if the schema needs versioned migrations later —
  `metadata.create_all()` is create-only and won't alter existing tables,
  so future column changes would need a manual `ALTER TABLE` or a proper
  migration tool.

## Project structure

```
app.py                       All routes, CSRF, security config, upload orchestration
db.py                        PostgreSQL schema (SQLAlchemy), seed data, sqlite3-compatible query layer
storage.py                   Cloudinary upload/delete helpers
templates/                   Jinja templates (public pages + templates/admin/)
static/css/style.css         Design system (theme-adjustable via CSS variables)
static/js/main.js            Qty steppers, nav toggle, flash auto-dismiss
.env.example                 Every environment variable, documented
requirements.txt             Flask, gunicorn, SQLAlchemy, psycopg2-binary, cloudinary
```
