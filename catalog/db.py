"""
Database setup for the Catalog Service.

Creates the books table and fills it with the initial books. Every
catalog replica runs this on its own database file.
"""

import os
import sqlite3
import time
import uuid
from contextlib import closing
from pathlib import Path

DB_PATH = Path( os.getenv("CATALOG_DB_PATH", "catalog/data/catalog.db"))

INITIAL_BOOKS = [
    (1, "How to get a good grade in DOS in 40 minutes a day", "distributed systems", 50.0, 5),
    (2, "RPCs for Noobs",  "distributed systems", 50.0, 5),
    (3, "Xen and the Art of Surviving Undergraduate School", "undergraduate school", 40.0, 5),
    (4, "Cooking for the Impatient Undergrad","undergraduate school", 30.0, 5),
    # Lab 2 books.
    (5, "How to finish Project 3 on time", "distributed systems", 40.0, 5),
    (6, "Why theory classes are so hard.", "undergraduate school", 35.0, 5),
    (7, "Spring in the Pioneer Valley", "undergraduate school", 25.0, 5)
]


def new_db_id():
    """
    Create the ID of a new database file.

    It starts with the creation time, so the ID of a newer database sorts
    after the ID of an older one. A backup uses this to recognize a primary
    whose database was rebuilt. The random part only avoids ties.

    Returns:
        str: e.g. "1797451200123456789-3f9c2a1b".
    """
    return f"{time.time_ns():019d}-{uuid.uuid4().hex[:8]}"


def init_db():
    """
    Create the tables if needed and add any missing initial books.

    Existing rows are never overwritten, so a restart keeps the current
    prices and stock. The database ID is created once and then kept.
    """
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)

    with closing(sqlite3.connect(DB_PATH)) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS books (
                id INTEGER PRIMARY KEY,
                title TEXT NOT NULL,
                topic TEXT NOT NULL,
                price REAL NOT NULL CHECK(price >= 0),
                quantity INTEGER NOT NULL CHECK(quantity >= 0),
                version INTEGER NOT NULL DEFAULT 0,
                source TEXT NOT NULL DEFAULT ''
            )
        """)

        # A Lab 1 database has no version or source column. Adding them
        # keeps all the data, so this upgrade is safe to do automatically.
        columns = [row[1] for row in conn.execute("PRAGMA table_info(books)")]
        for column, definition in (
            ("version", "INTEGER NOT NULL DEFAULT 0"),
            ("source", "TEXT NOT NULL DEFAULT ''"),
        ):
            if column not in columns:
                conn.execute(f"ALTER TABLE books ADD COLUMN {column} {definition}")
                print(f"[CATALOG] Added {column} column to an old database.", flush=True)

        conn.execute(
            "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT OR IGNORE INTO meta (key, value) VALUES ('db_id', ?)",
            (new_db_id(),)
        )

        conn.executemany("""
            INSERT OR IGNORE INTO books
            (id, title, topic, price, quantity)
            VALUES (?, ?, ?, ?, ?)
        """, INITIAL_BOOKS)

        conn.commit()

    print("[CATALOG] Database initialized successfully.")


if __name__ == "__main__":
    init_db()
