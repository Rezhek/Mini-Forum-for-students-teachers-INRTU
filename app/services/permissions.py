import hashlib

from fastapi import HTTPException, Request, status

from app.database import database

COOKIE_NAME = "forum_session"


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def hash_password(password: str) -> str:
    with database() as db:
        salt = db.execute("SELECT hex(randomblob(16))").fetchone()[0]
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
        token = db.execute("SELECT hex(randomblob(32))").fetchone()[0]
        db.execute("DELETE FROM sessions WHERE expires <= CURRENT_TIMESTAMP")
        db.execute(
            "INSERT INTO sessions VALUES (?, ?, datetime('now','+7 days'))",
            (digest(token), user_id),
        )
    response.set_cookie(
        COOKIE_NAME, token, httponly=True, samesite="lax", max_age=604800
    )


def get_current_user(request: Request) -> dict | None:
    token = request.cookies.get(COOKIE_NAME)
    if not token:
        return None
    with database() as db:
        row = db.execute(
            """
            SELECT u.id, username, role_id, r.name AS role_name,
                is_verified, is_owner,
                full_name, display_name,
                CASE WHEN mute_until > CURRENT_TIMESTAMP THEN mute_until END
                AS mute_until,
                CASE WHEN mute_until > CURRENT_TIMESTAMP THEN mute_reason END
                AS mute_reason
            FROM sessions s JOIN users u ON u.id=s.user_id
            JOIN roles r ON r.id=u.role_id
            WHERE token_hash=? AND expires > CURRENT_TIMESTAMP
            """,
            (digest(token),),
        ).fetchone()
        return dict(row) if row else None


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
