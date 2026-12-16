import sqlite3

from fastapi import APIRouter, Form, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from app.config import config
from app.database import get_connection
from app.services.permissions import COOKIE_NAME, hash_password

router = APIRouter(tags=["setup"])
templates = Jinja2Templates(directory="app/templates")


def _has_admin(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        """
        SELECT 1
        FROM users u
        JOIN roles r ON r.id = u.role_id
        WHERE r.name = 'admin'
        LIMIT 1
        """
    ).fetchone()
    return row is not None


def _render_setup(request: Request, *, error: str | None = None,
                  username: str = "", full_name: str = "",
                  status_code: int = 200):
    conn = get_connection()
    try:
        admin_exists = _has_admin(conn)
    finally:
        conn.close()

    return templates.TemplateResponse(
        request=request,
        name="setup/first_admin.html",
        context={
            "request": request,
            "app_name": config.APP_NAME,
            "admin_exists": admin_exists,
            "error": error,
            "username": username,
            "full_name": full_name,
        },
        status_code=status_code,
    )


@router.get("/setup", response_class=HTMLResponse)
def setup_page(request: Request):
    return _render_setup(request)


@router.post("/setup", response_class=HTMLResponse)
def create_first_admin(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    password_confirm: str = Form(...),
    full_name: str = Form(...),
):
    clean_username = username.strip()
    clean_full_name = full_name.strip()

    if len(clean_username) < 3:
        return _render_setup(
            request, error="Логин должен содержать не менее 3 символов.",
            username=clean_username, full_name=clean_full_name, status_code=400,
        )
    if len(password) < 8:
        return _render_setup(
            request, error="Пароль должен содержать не менее 8 символов.",
            username=clean_username, full_name=clean_full_name, status_code=400,
        )
    if password != password_confirm:
        return _render_setup(
            request, error="Пароли не совпадают.",
            username=clean_username, full_name=clean_full_name, status_code=400,
        )
    if not clean_full_name:
        return _render_setup(
            request, error="Укажите ФИО.", username=clean_username,
            status_code=400,
        )

    conn = get_connection()
    try:
        # Lock SQLite for the check-and-create operation so only one request
        # can create the initial administrator.
        conn.execute("BEGIN IMMEDIATE")

        if _has_admin(conn):
            conn.rollback()
            return templates.TemplateResponse(
                request=request,
                name="setup/first_admin.html",
                context={
                    "request": request,
                    "app_name": config.APP_NAME,
                    "admin_exists": True,
                    "error": None,
                    "username": clean_username,
                    "full_name": clean_full_name,
                },
                status_code=403,
            )

        role = conn.execute(
            "SELECT id FROM roles WHERE name = 'admin'"
        ).fetchone()
        if role is None:
            conn.rollback()
            return _render_setup(
                request,
                error="Роль администратора не найдена. Перезапустите приложение и проверьте инициализацию базы.",
                username=clean_username, full_name=clean_full_name,
                status_code=500,
            )

        cursor = conn.execute(
            """
            INSERT INTO users (
                username, password_hash, role_id,
                full_name, display_name, is_verified
            ) VALUES (?, ?, ?, ?, ?, 1)
            """,
            (
                clean_username,
                hash_password(password),
                role["id"],
                clean_full_name,
                clean_full_name,
            ),
        )
        user_id = cursor.lastrowid
        conn.commit()
    except sqlite3.IntegrityError:
        conn.rollback()
        return _render_setup(
            request, error="Такой логин уже существует. Выберите другой.",
            username=clean_username, full_name=clean_full_name,
            status_code=400,
        )
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    response = RedirectResponse(url="/", status_code=status.HTTP_303_SEE_OTHER)
    response.set_cookie(
        key=COOKIE_NAME,
        value=str(user_id),
        httponly=True,
        samesite="lax",
    )
    return response
