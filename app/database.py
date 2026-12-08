import os
import sqlite3
from app.config import config


def get_db_path() -> str:
    db_path = config.DATABASE_URL
    if db_path.startswith("sqlite:///"):
        db_path = db_path.replace("sqlite:///", "", 1)

    folder = os.path.dirname(db_path)
    if folder:
        os.makedirs(folder, exist_ok=True)

    return db_path


def get_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(get_db_path())
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def init_db() -> None:
    conn = get_connection()
    try:
        conn.commit()
    finally:
        conn.close()