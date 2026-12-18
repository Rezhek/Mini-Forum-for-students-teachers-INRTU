from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import case, delete, func, or_, select, update

from app.config import templates
from app.database import database, profile_exists
from app.models import LoginSession, Post, ProfileRequest, Role, Topic, User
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


def profile_data(account):
    return dict(
        username=account.username,
        display_name=account.display_name,
        full_name=account.full_name,
        institute=account.institute,
        group_name=account.group_name,
        position=account.position,
        irnitu_url=account.irnitu_url,
        is_verified=account.is_verified,
    )


def profile_page(
    request, user, db, error=None, form=None, password_error=None
):
    uid = user["id"]
    current = profile_data(db.get(User, uid))
    topics = (
        db.execute(
            select(Topic.id, Topic.title, Topic.needs_review, Topic.is_hidden)
            .where(Topic.author_id == uid, Topic.is_deleted == 0)
            .order_by(Topic.id.desc())
        )
        .mappings()
        .all()
    )
    # Объединяем последние отказы по темам и сообщениям.
    topic_errors = select(
        Topic.title,
        case((Topic.is_deleted == 1, "Тема"), else_="Правка заголовка").label(
            "kind"
        ),
        Topic.review_reason,
        Topic.updated_at,
    ).where(
        Topic.author_id == uid,
        Topic.needs_review == 0,
        Topic.review_reason != "",
    )
    post_errors = (
        select(
            Topic.title,
            case(
                (Post.is_deleted == 1, "Сообщение"), else_="Правка сообщения"
            ),
            Post.review_reason,
            Post.updated_at,
        )
        .select_from(Post)
        .join(Post.topic)
        .where(
            Post.author_id == uid,
            Post.needs_review == 0,
            Post.review_reason != "",
            Topic.is_deleted == 0,
        )
    )
    errors = topic_errors.union_all(post_errors).subquery()
    rejections = (
        db.execute(
            select(errors).order_by(errors.c.updated_at.desc()).limit(5)
        )
        .mappings()
        .all()
    )
    latest = db.scalar(
        select(ProfileRequest)
        .filter_by(user_id=uid)
        .order_by(ProfileRequest.id.desc())
        .limit(1)
    )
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
        account = db.get(User, user["id"])
        current = profile_data(account)
        is_admin = user["role_name"] == "admin"
        pending = select(ProfileRequest).filter_by(
            user_id=account.id, status="pending"
        )
        if not is_admin and db.scalar(pending):
            if browser:
                return RedirectResponse("/profile", status_code=303)
            raise HTTPException(409, "Уже есть заявка на проверке")

        teacher = bool(current["position"])
        profile_type = "teacher" if teacher else "student"
        field = "position" if teacher else "group_name"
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

        if is_admin:
            for name in (
                "display_name",
                "full_name",
                "institute",
                "group_name",
                "position",
            ):
                setattr(account, name, values[name])
            # Старая заявка не должна перезаписать новые данные.
            for old in db.scalars(pending.filter_by(request_type="edit")):
                old.status = "cancelled"
                old.reviewed_at = func.current_timestamp()
            if browser:
                return RedirectResponse("/profile?saved=1", status_code=303)
            return {"saved": True}

        application = ProfileRequest(
            user=account,
            request_type="edit",
            profile_type=profile_type,
            full_name=values["full_name"],
            display_name=values["display_name"],
            group_name=values["group_name"],
            position=values["position"],
            institute=values["institute"],
            irnitu_url=values["irnitu_url"],
        )
        db.add(application)
        db.flush()
        if browser:
            return RedirectResponse("/profile", status_code=303)
        return {"request_id": application.id}


@router.post("/profile/password")
def change_password(
    request: Request,
    current_password: str = Form(...),
    new_password: str = Form(...),
    confirm_password: str = Form(...),
):
    user = require_account(get_current_user(request))
    with database() as db:
        stored = db.get(User, user["id"]).password_hash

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
        account = db.get(User, user["id"])
        if not account or account.password_hash != stored:
            raise HTTPException(409, "Пароль уже изменён. Войдите заново.")
        account.password_hash = new_hash
        token = digest(request.cookies[COOKIE_NAME])
        db.execute(
            delete(LoginSession).where(
                LoginSession.user_id == account.id,
                LoginSession.token_hash != token,
            )
        )
    return RedirectResponse(
        "/profile?password_changed=1#password", status_code=303
    )


@router.get("/users/{user_id}")
def author_profile(request: Request, user_id: int):
    user = require_verified_user(get_current_user(request))
    with database() as db:
        query = (
            select(
                func.coalesce(
                    func.nullif(User.display_name, ""), User.username
                ).label("nickname"),
                Role.name.label("role"),
                User.is_verified,
                User.full_name,
                User.institute,
                User.group_name,
                User.position,
            )
            .join(User.role)
            .where(User.id == user_id, User.id > 0)
        )
        if user["role_name"] != "admin":
            query = query.where(
                or_(User.is_verified == 1, Role.name == "admin")
            )
        author = db.execute(query).mappings().first()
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
    uid = user["id"]
    with database(True) as db:
        account = db.get(User, uid)
        if not account or not verify_password(password, account.password_hash):
            raise HTTPException(400, "Неверный пароль. Профиль не удалён.")
        # Сначала создаём общего автора, затем меняем ссылки на него.
        if not db.get(User, -1):
            db.add(
                User(
                    id=-1,
                    username="",
                    password_hash="!",
                    display_name="Удалённый профиль",
                    role=db.scalar(select(Role).filter_by(name="student")),
                )
            )
            db.flush()
        for model in (Topic, Post):
            db.execute(
                update(model)
                .where(model.author_id == uid)
                .values(author_id=-1)
            )
        db.execute(delete(LoginSession).where(LoginSession.user_id == uid))
        db.execute(delete(ProfileRequest).where(ProfileRequest.user_id == uid))
        db.execute(
            update(ProfileRequest)
            .where(ProfileRequest.reviewer_id == uid)
            .values(reviewer_id=None)
        )
        db.delete(account)

    response = RedirectResponse("/", status_code=303)
    response.delete_cookie(COOKIE_NAME)
    return response
