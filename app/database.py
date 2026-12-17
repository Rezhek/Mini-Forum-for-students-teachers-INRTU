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


class Connection(sqlite3.Connection):
    # При выходе из with SQLite завершает транзакцию, затем закрываем соединение.
    def __exit__(self, *args):
        try:
            return super().__exit__(*args)
        finally:
            self.close()


def get_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(get_db_path(), timeout=10, factory=Connection)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA busy_timeout = 10000;")
    return conn


def _get_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    rows = conn.execute(f"PRAGMA table_info({table_name});").fetchall()
    return {row["name"] for row in rows}


def _add_missing_columns(
    conn: sqlite3.Connection,
    table_name: str,
    columns: dict[str, str],
) -> None:
    existing_columns = _get_columns(conn, table_name)
    for column_name, column_definition in columns.items():
        if column_name not in existing_columns:
            conn.execute(
                f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_definition};"
            )


def init_db() -> None:
    conn = get_connection()
    try:
        cursor = conn.cursor()
        first_start = not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='categories'"
        ).fetchone()

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS roles (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE
            );
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                role_id INTEGER NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (role_id) REFERENCES roles (id)
            );
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS categories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL UNIQUE,
                description TEXT NOT NULL DEFAULT ''
            );
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS topics (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                category_id INTEGER NOT NULL,
                author_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                is_closed INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (category_id) REFERENCES categories (id) ON DELETE CASCADE,
                FOREIGN KEY (author_id) REFERENCES users (id)
            );
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS posts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                topic_id INTEGER NOT NULL,
                author_id INTEGER NOT NULL,
                content TEXT NOT NULL,
                is_hidden INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (topic_id) REFERENCES topics (id) ON DELETE CASCADE,
                FOREIGN KEY (author_id) REFERENCES users (id)
            );
        """)
        cursor.executemany(
            "INSERT OR IGNORE INTO roles (name) VALUES (?);",
            [("student",), ("teacher",), ("admin",)],
        )

        cursor.execute("""CREATE TABLE IF NOT EXISTS sessions (
            token_hash TEXT PRIMARY KEY, user_id INTEGER REFERENCES users(id),
            expires TEXT NOT NULL)""")
        for table in ("topics", "posts"):
            _add_missing_columns(conn, table, {"review_reason": "TEXT DEFAULT ''", "pending_edit": "TEXT"})

        # В старой базе убираем только незанятую роль.
        conn.execute("""DELETE FROM roles WHERE name='moderator'
                     AND NOT EXISTS (SELECT 1 FROM users WHERE role_id=roles.id)""")
        user_columns_before = _get_columns(conn, "users")
        _add_missing_columns(conn, "users", {
            "full_name": "TEXT",
            "group_name": "TEXT",
            "position": "TEXT",
            "institute": "TEXT",
            "irnitu_url": "TEXT",
            "display_name": "TEXT",
            "is_verified": "INTEGER NOT NULL DEFAULT 0",
            "mute_until": "TEXT",
            "mute_reason": "TEXT",
        })
        if "is_verified" not in user_columns_before:
            conn.execute("UPDATE users SET is_verified = 1;")

        _add_missing_columns(conn, "categories", {
            "is_deleted": "INTEGER NOT NULL DEFAULT 0",
        })
        _add_missing_columns(conn, "topics", {
            "is_deleted": "INTEGER NOT NULL DEFAULT 0",
            "is_hidden": "INTEGER NOT NULL DEFAULT 0",
            "needs_review": "INTEGER NOT NULL DEFAULT 0",
            "updated_at": "TEXT",
        })
        conn.execute("""
            UPDATE topics SET updated_at = created_at
            WHERE updated_at IS NULL OR updated_at = '';
        """)
        _add_missing_columns(conn, "posts", {
            "is_deleted": "INTEGER NOT NULL DEFAULT 0",
            "needs_review": "INTEGER NOT NULL DEFAULT 0",
            "updated_at": "TEXT",
        })
        conn.execute("""
            UPDATE posts SET updated_at = created_at
            WHERE updated_at IS NULL OR updated_at = '';
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS profile_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                request_type TEXT NOT NULL,
                profile_type TEXT NOT NULL DEFAULT 'student',
                full_name TEXT NOT NULL,
                group_name TEXT,
                position TEXT,
                institute TEXT NOT NULL,
                irnitu_url TEXT,
                display_name TEXT,
                status TEXT NOT NULL DEFAULT 'pending',
                reviewer_id INTEGER,
                review_reason TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                reviewed_at TEXT,
                FOREIGN KEY (user_id) REFERENCES users (id),
                FOREIGN KEY (reviewer_id) REFERENCES users (id)
            );
        """)

        # Backfill legacy rows only when the profile_type column is first added.
        profile_request_columns_before = _get_columns(conn, "profile_requests")
        if "profile_type" not in profile_request_columns_before:
            _add_missing_columns(conn, "profile_requests", {
                "profile_type": "TEXT NOT NULL DEFAULT 'student'",
            })
            conn.execute("""
                UPDATE profile_requests
                SET profile_type = CASE
                    WHEN group_name IS NOT NULL AND trim(group_name) != '' THEN 'student'
                    WHEN position IS NOT NULL AND trim(position) != '' THEN 'teacher'
                    ELSE 'student'
                END;
            """)

        # Скрываем пустой системный архив старой версии, не удаляя данные.
        if "is_system" in _get_columns(conn, "categories"):
            conn.execute("""UPDATE categories SET is_deleted=1, is_system=0
                         WHERE is_system=1 AND title='Архив'
                         AND NOT EXISTS (SELECT 1 FROM topics WHERE category_id=categories.id)""")
        if first_start:
            cursor.executemany("INSERT INTO categories (title, description) VALUES (?, ?)", [
                ("Объявления", "Новости и важные объявления."),
                ("Вопросы преподавателям", "Вопросы по предметам и заданиям."),
                ("Расписание и сессия", "Занятия, зачёты и экзамены."),
                ("Студенческая жизнь", "Мероприятия и жизнь университета."),
                ("Учебный процесс", "Обсуждение учёбы."),
                ("Прочее", "Другие вопросы."),
            ])

        for sql in [
            "CREATE INDEX IF NOT EXISTS idx_profile_requests_status ON profile_requests (status, created_at);",
            "CREATE INDEX IF NOT EXISTS idx_profile_requests_user ON profile_requests (user_id, created_at);",
            "CREATE INDEX IF NOT EXISTS idx_topics_category ON topics (category_id, created_at);",
            "CREATE INDEX IF NOT EXISTS idx_posts_topic ON posts (topic_id, created_at);",
            "CREATE INDEX IF NOT EXISTS idx_posts_review ON posts (needs_review, is_hidden, is_deleted);",
            "CREATE INDEX IF NOT EXISTS idx_topics_review ON topics (needs_review, is_hidden, is_deleted);",
        ]:
            cursor.execute(sql)

        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def database(write=False):
    conn = get_connection()
    if write:
        conn.execute("BEGIN IMMEDIATE")
    return conn


def profile_exists(db, profile_type, values, exclude_id=0):
    # Сравниваем и подтверждённые анкеты, и заявки, ожидающие решения.
    db.create_function("lower", 1, str.casefold)
    field = "group_name" if profile_type == "student" else "position"
    return db.execute(f"""
        SELECT 1 FROM (
            SELECT full_name, institute, {field} FROM users WHERE id != ?
            UNION ALL
            SELECT full_name, institute, {field} FROM profile_requests
            WHERE status='pending' AND profile_type=? AND user_id != ?
        )
        WHERE lower(trim(coalesce(full_name, ''))) = lower(?)
          AND lower(trim(coalesce(institute, ''))) = lower(?)
          AND lower(trim(coalesce({field}, ''))) = lower(?)
        LIMIT 1
    """, (exclude_id, profile_type, exclude_id, values["full_name"],
          values["institute"], values[field])).fetchone() is not None


def rows(db, sql, args=()):
    return [dict(row) for row in db.execute(sql, args)]
