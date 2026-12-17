import re
import sqlite3

from fastapi import APIRouter, Form, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from app.config import config
from app.database import database, get_connection, profile_exists
from app.services.permissions import (
    COOKIE_NAME, digest, start_session,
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
    return submit_registration(request, role, full_name, institute, group_name, position,
                               irnitu_url, username, password)


@router.get("/register/retry", response_class=HTMLResponse)
def retry_page(request: Request):
    user = get_current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    with database() as db:
        previous = rejected_registration(db, user)
    if not previous:
        return RedirectResponse("/", status_code=303)
    return templates.TemplateResponse(
        request=request, name="register.html",
        context=_register_context(request, user=user, **dict(previous)),
    )


def rejected_registration(db, user):
    if user["is_verified"] or user["role_name"] not in ("student", "teacher"):
        return None
    last = db.execute("""SELECT profile_type AS role, full_name, institute, group_name,
                        position, irnitu_url, status, review_reason
                        FROM profile_requests WHERE user_id=? AND request_type='registration'
                        ORDER BY id DESC LIMIT 1""", (user["id"],)).fetchone()
    return last if last and last["status"] == "rejected" else None


@router.post("/register/retry", response_class=HTMLResponse)
def retry_registration(request: Request, role: str = Form(...), full_name: str = Form(...),
                       institute: str = Form(...), group_name: str = Form(""),
                       position: str = Form(""), irnitu_url: str = Form("")):
    user = get_current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    return submit_registration(request, role, full_name, institute, group_name, position,
                               irnitu_url, user=user)


def submit_registration(request, role, full_name, institute, group_name, position,
                        irnitu_url, username="", password="", user=None):
    values = {
        "user": user,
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
    if not user and (len(clean_username) < 3 or len(password) < 4):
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
        if not re.fullmatch(r"https?://\w[\w.-]*(:\d+)?([/?#][^\s\\]*)?", values["irnitu_url"], re.I):
            return _registration_error(
                request,
                "Введите корректную ссылку, начинающуюся с http:// или https://.",
                values,
            )

    conn = get_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        # Проверяем последнюю заявку внутри транзакции, чтобы не отправить две сразу.
        if user and not rejected_registration(conn, user):
            return RedirectResponse("/", status_code=303)

        duplicate = profile_exists(conn, role, values)
        if duplicate:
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

        if user:
            user_id = user["id"]
            conn.execute("UPDATE users SET role_id=? WHERE id=?", (role_row["id"], user_id))
        else:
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
    if not user:
        start_session(response, user_id)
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
            SELECT id, username, password_hash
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

    # Заблокированным нужен доступ к своей апелляции.
    if "$" not in user_row["password_hash"]:
        with database(True) as db:
            db.execute("UPDATE users SET password_hash=? WHERE id=?",
                       (hash_password(password), user_row["id"]))
    response = RedirectResponse(url="/", status_code=303)
    start_session(response, user_row["id"])
    return response


@router.get("/logout")
def logout(request: Request):
    with database(True) as db:
        db.execute("DELETE FROM sessions WHERE token_hash=?",
                   (digest(request.cookies.get(COOKIE_NAME, "")),))
    response = RedirectResponse(url="/login", status_code=303)
    response.delete_cookie(key=COOKIE_NAME)
    return response
