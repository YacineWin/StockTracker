import os
import time
from contextlib import contextmanager

import psycopg2
import psycopg2.extras
from flask import Flask, abort, flash, redirect, render_template, request, url_for

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "dev-only-change-me")

# All configuration comes from environment variables (set in .env / docker-compose)
DB_CONFIG = {
    "dbname": os.environ["POSTGRES_DB"],
    "user": os.environ["POSTGRES_USER"],
    "password": os.environ["POSTGRES_PASSWORD"],
    "host": os.environ.get("POSTGRES_HOST", "db"),
    "port": os.environ.get("POSTGRES_PORT", "5432"),
}
LOW_STOCK_THRESHOLD = int(os.environ.get("LOW_STOCK_THRESHOLD", "5"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS products (
    id          SERIAL PRIMARY KEY,
    name        VARCHAR(100) NOT NULL UNIQUE,
    sku         VARCHAR(50),
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS stock_movements (
    id             SERIAL PRIMARY KEY,
    product_id     INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
    movement_type  VARCHAR(3) NOT NULL CHECK (movement_type IN ('IN', 'OUT')),
    quantity       INTEGER NOT NULL CHECK (quantity > 0),
    note           VARCHAR(200),
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""


@contextmanager
def get_cursor():
    """Open a connection, commit on success, roll back on error, always close."""
    conn = psycopg2.connect(**DB_CONFIG)
    try:
        with conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                yield cur
    finally:
        conn.close()


def init_db(retries=15, delay=2):
    """Create tables if missing. Retries because the DB may still be starting."""
    for attempt in range(1, retries + 1):
        try:
            with get_cursor() as cur:
                cur.execute(SCHEMA)
            print("Database ready", flush=True)
            return
        except psycopg2.OperationalError as exc:
            print(f"DB not ready ({attempt}/{retries}): {exc}", flush=True)
            time.sleep(delay)
    raise RuntimeError("Could not connect to the database")


def current_stock(cur, product_id):
    cur.execute(
        """
        SELECT COALESCE(SUM(CASE WHEN movement_type = 'IN' THEN quantity
                                 ELSE -quantity END), 0) AS stock
        FROM stock_movements WHERE product_id = %s
        """,
        (product_id,),
    )
    return cur.fetchone()["stock"]


@app.route("/")
def index():
    with get_cursor() as cur:
        cur.execute(
            """
            SELECT p.id, p.name, p.sku,
                   COALESCE(SUM(CASE WHEN m.movement_type = 'IN' THEN m.quantity
                                     ELSE -m.quantity END), 0) AS stock
            FROM products p
            LEFT JOIN stock_movements m ON m.product_id = p.id
            GROUP BY p.id
            ORDER BY p.name
            """
        )
        products = cur.fetchall()
    return render_template("index.html", products=products, threshold=LOW_STOCK_THRESHOLD)


@app.route("/products/new", methods=["GET", "POST"])
def new_product():
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        sku = request.form.get("sku", "").strip() or None
        if not name:
            flash("Product name is required.", "error")
            return redirect(url_for("new_product"))
        try:
            with get_cursor() as cur:
                cur.execute("INSERT INTO products (name, sku) VALUES (%s, %s)", (name, sku))
        except psycopg2.errors.UniqueViolation:
            flash(f"A product named '{name}' already exists.", "error")
            return redirect(url_for("new_product"))
        flash(f"Product '{name}' added.", "success")
        return redirect(url_for("index"))
    return render_template("product_form.html")


@app.route("/products/<int:product_id>/delete", methods=["POST"])
def delete_product(product_id):
    with get_cursor() as cur:
        cur.execute("DELETE FROM products WHERE id = %s", (product_id,))
    flash("Product deleted.", "success")
    return redirect(url_for("index"))


@app.route("/products/<int:product_id>/movement", methods=["GET", "POST"])
def add_movement(product_id):
    if request.method == "POST":
        movement_type = request.form.get("movement_type", "")
        note = request.form.get("note", "").strip()[:200] or None
        try:
            quantity = int(request.form.get("quantity", ""))
        except ValueError:
            quantity = 0

        if movement_type not in ("IN", "OUT") or quantity <= 0:
            flash("Choose IN or OUT and enter a quantity greater than 0.", "error")
            return redirect(url_for("add_movement", product_id=product_id))

        with get_cursor() as cur:
            # Lock the product row so two simultaneous OUT requests can't
            # both pass the stock check and push the stock below zero.
            cur.execute("SELECT id FROM products WHERE id = %s FOR UPDATE", (product_id,))
            if cur.fetchone() is None:
                abort(404)

            if movement_type == "OUT" and current_stock(cur, product_id) < quantity:
                flash("Not enough stock for this withdrawal.", "error")
                return redirect(url_for("add_movement", product_id=product_id))

            cur.execute(
                """
                INSERT INTO stock_movements (product_id, movement_type, quantity, note)
                VALUES (%s, %s, %s, %s)
                """,
                (product_id, movement_type, quantity, note),
            )
        flash("Movement recorded.", "success")
        return redirect(url_for("index"))

    with get_cursor() as cur:
        cur.execute("SELECT id, name FROM products WHERE id = %s", (product_id,))
        product = cur.fetchone()
        if product is None:
            abort(404)
        stock = current_stock(cur, product_id)
    return render_template("movement_form.html", product=product, stock=stock)


@app.route("/history")
def history():
    with get_cursor() as cur:
        cur.execute(
            """
            SELECT m.id, p.name, m.movement_type, m.quantity, m.note, m.created_at
            FROM stock_movements m
            JOIN products p ON p.id = m.product_id
            ORDER BY m.created_at DESC, m.id DESC
            LIMIT 200
            """
        )
        movements = cur.fetchall()
    return render_template("history.html", movements=movements)


@app.route("/health")
def health():
    """Used by Docker healthchecks: 200 if the app can reach the database."""
    try:
        with get_cursor() as cur:
            cur.execute("SELECT 1")
        return {"status": "ok"}, 200
    except Exception:
        return {"status": "database unavailable"}, 503


init_db()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)