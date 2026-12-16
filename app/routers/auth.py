import sqlite3
from urllib.parse import urlparse

from fastapi import APIRouter, Form, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from app.config import config
from app.database import get_connection
from app.services.permissions import (
    COOKIE_NAME,
    get_current_user,
    hash_password,
    verify_password,
)

router = APIRouter(tags=["auth"])
templates = Jinja2Templates(directory="app/templates")


def _register_context(request: Request, **values):
    context = {
        "request": request,
        "app_name": config.APP_NAME,
        "error": None,
        "username": "",
        "role": "student",
        "full_name": "",
        "group_name": "",
        "position": "",
        "institute": "",
        "irnitu_url": "",
    }
    context.update(values)
    return context


def _registration_error(request: Request, message: str, values: dict, code: int = 400):
    return templates.TemplateResponse(
        request=request,
        name="register.html",
        context=_register_context(request, error=message, **values),
        status_code=code,
    )


@router.get("/register", response_class=HTMLResponse)
def register_page(request: Request):
    if get_current_user(request) is not None:
        return RedirectResponse(url="/", status_code=status.HTTP_303_SEE_OTHER)

    return templates.TemplateResponse(
        request=request,
        name="register.html",
        context=_register_context(request),
    )


@router.post("/register", response_class=HTMLResponse)
def register(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    role: str = Form(...),
    full_name: str = Form(...),
    institute: str = Form(...),
    group_name: str = Form(""),
    position: str = Form(""),
    irnitu_url: str = Form(""),
):
    values = {
        "username": username.strip(),
        "role": role,
        "full_name": full_name.strip(),
        "group_name": group_name.strip(),
        "position": position.strip(),
        "institute": institute.strip(),
        "irnitu_url": irnitu_url.strip(),
    }
    clean_username = values["username"]

    if role not in ("student", "teacher"):
        return _registration_error(request, "Выберите корректную роль.", values)
    if len(clean_username) < 3 or len(password) < 4:
        return _registration_error(
            request,
            "Логин должен быть не короче 3 символов, а пароль — не короче 4.",
            values,
        )
    if not values["full_name"] or not values["institute"]:
        return _registration_error(request, "Заполните ФИО и институт.", values)
    if role == "student" and not values["group_name"]:
        return _registration_error(request, "Укажите учебную группу.", values)
    if role == "teacher":
        if not values["position"] or not values["irnitu_url"]:
            return _registration_error(request, "Укажите должность и ссылку на сайт ИрНИТУ.", values)
        parsed_url = urlparse(values["irnitu_url"])
        if parsed_url.scheme not in ("http", "https") or not parsed_url.netloc:
            return _registration_error(
                request,
                "Введите корректную ссылку, начинающуюся с http:// или https://.",
                values,
            )

    conn = get_connection()
    try:
        if role == "student":
            duplicate_sql = """
                SELECT 1 FROM users
                WHERE lower(trim(coalesce(full_name, ''))) = lower(?)
                  AND lower(trim(coalesce(group_name, ''))) = lower(?)
                  AND lower(trim(coalesce(institute, ''))) = lower(?)
                UNION ALL
                SELECT 1 FROM profile_requests
                WHERE request_type = 'registration' AND status = 'pending'
                  AND profile_type = 'student'
                  AND lower(trim(coalesce(full_name, ''))) = lower(?)
                  AND lower(trim(coalesce(group_name, ''))) = lower(?)
                  AND lower(trim(coalesce(institute, ''))) = lower(?)
                LIMIT 1
            """
            duplicate_values = (
                values["full_name"], values["group_name"], values["institute"],
                values["full_name"], values["group_name"], values["institute"],
            )
        else:
            duplicate_sql = """
                SELECT 1 FROM users
                WHERE lower(trim(coalesce(full_name, ''))) = lower(?)
                  AND lower(trim(coalesce(position, ''))) = lower(?)
                  AND lower(trim(coalesce(institute, ''))) = lower(?)
                UNION ALL
                SELECT 1 FROM profile_requests
                WHERE request_type = 'registration' AND status = 'pending'
                  AND profile_type = 'teacher'
                  AND lower(trim(coalesce(full_name, ''))) = lower(?)
                  AND lower(trim(coalesce(position, ''))) = lower(?)
                  AND lower(trim(coalesce(institute, ''))) = lower(?)
                LIMIT 1
            """
            duplicate_values = (
                values["full_name"], values["position"], values["institute"],
                values["full_name"], values["position"], values["institute"],
            )

        if conn.execute(duplicate_sql, duplicate_values).fetchone():
            return _registration_error(
                request,
                "Профиль с такими данными уже существует или ожидает проверки. Проверьте ФИО, группу/должность и институт.",
                values,
            )

        role_row = conn.execute("SELECT id FROM roles WHERE name = ?", (role,)).fetchone()
        if role_row is None:
            return _registration_error(
                request,
                "Выбранная роль отсутствует в базе данных.",
                values,
                500,
            )

        cursor = conn.execute(
            "INSERT INTO users (username, password_hash, role_id) VALUES (?, ?, ?)",
            (clean_username, hash_password(password), role_row["id"]),
        )
        user_id = cursor.lastrowid

        conn.execute(
            """
            INSERT INTO profile_requests (
                user_id, request_type, profile_type, full_name,
                group_name, position, institute, irnitu_url, status
            ) VALUES (?, 'registration', ?, ?, ?, ?, ?, ?, 'pending')
            """,
            (
                user_id,
                role,
                values["full_name"],
                values["group_name"] if role == "student" else None,
                values["position"] if role == "teacher" else None,
                values["institute"],
                values["irnitu_url"] if role == "teacher" else None,
            ),
        )
        conn.commit()
    except sqlite3.IntegrityError:
        conn.rollback()
        return _registration_error(
            request,
            "Пользователь с таким логином уже существует.",
            values,
        )
    except sqlite3.OperationalError:
        conn.rollback()
        return _registration_error(
            request,
            "Ошибка базы данных при создании заявки. Проверьте, что выполнена миграция profile_requests.",
            values,
            500,
        )
    finally:
        conn.close()

    response = RedirectResponse(url="/", status_code=status.HTTP_303_SEE_OTHER)
    response.set_cookie(key=COOKIE_NAME, value=str(user_id), httponly=True, samesite="lax")
    return response


@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    if get_current_user(request) is not None:
        return RedirectResponse(url="/", status_code=status.HTTP_303_SEE_OTHER)

    return templates.TemplateResponse(
        request=request,
        name="login.html",
        context={"request": request, "app_name": config.APP_NAME, "error": None, "username": ""},
    )


@router.post("/login", response_class=HTMLResponse)
def login(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
):
    clean_username = username.strip()

    conn = get_connection()
    try:
        user_row = conn.execute(
            """
            SELECT id, username, password_hash, is_banned, ban_reason
            FROM users WHERE username = ?
            """,
            (clean_username,),
        ).fetchone()
    finally:
        conn.close()

    if user_row is None or not verify_password(password, user_row["password_hash"]):
        return templates.TemplateResponse(
            request=request,
            name="login.html",
            context={
                "request": request,
                "app_name": config.APP_NAME,
                "error": "Неверный логин или пароль.",
                "username": clean_username,
            },
            status_code=status.HTTP_401_UNAUTHORIZED,
        )

    if user_row["is_banned"]:
        reason = user_row["ban_reason"] or "причина не указана"
        return templates.TemplateResponse(
            request=request,
            name="login.html",
            context={
                "request": request,
                "app_name": config.APP_NAME,
                "error": f"Аккаунт заблокирован: {reason}",
                "username": clean_username,
            },
            status_code=status.HTTP_403_FORBIDDEN,
        )

    response = RedirectResponse(url="/", status_code=status.HTTP_303_SEE_OTHER)
    response.set_cookie(key=COOKIE_NAME, value=str(user_row["id"]), httponly=True, samesite="lax")
    return response


@router.get("/logout")
def logout():
    response = RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    response.delete_cookie(key=COOKIE_NAME)
    return response
