"""
Database setup for the Order Service.

Creates the orders table. Lab 2 runs two order replicas that copy their
orders to each other, so an order ID is a UUID: two replicas can create
orders at the same time without ever picking the same ID.
"""

import os
import sqlite3
from contextlib import closing
from pathlib import Path

DB_PATH = Path( os.getenv("ORDER_DB_PATH", "order/data/orders.db"))


class OldSchemaError(RuntimeError):
    """Raised when the database still uses the Lab 1 integer order IDs."""


def init_db():
    """
    Create the orders table if needed.

    Raises:
        OldSchemaError: if the file holds a Lab 1 table with integer IDs.
            It is not migrated or deleted automatically, because those
            orders cannot be matched with the other replica's orders.
    """
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)

    with closing(sqlite3.connect(DB_PATH)) as conn:
        columns = {
            row[1]: row[2].upper()
            for row in conn.execute("PRAGMA table_info(orders)")
        }

        if columns and columns.get("id") != "TEXT":
            raise OldSchemaError(
                f"[ORDER] {DB_PATH} uses the Lab 1 orders table with integer "
                f"IDs. Lab 2 needs TEXT UUID IDs. Move or delete this file "
                f"yourself, or set ORDER_DB_PATH to a new file."
            )

        conn.execute("""
            CREATE TABLE IF NOT EXISTS orders (
                id TEXT PRIMARY KEY,
                book_id INTEGER NOT NULL,
                book_title TEXT NOT NULL,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)

        conn.commit()

    print("[ORDER] Database initialized successfully.")


if __name__ == "__main__":
    init_db()
