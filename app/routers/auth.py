import sqlite3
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


@router.get("/register", response_class=HTMLResponse)
def register_page(request: Request):
    user = get_current_user(request)
    if user is not None:
        return RedirectResponse(url="/", status_code=status.HTTP_303_SEE_OTHER)

    return templates.TemplateResponse(
        "register.html",
        {"request": request, "error": None, "username": ""},
    )


@router.post("/register", response_class=HTMLResponse)
def register(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
):
    clean_username = username.strip()

    if len(clean_username) < 3 or len(password) < 4:
        return templates.TemplateResponse(
            "register.html",
            {
                "request": request,
                "error": "Логин должен быть не короче 3 символов, а пароль — не короче 4.",
                "username": clean_username,
            },
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    password_hash = hash_password(password)

    conn = get_connection()
    try:
        role_row = conn.execute(
            "SELECT id FROM roles WHERE name = ?",
            ("student",),
        ).fetchone()
        if role_row is None:
            return templates.TemplateResponse(
                "register.html",
                {
                    "request": request,
                    "error": "Роль student не найдена в базе данных.",
                    "username": clean_username,
                },
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        cursor = conn.execute(
            """
            INSERT INTO users (username, password_hash, role_id)
            VALUES (?, ?, ?)
            """,
            (clean_username, password_hash, role_row["id"]),
        )
        conn.commit()
        user_id = cursor.lastrowid
    except sqlite3.IntegrityError:
        return templates.TemplateResponse(
            "register.html",
            {
                "request": request,
                "error": "Пользователь с таким логином уже существует.",
                "username": clean_username,
            },
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    finally:
        conn.close()

    response = RedirectResponse(url="/", status_code=status.HTTP_303_SEE_OTHER)
    response.set_cookie(key=COOKIE_NAME, value=str(user_id), httponly=True, samesite="lax")
    return response


@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    user = get_current_user(request)
    if user is not None:
        return RedirectResponse(url="/", status_code=status.HTTP_303_SEE_OTHER)

    return templates.TemplateResponse(
        "login.html",
        {"request": request, "error": None, "username": ""},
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
            FROM users
            WHERE username = ?
            """,
            (clean_username,),
        ).fetchone()
    finally:
        conn.close()

    if user_row is None or not verify_password(password, user_row["password_hash"]):
        return templates.TemplateResponse(
            "login.html",
            {
                "request": request,
                "error": "Неверный логин или пароль.",
                "username": clean_username,
            },
            status_code=status.HTTP_401_UNAUTHORIZED,
        )

    if user_row["is_banned"]:
        reason = user_row["ban_reason"] or "причина не указана"
        return templates.TemplateResponse(
            "login.html",
            {
                "request": request,
                "error": f"Аккаунт заблокирован: {reason}",
                "username": clean_username,
            },
            status_code=status.HTTP_403_FORBIDDEN,
        )

    response = RedirectResponse(url="/", status_code=status.HTTP_303_SEE_OTHER)
    response.set_cookie(
        key=COOKIE_NAME,
        value=str(user_row["id"]),
        httponly=True,
        samesite="lax",
    )
    return response


@router.get("/logout")
def logout():
    response = RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    response.delete_cookie(key=COOKIE_NAME)
    return response