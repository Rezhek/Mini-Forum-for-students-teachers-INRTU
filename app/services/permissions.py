import hashlib

from fastapi import HTTPException, Request, status

from app.database import get_connection

COOKIE_NAME = "user_id"


def hash_password(password: str) -> str:
    return hashlib.sha256(password.encode("utf-8")).hexdigest()


def verify_password(password: str, stored_hash: str) -> bool:
    return hash_password(password) == stored_hash


def get_current_user(request: Request) -> dict | None:
    user_id_str = request.cookies.get(COOKIE_NAME)
    if not user_id_str or not user_id_str.isdigit():
        return None

    conn = get_connection()
    try:
        row = conn.execute("""
            SELECT
                u.id, u.username, u.role_id, r.name AS role_name,
                u.is_banned, u.ban_reason, u.is_verified,
                u.full_name, u.display_name, u.avatar
            FROM users u
            JOIN roles r ON r.id = u.role_id
            WHERE u.id = ?
        """, (int(user_id_str),)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def require_active_user(user: dict | None) -> dict:
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Необходимо войти в аккаунт",
        )
    if user["is_banned"]:
        reason = user.get("ban_reason") or "причина не указана"
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Пользователь заблокирован: {reason}",
        )
    return user


def require_verified_user(user: dict | None) -> dict:
    active_user = require_active_user(user)
    if active_user["role_name"] not in ("admin", "moderator") and not active_user.get("is_verified"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Профиль ещё не подтверждён. Создание тем и сообщений пока недоступно.",
        )
    return active_user


def require_role(user: dict | None, allowed_roles: list[str]) -> dict:
    active_user = require_active_user(user)
    if active_user["role_name"] not in allowed_roles:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Недостаточно прав",
        )
    return active_user
