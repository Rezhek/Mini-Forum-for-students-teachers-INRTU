from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path

from sqlalchemy import URL, create_engine, event, func, inspect, select, update
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from app.config import config
from app.models import Base, Category, Post, ProfileRequest, Role, User


@lru_cache(maxsize=1)
def get_engine(url):
    path = url.removeprefix("sqlite:///")
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(
        URL.create("sqlite", database=path),
        connect_args={"timeout": 10},
        poolclass=NullPool,
    )

    @event.listens_for(engine, "connect")
    def configure(connection, _):
        connection.execute("PRAGMA foreign_keys = ON")
        # Встроенный lower в SQLite не учитывает регистр кириллицы.
        connection.create_function("casefold", 1, str.casefold)

    return engine


@contextmanager
def database(write=False):
    # Сессия закрывается и откатывает незавершённую запись при ошибке.
    with Session(
        get_engine(config.DATABASE_URL), expire_on_commit=False
    ) as db:
        if write:
            # Сначала блокируем запись, затем проверяем условия.
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        yield db
        if write:
            db.commit()


def init_db():
    with database(True) as db:
        conn = db.connection()
        first_start = not inspect(conn).has_table("categories")
        Base.metadata.create_all(conn)
        # create_all не добавляет столбцы в уже существующие таблицы.
        columns = inspect(conn).get_columns("posts")
        if not any(c["name"] == "is_first_post" for c in columns):
            conn.exec_driver_sql(
                "ALTER TABLE posts ADD COLUMN is_first_post "
                "INTEGER NOT NULL DEFAULT 0"
            )
            first_ids = select(func.min(Post.id)).group_by(Post.topic_id)
            db.execute(
                update(Post)
                .where(Post.id.in_(first_ids))
                .values(is_first_post=1)
            )

        # В старой базе таблицы могут быть созданы без индексов.
        for table in Base.metadata.tables.values():
            for index in table.indexes:
                index.create(conn, checkfirst=True)

        roles = set(db.scalars(select(Role.name)))
        for name in ("student", "teacher", "admin"):
            if name not in roles:
                db.add(Role(name=name))
        if first_start:
            categories = [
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
            ]
            for title, description in categories:
                db.add(Category(title=title, description=description))


def empty_forum(db):
    return db.scalar(select(User.id).limit(1)) is None


def profile_exists(db, profile_type, values, exclude_id=0):
    field = "group_name" if profile_type == "student" else "position"
    # Дубликат может быть и среди ещё не рассмотренных заявок.
    for model in (User, ProfileRequest):
        query = select(model.id)
        if model is User:
            query = query.where(User.id != exclude_id)
        else:
            query = query.where(
                model.user_id != exclude_id,
                model.status == "pending",
                model.profile_type == profile_type,
            )
        for key in ("full_name", "institute", field):
            column = func.trim(func.coalesce(getattr(model, key), ""))
            query = query.where(
                func.casefold(column) == values[key].casefold()
            )
        if db.scalar(query.limit(1)) is not None:
            return True
    return False
