import hashlib
import secrets

from fastapi import HTTPException, Request, status
from sqlalchemy import delete, func, select
from sqlalchemy.orm import joinedload

from app.database import database
from app.models import LoginSession, User

COOKIE_NAME = "forum_session"


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    key = hashlib.pbkdf2_hmac(
        "sha256", password.encode(), salt.encode(), 600000
    )
    return salt + "$" + key.hex()


def verify_password(password: str, stored_hash: str) -> bool:
    # Старые пароли хранились без соли и разделителя «$».
    if "$" not in stored_hash:
        return digest(password) == stored_hash
    salt, expected = stored_hash.split("$", 1)
    key = hashlib.pbkdf2_hmac(
        "sha256", password.encode(), salt.encode(), 600000
    )
    return key.hex() == expected


def start_session(response, user_id):
    with database(True) as db:
        # В браузер отправляем токен, в базе оставляем только его хеш.
        token = secrets.token_hex(32)
        db.execute(
            delete(LoginSession).where(
                LoginSession.expires <= func.current_timestamp()
            )
        )
        db.add(
            LoginSession(
                token_hash=digest(token),
                user_id=user_id,
                expires=func.datetime("now", "+7 days"),
            )
        )
    response.set_cookie(
        COOKIE_NAME, token, httponly=True, samesite="lax", max_age=604800
    )


def get_current_user(request: Request) -> dict | None:
    token = request.cookies.get(COOKIE_NAME)
    if not token:
        return None
    with database() as db:
        session = db.scalar(
            select(LoginSession)
            .options(joinedload(LoginSession.user).joinedload(User.role))
            .where(
                LoginSession.token_hash == digest(token),
                LoginSession.expires > func.current_timestamp(),
            )
        )
        if not session or not session.user:
            return None
        user = session.user
        muted = user.muted
        return dict(
            id=user.id,
            username=user.username,
            role_id=user.role_id,
            role_name=user.role.name,
            is_verified=user.is_verified,
            is_owner=user.is_owner,
            full_name=user.full_name,
            display_name=user.display_name,
            mute_until=user.mute_until if muted else None,
            mute_reason=user.mute_reason if muted else None,
        )


def require_account(user):
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Необходимо войти в аккаунт",
        )
    return user


def require_verified_user(user):
    require_account(user)
    if user["role_name"] != "admin" and not user["is_verified"]:
        raise HTTPException(403, "Профиль ещё не подтверждён")
    return user


def require_writer(user):
    require_verified_user(user)
    if user["mute_until"]:
        raise HTTPException(
            403, "На время мута публикация и редактирование недоступны"
        )
    return user


def require_admin(request):
    user = require_account(get_current_user(request))
    if user["role_name"] != "admin":
        raise HTTPException(403, "Недостаточно прав")
    return user
