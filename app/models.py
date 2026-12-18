from datetime import datetime, timezone

from sqlalchemy import Column, ForeignKey, Index, Integer, Text, func
from sqlalchemy.orm import DeclarativeBase, relationship


class Base(DeclarativeBase):
    pass


class Role(Base):
    __tablename__ = "roles"
    __table_args__ = {"sqlite_autoincrement": True}

    id = Column(Integer, primary_key=True)
    name = Column(Text, nullable=False, unique=True)


class User(Base):
    __tablename__ = "users"
    __table_args__ = {"sqlite_autoincrement": True}

    id = Column(Integer, primary_key=True)
    username = Column(Text, nullable=False, unique=True)
    password_hash = Column(Text, nullable=False)
    role_id = Column(ForeignKey("roles.id"), nullable=False)
    role = relationship(Role)
    full_name = Column(Text)
    group_name = Column(Text)
    position = Column(Text)
    institute = Column(Text)
    irnitu_url = Column(Text)
    display_name = Column(Text)
    is_verified = Column(Integer, nullable=False, server_default="0")
    is_owner = Column(Integer, nullable=False, server_default="0")
    mute_until = Column(Text)
    mute_reason = Column(Text)
    created_at = Column(
        Text, nullable=False, server_default=func.current_timestamp()
    )

    # Даты в существующей базе записаны в UTC с точностью до секунды.
    @property
    def muted(self):
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        return bool(self.mute_until and self.mute_until > now)


class LoginSession(Base):
    __tablename__ = "sessions"

    token_hash = Column(Text, primary_key=True)
    user_id = Column(ForeignKey("users.id"))
    user = relationship(User)
    expires = Column(Text, nullable=False)


class Category(Base):
    __tablename__ = "categories"
    __table_args__ = {"sqlite_autoincrement": True}

    id = Column(Integer, primary_key=True)
    title = Column(Text, nullable=False, unique=True)
    description = Column(Text, nullable=False, server_default="")
    is_deleted = Column(Integer, nullable=False, server_default="0")


# У темы и сообщения одинаковые правила модерации.
class Publication:
    id = Column(Integer, primary_key=True)
    author_id = Column(ForeignKey("users.id"), nullable=False)
    is_hidden = Column(Integer, nullable=False, server_default="0")
    is_deleted = Column(Integer, nullable=False, server_default="0")
    needs_review = Column(Integer, nullable=False, server_default="0")
    review_reason = Column(Text, server_default="")
    pending_edit = Column(Text)
    updated_at = Column(Text, server_default=func.current_timestamp())
    edited_at = Column(Text)
    created_at = Column(
        Text, nullable=False, server_default=func.current_timestamp()
    )


class Topic(Publication, Base):
    __tablename__ = "topics"
    __table_args__ = (
        Index("idx_topics_category", "category_id", "created_at"),
        Index("idx_topics_review", "needs_review", "is_hidden", "is_deleted"),
        {"sqlite_autoincrement": True},
    )

    category_id = Column(
        ForeignKey("categories.id", ondelete="CASCADE"), nullable=False
    )
    category = relationship(Category)
    author = relationship(User)
    title = Column(Text, nullable=False)
    is_closed = Column(Integer, nullable=False, server_default="0")


class Post(Publication, Base):
    __tablename__ = "posts"
    __table_args__ = (
        Index("idx_posts_topic", "topic_id", "created_at"),
        Index("idx_posts_review", "needs_review", "is_hidden", "is_deleted"),
        {"sqlite_autoincrement": True},
    )

    topic_id = Column(
        ForeignKey("topics.id", ondelete="CASCADE"), nullable=False
    )
    topic = relationship(Topic)
    author = relationship(User)
    content = Column(Text, nullable=False)
    is_first_post = Column(Integer, nullable=False, server_default="0")


class ProfileRequest(Base):
    __tablename__ = "profile_requests"
    __table_args__ = (
        Index("idx_profile_requests_status", "status", "created_at"),
        Index("idx_profile_requests_user", "user_id", "created_at"),
        {"sqlite_autoincrement": True},
    )

    id = Column(Integer, primary_key=True)
    user_id = Column(ForeignKey("users.id"), nullable=False)
    user = relationship(User, foreign_keys=[user_id])
    request_type = Column(Text, nullable=False)
    profile_type = Column(Text, nullable=False, server_default="student")
    full_name = Column(Text, nullable=False)
    group_name = Column(Text)
    position = Column(Text)
    institute = Column(Text, nullable=False)
    irnitu_url = Column(Text)
    display_name = Column(Text)
    status = Column(Text, nullable=False, server_default="pending")
    reviewer_id = Column(ForeignKey("users.id"))
    reviewer = relationship(User, foreign_keys=[reviewer_id])
    review_reason = Column(Text, nullable=False, server_default="")
    created_at = Column(
        Text, nullable=False, server_default=func.current_timestamp()
    )
    reviewed_at = Column(Text)
