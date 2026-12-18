import re
import sqlite3

from fastapi import APIRouter, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse

from app.config import templates
from app.database import database, empty_forum, profile_exists
from app.services.permissions import (
    COOKIE_NAME,
    digest,
    get_current_user,
    hash_password,
    start_session,
    verify_password,
)

router = APIRouter(tags=["auth"])


def check_setup(request, db):
    local = ("127.0.0.1", "::1", "localhost")
    if (
        not request.client
        or request.client.host not in local
        or request.url.hostname not in local
    ):
        raise HTTPException(
            403, "Первый запуск доступен только с компьютера сервера."
        )
    if not empty_forum(db):
        raise HTTPException(403, "Первичная настройка уже завершена.")


@router.get("/setup", response_class=HTMLResponse)
def setup_page(request: Request):
    with database() as db:
        check_setup(request, db)
    return templates.TemplateResponse(
        request=request, name="login.html", context={"setup": True}
    )


@router.post("/setup")
def create_first_admin(
    request: Request,
    username: str = Form(...),
    full_name: str = Form(...),
    password: str = Form(...),
    password_confirm: str = Form(...),
):
    username, full_name = username.strip(), full_name.strip()
    with database(True) as db:
        # Проверка и создание выполняются в одной транзакции.
        check_setup(request, db)
        origin = request.headers.get("origin")
        if origin and origin != str(request.base_url).rstrip("/"):
            raise HTTPException(
                403, "Откройте форму настройки на сервере форума."
            )
        if len(username) < 3 or not full_name or len(password) < 8:
            raise HTTPException(
                400, "Укажите ФИО, логин от 3 символов и пароль от 8 символов."
            )
        if password != password_confirm:
            raise HTTPException(400, "Пароли не совпадают.")
        owner_id = db.execute(
            """
            INSERT INTO users
            (username, full_name, password_hash, role_id, is_verified,
                is_owner)
            SELECT ?, ?, ?, id, 1, 1 FROM roles WHERE name='admin'
            """,
            (username, full_name, hash_password(password)),
        ).lastrowid
    response = RedirectResponse("/", status_code=303)
    start_session(response, owner_id)
    return response


def _register_context(request: Request, **values):
    context = {
        "request": request,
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


def _registration_error(
    request: Request, message: str, values: dict, code: int = 400
):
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

    with database() as db:
        if empty_forum(db):
            return RedirectResponse("/setup", status_code=303)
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
    return submit_registration(
        request,
        role,
        full_name,
        institute,
        group_name,
        position,
        irnitu_url,
        username,
        password,
    )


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
        request=request,
        name="register.html",
        context=_register_context(request, user=user, **dict(previous)),
    )


def rejected_registration(db, user):
    if user["is_verified"] or user["role_name"] not in ("student", "teacher"):
        return None
    last = db.execute(
        """
        SELECT profile_type AS role, full_name, institute, group_name,
        position, irnitu_url, status, review_reason
        FROM profile_requests WHERE user_id=? AND request_type='registration'
        ORDER BY id DESC LIMIT 1
        """,
        (user["id"],),
    ).fetchone()
    return last if last and last["status"] == "rejected" else None


@router.post("/register/retry", response_class=HTMLResponse)
def retry_registration(
    request: Request,
    role: str = Form(...),
    full_name: str = Form(...),
    institute: str = Form(...),
    group_name: str = Form(""),
    position: str = Form(""),
    irnitu_url: str = Form(""),
):
    user = get_current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    return submit_registration(
        request,
        role,
        full_name,
        institute,
        group_name,
        position,
        irnitu_url,
        user=user,
    )


def submit_registration(
    request,
    role,
    full_name,
    institute,
    group_name,
    position,
    irnitu_url,
    username="",
    password="",
    user=None,
):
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
        return _registration_error(
            request, "Выберите корректную роль.", values
        )
    if not user and (len(clean_username) < 3 or len(password) < 4):
        return _registration_error(
            request,
            "Логин должен быть не короче 3 символов, а пароль — не короче 4.",
            values,
        )
    if not values["full_name"] or not values["institute"]:
        return _registration_error(
            request, "Заполните ФИО и институт.", values
        )
    if role == "student" and not values["group_name"]:
        return _registration_error(request, "Укажите учебную группу.", values)
    if role == "teacher":
        if not values["position"] or not values["irnitu_url"]:
            return _registration_error(
                request, "Укажите должность и ссылку на сайт ИрНИТУ.", values
            )
        if not re.fullmatch(
            r"https?://\w[\w.-]*(:\d+)?([/?#][^\s\\]*)?",
            values["irnitu_url"],
            re.I,
        ):
            return _registration_error(
                request,
                "Введите корректную ссылку, начинающуюся с "
                "http:// или https://.",
                values,
            )

    try:
        with database(True) as db:
            # Повторный клик не должен создать вторую заявку.
            if empty_forum(db):
                return RedirectResponse("/setup", status_code=303)
            if user and not rejected_registration(db, user):
                return RedirectResponse("/", status_code=303)

            duplicate = profile_exists(db, role, values)
            if duplicate:
                return _registration_error(
                    request,
                    "Профиль с такими данными уже существует или ожидает "
                    "проверки. Проверьте ФИО, группу/должность и институт.",
                    values,
                )

            role_row = db.execute(
                "SELECT id FROM roles WHERE name = ?", (role,)
            ).fetchone()
            if role_row is None:
                return _registration_error(
                    request,
                    "Выбранная роль отсутствует в базе данных.",
                    values,
                    500,
                )

            if user:
                user_id = user["id"]
                db.execute(
                    "UPDATE users SET role_id=? WHERE id=?",
                    (role_row["id"], user_id),
                )
            else:
                cursor = db.execute(
                    "INSERT INTO users (username, password_hash, "
                    "role_id) VALUES (?, ?, ?)",
                    (clean_username, hash_password(password), role_row["id"]),
                )
                user_id = cursor.lastrowid

            db.execute(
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
    except sqlite3.IntegrityError:
        return _registration_error(
            request,
            "Пользователь с таким логином уже существует.",
            values,
        )
    except sqlite3.OperationalError:
        return _registration_error(
            request,
            "Ошибка базы данных при создании заявки.",
            values,
            500,
        )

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
        context={"request": request, "error": None, "username": ""},
    )


@router.post("/login", response_class=HTMLResponse)
def login(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
):
    clean_username = username.strip()

    with database() as db:
        user_row = db.execute(
            """
            SELECT id, username, password_hash
            FROM users WHERE username = ?
            """,
            (clean_username,),
        ).fetchone()

    if user_row is None or not verify_password(
        password, user_row["password_hash"]
    ):
        return templates.TemplateResponse(
            request=request,
            name="login.html",
            context={
                "request": request,
                "error": "Неверный логин или пароль.",
                "username": clean_username,
            },
            status_code=status.HTTP_401_UNAUTHORIZED,
        )

    if "$" not in user_row["password_hash"]:
        with database(True) as db:
            db.execute(
                "UPDATE users SET password_hash=? WHERE id=?",
                (hash_password(password), user_row["id"]),
            )
    response = RedirectResponse(url="/", status_code=303)
    start_session(response, user_row["id"])
    return response


@router.get("/logout")
def logout(request: Request):
    with database(True) as db:
        db.execute(
            "DELETE FROM sessions WHERE token_hash=?",
            (digest(request.cookies.get(COOKIE_NAME, "")),),
        )
    response = RedirectResponse(url="/login", status_code=303)
    response.delete_cookie(key=COOKIE_NAME)
    return response
