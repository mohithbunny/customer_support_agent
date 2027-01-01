"""Build data/shop.db: a small, made-up online shop with one order per situation.

Run it again at any time to reset the data:  python setup_data.py
"""

import sqlite3
from contextlib import closing
from pathlib import Path

SHOP_DB = Path(__file__).parent / "data" / "shop.db"

# The sample data is frozen on this day, so return windows give the same answer whenever you run it.
DEMO_TODAY = "2026-12-26"

# The comments are shown to the model by local_tools.py.
SCHEMA = """
CREATE TABLE customers (customer_id TEXT PRIMARY KEY, name TEXT, email TEXT);
CREATE TABLE products (
    product_id TEXT PRIMARY KEY, name TEXT,
    category TEXT,       -- electronics, clothing, home or beauty
    final_sale INTEGER); -- 1 = final sale
CREATE TABLE orders (
    order_id INTEGER PRIMARY KEY, customer_id TEXT, order_date TEXT,
    status TEXT,          -- PROCESSING, SHIPPED or DELIVERED
    payment_status TEXT); -- PAID or PENDING
CREATE TABLE order_items (
    order_id INTEGER, line INTEGER, product_id TEXT, quantity INTEGER,
    unit_price REAL,      -- EUR
    PRIMARY KEY (order_id, line));
CREATE TABLE shipments (  -- no row until the order has shipped
    order_id INTEGER PRIMARY KEY, carrier TEXT, tracking_no TEXT, shipped_date TEXT,
    estimated_date TEXT, delivered_date TEXT, -- NULL until delivered
    last_scan TEXT);
"""

ROWS = {
    "customers": [
        ("C-1", "Asha Verma", "asha@mail.example"),
        ("C-2", "Tom Becker", "tom@mail.example"),
    ],
    "products": [
        ("P-10", "Wireless headphones", "electronics", 0),
        ("P-11", "Rain jacket", "clothing", 0),
        ("P-12", "Coffee machine", "home", 0),
        ("P-13", "Silk scarf (clearance)", "clothing", 1),
        ("P-14", "Desk lamp", "home", 0),
        ("P-15", "Face cream", "beauty", 0),
    ],
    "orders": [
        (1029, "C-1", "2026-06-10", "DELIVERED", "PAID"),
        (1031, "C-1", "2026-12-03", "SHIPPED", "PAID"),
        (1035, "C-1", "2026-12-14", "DELIVERED", "PAID"),
        (1038, "C-1", "2026-12-06", "DELIVERED", "PAID"),
        (1040, "C-2", "2026-12-15", "DELIVERED", "PAID"),
        (1042, "C-1", "2026-12-20", "SHIPPED", "PAID"),
        (1045, "C-1", "2026-12-25", "PROCESSING", "PAID"),
    ],
    "order_items": [
        (1029, 1, "P-12", 1, 189.00),  # out of the window, inside the 2 year warranty
        (1031, 1, "P-15", 2, 24.00),   # 14 days late: lost parcel
        (1035, 1, "P-13", 1, 35.00),   # final sale
        (1038, 1, "P-10", 1, 129.00),  # electronics, day 16 of 14: too late
        (1038, 2, "P-11", 2, 79.00),   # clothing, day 16 of 30: can be returned
        (1040, 1, "P-14", 1, 49.00),   # belongs to the other customer
        (1042, 1, "P-14", 1, 49.00),   # on its way, on time
        (1045, 1, "P-11", 1, 79.00),   # not shipped: can be cancelled
    ],
    "shipments": [
        (1029, "DHL", "DH-5512", "2026-06-12", "2026-06-15", "2026-06-15", "Delivered"),
        (1031, "Hermes", "HM-9034", "2026-12-05", "2026-12-12", None, "2026-12-08 Hanover sorting centre"),
        (1035, "DHL", "DH-7120", "2026-12-16", "2026-12-18", "2026-12-18", "Delivered"),
        (1038, "DHL", "DH-7044", "2026-12-08", "2026-12-10", "2026-12-10", "Delivered"),
        (1040, "DHL", "DH-7125", "2026-12-16", "2026-12-19", "2026-12-19", "Delivered"),
        (1042, "DHL", "DH-7201", "2026-12-22", "2026-12-29", None, "2026-12-25 Leipzig hub"),
    ],
}


def build(path: Path = SHOP_DB) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(SCHEMA)
        for table, rows in ROWS.items():
            db.executemany(f"INSERT INTO {table} VALUES ({','.join('?' * len(rows[0]))})", rows)
    return path


def add_customer(customer_id: str, name: str, email: str, path: Path = SHOP_DB) -> None:
    """Add someone who signed up, with their own copy of Asha's orders so there is something to ask about.

    Does nothing if the customer is already there. A real shop would start them without orders.
    """
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")  # nobody can take the same order numbers meanwhile
        if db.execute("SELECT 1 FROM customers WHERE customer_id = ?", (customer_id,)).fetchone():
            return
        db.execute("INSERT INTO customers VALUES (?, ?, ?)", (customer_id, name, email))
        first = db.execute("SELECT MAX(order_id) + 1 FROM orders").fetchone()[0]
        samples = [row for row in ROWS["orders"] if row[1] == "C-1"]
        new_id = {row[0]: first + i for i, row in enumerate(samples)}
        db.executemany("INSERT INTO orders VALUES (?, ?, ?, ?, ?)",
                       [(new_id[row[0]], customer_id, *row[2:]) for row in samples])
        for table in ("order_items", "shipments"):
            rows = [(new_id[row[0]], *row[1:]) for row in ROWS[table] if row[0] in new_id]
            db.executemany(f"INSERT INTO {table} VALUES ({','.join('?' * len(rows[0]))})", rows)


if __name__ == "__main__":
    print(f"Built {build()}")
