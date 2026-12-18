from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import RedirectResponse

from app.config import templates
from app.database import database, profile_exists, rows
from app.services.permissions import (
    COOKIE_NAME,
    digest,
    get_current_user,
    hash_password,
    require_account,
    require_verified_user,
    verify_password,
)

router = APIRouter(tags=["Профиль"])


@router.get("/profile")
def profile(request: Request):
    user = require_account(get_current_user(request))
    with database() as db:
        return profile_page(request, user, db)


def profile_page(
    request, user, db, error=None, form=None, password_error=None
):
    args = (user["id"],)
    current = dict(
        db.execute(
            """
            SELECT username, display_name, full_name,
            institute, group_name, position, irnitu_url, is_verified
            FROM users WHERE id=?
            """,
            args,
        ).fetchone()
    )
    topics = rows(
        db,
        """
        SELECT id, title, needs_review, is_hidden FROM topics
        WHERE author_id=? AND is_deleted=0 ORDER BY id DESC
        """,
        args,
    )
    # После проверки review_reason содержит только комментарий при отказе.
    rejections = rows(
        db,
        """
        SELECT title, CASE WHEN is_deleted THEN 'Тема'
            ELSE 'Правка заголовка' END AS kind,
        review_reason, updated_at FROM topics
        WHERE author_id=? AND needs_review=0 AND review_reason!=''
        UNION ALL
        SELECT t.title, CASE WHEN p.is_deleted THEN 'Сообщение'
            ELSE 'Правка сообщения' END,
        p.review_reason, p.updated_at FROM posts p JOIN topics t
            ON t.id=p.topic_id
        WHERE p.author_id=? AND p.needs_review=0 AND p.review_reason!=''
            AND t.is_deleted=0
        ORDER BY updated_at DESC LIMIT 5
        """,
        (user["id"], user["id"]),
    )
    latest = db.execute(
        """
        SELECT request_type, status, review_reason
        FROM profile_requests WHERE user_id=? ORDER BY id DESC LIMIT 1
        """,
        args,
    ).fetchone()
    return templates.TemplateResponse(
        request=request,
        name="profile.html",
        context={
            "user": user,
            "current": current,
            "form": form or current,
            "password_error": password_error,
            "topics": topics,
            "rejections": rejections,
            "latest": latest,
            "error": error,
        },
        status_code=400 if error or password_error else 200,
    )


@router.post("/profile")
def edit_profile(
    request: Request,
    display_name: str = Form(..., max_length=50),
    full_name: str | None = Form(None),
    institute: str | None = Form(None),
    group_name: str | None = Form(None),
    position: str | None = Form(None),
):
    user = require_verified_user(get_current_user(request))
    browser = "text/html" in request.headers.get("accept", "")
    with database(True) as db:
        current = db.execute(
            """
            SELECT username, display_name, full_name,
            institute, group_name, position, irnitu_url FROM users WHERE id=?
            """,
            (user["id"],),
        ).fetchone()
        is_admin = user["role_name"] == "admin"
        if (
            not is_admin
            and db.execute(
                "SELECT 1 FROM profile_requests WHERE "
                "user_id=? AND status='pending'",
                (user["id"],),
            ).fetchone()
        ):
            if browser:
                return RedirectResponse("/profile", status_code=303)
            raise HTTPException(409, "Уже есть заявка на проверке")

        teacher = bool(current["position"])
        profile_type = "teacher" if teacher else "student"
        field = "position" if teacher else "group_name"
        current = dict(current)
        current["display_name"] = (
            current["display_name"] or current["username"]
        )
        values = current.copy()
        values["display_name"] = display_name.strip()
        for name, value in (
            ("full_name", full_name),
            ("institute", institute),
            (field, position if teacher else group_name),
        ):
            if value is not None:
                values[name] = value.strip()

        error = None
        if (teacher and group_name) or (not teacher and position):
            error = "Поле не соответствует типу профиля."
        elif not all(
            values[key]
            for key in ("display_name", "full_name", "institute", field)
        ):
            error = "Заполните все обязательные поля."
        elif profile_exists(db, profile_type, values, user["id"]):
            error = (
                "Профиль с такими данными уже существует или ожидает проверки."
            )
        elif values == current:
            error = "Вы не изменили данные профиля."
        if error:
            if browser:
                return profile_page(request, user, db, error, values)
            raise HTTPException(400, error)

        values.update(user_id=user["id"], profile_type=profile_type)
        if is_admin:
            db.execute(
                """
                UPDATE users SET display_name=:display_name,
                    full_name=:full_name,
                institute=:institute, group_name=:group_name,
                    position=:position
                WHERE id=:user_id
                """,
                values,
            )
            # Старая заявка не должна перезаписать новые данные.
            db.execute(
                """
                UPDATE profile_requests SET status='cancelled',
                    reviewed_at=CURRENT_TIMESTAMP
                WHERE user_id=? AND request_type='edit' AND status='pending'
                """,
                (user["id"],),
            )
            if browser:
                return RedirectResponse("/profile?saved=1", status_code=303)
            return {"saved": True}

        cursor = db.execute(
            """
            INSERT INTO profile_requests(user_id, request_type, profile_type,
                full_name,
            group_name, position, institute, irnitu_url, display_name)
            VALUES(:user_id, 'edit', :profile_type, :full_name, :group_name,
                :position,
            :institute, :irnitu_url, :display_name)
            """,
            values,
        )
        if browser:
            return RedirectResponse("/profile", status_code=303)
        return {"request_id": cursor.lastrowid}


@router.post("/profile/password")
def change_password(
    request: Request,
    current_password: str = Form(...),
    new_password: str = Form(...),
    confirm_password: str = Form(...),
):
    user = require_account(get_current_user(request))
    with database() as db:
        stored = db.execute(
            "SELECT password_hash FROM users WHERE id=?", (user["id"],)
        ).fetchone()[0]

    error = None
    if not verify_password(current_password, stored):
        error = "Текущий пароль неверный."
    elif len(new_password) < 4:
        error = "Новый пароль должен содержать минимум 4 символа."
    elif new_password != confirm_password:
        error = "Новые пароли не совпадают."
    elif new_password == current_password:
        error = "Новый пароль совпадает с текущим."
    if error:
        if "text/html" in request.headers.get("accept", ""):
            with database() as db:
                return profile_page(request, user, db, password_error=error)
        raise HTTPException(400, error)

    new_hash = hash_password(new_password)
    with database(True) as db:
        if not db.execute(
            "UPDATE users SET password_hash=? WHERE id=? AND password_hash=?",
            (new_hash, user["id"], stored),
        ).rowcount:
            raise HTTPException(409, "Пароль уже изменён. Войдите заново.")
        db.execute(
            "DELETE FROM sessions WHERE user_id=? AND token_hash<>?",
            (user["id"], digest(request.cookies[COOKIE_NAME])),
        )
    return RedirectResponse(
        "/profile?password_changed=1#password", status_code=303
    )


@router.get("/users/{user_id}")
def author_profile(request: Request, user_id: int):
    user = require_verified_user(get_current_user(request))
    with database() as db:
        author = db.execute(
            """
            SELECT COALESCE(NULLIF(u.display_name, ''), u.username)
                AS nickname,
            r.name AS role, u.is_verified, u.full_name, u.institute,
                u.group_name, u.position
            FROM users u JOIN roles r ON r.id=u.role_id
            WHERE u.id=? AND u.id>0
                AND (u.is_verified=1 OR r.name='admin' OR ?)
            """,
            (user_id, user["role_name"] == "admin"),
        ).fetchone()
        if not author:
            raise HTTPException(404, "Профиль не найден.")
    return templates.TemplateResponse(
        request=request,
        name="profile.html",
        context={"user": user, "author": author},
    )


@router.post("/profile/delete")
def delete_profile(request: Request, password: str = Form(...)):
    user = require_account(get_current_user(request))
    if user["is_owner"]:
        raise HTTPException(403, "Профиль владельца защищён от удаления.")
    args = (user["id"],)
    with database(True) as db:
        account = db.execute(
            "SELECT password_hash FROM users WHERE id=?", args
        ).fetchone()
        if not account or not verify_password(
            password, account["password_hash"]
        ):
            raise HTTPException(400, "Неверный пароль. Профиль не удалён.")

        # Передаём публикации общему автору, чтобы сохранить обсуждения.
        db.execute("""
            INSERT OR IGNORE INTO users(id, username, password_hash, role_id,
                display_name)
            SELECT -1, '', '!', id, 'Удалённый профиль' FROM roles
            WHERE name='student'
        """)
        db.execute("UPDATE topics SET author_id=-1 WHERE author_id=?", args)
        db.execute("UPDATE posts SET author_id=-1 WHERE author_id=?", args)
        db.execute("DELETE FROM sessions WHERE user_id=?", args)
        db.execute("DELETE FROM profile_requests WHERE user_id=?", args)
        db.execute(
            "UPDATE profile_requests SET reviewer_id=NULL WHERE reviewer_id=?",
            args,
        )

        db.execute("DELETE FROM users WHERE id=?", args)

    response = RedirectResponse("/", status_code=303)
    response.delete_cookie(COOKIE_NAME)
    return response
