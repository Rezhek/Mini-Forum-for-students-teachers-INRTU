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
    # После завершения транзакции закрываем соединение.
    def __exit__(self, *args):
        try:
            return super().__exit__(*args)
        finally:
            self.close()


def database(write=False) -> sqlite3.Connection:
    conn = sqlite3.connect(get_db_path(), timeout=10, factory=Connection)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        if write:
            conn.execute("BEGIN IMMEDIATE")
    except sqlite3.Error:
        conn.close()
        raise
    return conn


def init_db() -> None:
    with database(True) as conn:
        cursor = conn.cursor()
        first_start = not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE "
            "type='table' AND name='categories'"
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
                full_name TEXT,
                group_name TEXT,
                position TEXT,
                institute TEXT,
                irnitu_url TEXT,
                display_name TEXT,
                is_verified INTEGER NOT NULL DEFAULT 0,
                is_owner INTEGER NOT NULL DEFAULT 0,
                mute_until TEXT,
                mute_reason TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (role_id) REFERENCES roles (id)
            );
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS categories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL UNIQUE,
                description TEXT NOT NULL DEFAULT '',
                is_deleted INTEGER NOT NULL DEFAULT 0
            );
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS topics (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                category_id INTEGER NOT NULL,
                author_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                is_closed INTEGER NOT NULL DEFAULT 0,
                is_hidden INTEGER NOT NULL DEFAULT 0,
                is_deleted INTEGER NOT NULL DEFAULT 0,
                needs_review INTEGER NOT NULL DEFAULT 0,
                review_reason TEXT DEFAULT '',
                pending_edit TEXT,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
                edited_at TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (category_id) REFERENCES categories (id)
                ON DELETE CASCADE,
                FOREIGN KEY (author_id) REFERENCES users (id)
            );
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS posts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                topic_id INTEGER NOT NULL,
                author_id INTEGER NOT NULL,
                content TEXT NOT NULL,
                is_first_post INTEGER NOT NULL DEFAULT 0,
                is_hidden INTEGER NOT NULL DEFAULT 0,
                is_deleted INTEGER NOT NULL DEFAULT 0,
                needs_review INTEGER NOT NULL DEFAULT 0,
                review_reason TEXT DEFAULT '',
                pending_edit TEXT,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
                edited_at TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (topic_id) REFERENCES topics (id)
                ON DELETE CASCADE,
                FOREIGN KEY (author_id) REFERENCES users (id)
            );
        """)
        # В старой базе каждая тема начиналась с обязательного сообщения.
        if "is_first_post" not in {
            row["name"] for row in conn.execute("PRAGMA table_info(posts)")
        }:
            conn.execute(
                "ALTER TABLE posts ADD COLUMN is_first_post "
                "INTEGER NOT NULL DEFAULT 0"
            )
            conn.execute("""
                UPDATE posts SET is_first_post=1
                WHERE id IN (SELECT MIN(id) FROM posts GROUP BY topic_id)
            """)

        cursor.executemany(
            "INSERT OR IGNORE INTO roles (name) VALUES (?);",
            [("student",), ("teacher",), ("admin",)],
        )

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS sessions (
                token_hash TEXT PRIMARY KEY, user_id INTEGER
                REFERENCES users(id),
                expires TEXT NOT NULL)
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

        if first_start:
            cursor.executemany(
                "INSERT INTO categories (title, description) VALUES (?, ?)",
                [
                    ("Объявления", "Новости и важные объявления."),
                    (
                        "Вопросы преподавателям",
                        "Вопросы по предметам и заданиям.",
                    ),
                    ("Расписание и сессия", "Занятия, зачёты и экзамены."),
                    (
                        "Студенческая жизнь",
                        "Мероприятия и жизнь университета.",
                    ),
                    ("Учебный процесс", "Обсуждение учёбы."),
                    ("Прочее", "Другие вопросы."),
                ],
            )

        for sql in [
            "CREATE INDEX IF NOT EXISTS idx_profile_requests_status "
            "ON profile_requests (status, created_at);",
            "CREATE INDEX IF NOT EXISTS idx_profile_requests_user "
            "ON profile_requests (user_id, created_at);",
            "CREATE INDEX IF NOT EXISTS idx_topics_category "
            "ON topics (category_id, created_at);",
            "CREATE INDEX IF NOT EXISTS idx_posts_topic "
            "ON posts (topic_id, created_at);",
            "CREATE INDEX IF NOT EXISTS idx_posts_review "
            "ON posts (needs_review, is_hidden, is_deleted);",
            "CREATE INDEX IF NOT EXISTS idx_topics_review "
            "ON topics (needs_review, is_hidden, is_deleted);",
        ]:
            cursor.execute(sql)


def empty_forum(db):
    return not db.execute("SELECT 1 FROM users LIMIT 1").fetchone()


def profile_exists(db, profile_type, values, exclude_id=0):
    # Сравниваем и подтверждённые анкеты, и заявки, ожидающие решения.
    db.create_function("lower", 1, str.casefold)
    field = "group_name" if profile_type == "student" else "position"
    return (
        db.execute(
            f"""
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
            """,
            (
                exclude_id,
                profile_type,
                exclude_id,
                values["full_name"],
                values["institute"],
                values[field],
            ),
        ).fetchone()
        is not None
    )


def rows(db, sql, args=()):
    return [dict(row) for row in db.execute(sql, args)]
