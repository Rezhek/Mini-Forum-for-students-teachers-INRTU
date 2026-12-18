import re

from fastapi import APIRouter, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError, OperationalError

from app.config import templates
from app.database import database, empty_forum, profile_exists
from app.models import LoginSession, ProfileRequest, Role, User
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
        owner = User(
            username=username,
            full_name=full_name,
            password_hash=hash_password(password),
            role=db.scalar(select(Role).filter_by(name="admin")),
            is_verified=1,
            is_owner=1,
        )
        db.add(owner)
    response = RedirectResponse("/", status_code=303)
    start_session(response, owner.id)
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
    last = (
        db.execute(
            select(
                ProfileRequest.profile_type.label("role"),
                ProfileRequest.full_name,
                ProfileRequest.institute,
                ProfileRequest.group_name,
                ProfileRequest.position,
                ProfileRequest.irnitu_url,
                ProfileRequest.status,
                ProfileRequest.review_reason,
            )
            .filter_by(user_id=user["id"], request_type="registration")
            .order_by(ProfileRequest.id.desc())
            .limit(1)
        )
        .mappings()
        .first()
    )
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

            role_row = db.scalar(select(Role).filter_by(name=role))
            if role_row is None:
                return _registration_error(
                    request,
                    "Выбранная роль отсутствует в базе данных.",
                    values,
                    500,
                )

            if user:
                account = db.get(User, user["id"])
            else:
                account = User(
                    username=clean_username,
                    password_hash=hash_password(password),
                )
                db.add(account)
            account.role = role_row
            db.add(
                ProfileRequest(
                    user=account,
                    request_type="registration",
                    profile_type=role,
                    full_name=values["full_name"],
                    institute=values["institute"],
                    group_name=values["group_name"]
                    if role == "student"
                    else None,
                    position=values["position"] if role == "teacher" else None,
                    irnitu_url=values["irnitu_url"]
                    if role == "teacher"
                    else None,
                )
            )
    except IntegrityError:
        return _registration_error(
            request,
            "Пользователь с таким логином уже существует.",
            values,
        )
    except OperationalError:
        return _registration_error(
            request,
            "Ошибка базы данных при создании заявки.",
            values,
            500,
        )

    response = RedirectResponse(url="/", status_code=status.HTTP_303_SEE_OTHER)
    if not user:
        start_session(response, account.id)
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
        account = db.scalar(select(User).filter_by(username=clean_username))

    if account is None or not verify_password(password, account.password_hash):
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

    if "$" not in account.password_hash:
        with database(True) as db:
            db.get(User, account.id).password_hash = hash_password(password)
    response = RedirectResponse(url="/", status_code=303)
    start_session(response, account.id)
    return response


@router.get("/logout")
def logout(request: Request):
    with database(True) as db:
        token = digest(request.cookies.get(COOKIE_NAME, ""))
        db.execute(
            delete(LoginSession).where(LoginSession.token_hash == token)
        )
    response = RedirectResponse(url="/login", status_code=303)
    response.delete_cookie(key=COOKIE_NAME)
    return response
