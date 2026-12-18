from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import and_, case, func, select

from app.config import templates
from app.database import database
from app.models import Category, Post, ProfileRequest, Role, Topic, User
from app.services.permissions import require_admin

router = APIRouter(tags=["Администрирование"])


@router.get("/moderation", response_class=HTMLResponse)
def moderation_dashboard(request: Request):
    admin = require_admin(request)
    search = request.query_params.get("q", "").strip()
    accounts = []
    for person in users():
        names = (person["username"], person["display_name"] or "")
        if person["id"] == admin["id"] or (
            person["role"] == "admin" and not admin["is_owner"]
        ):
            continue
        if any(search.casefold() in name.casefold() for name in names):
            accounts.append(person)
    with database() as db:
        categories = db.execute(
            select(
                Category.id,
                Category.title,
                Category.description,
                func.count(Topic.id).label("topic_count"),
            )
            .outerjoin(
                Topic,
                and_(Topic.category_id == Category.id, Topic.is_deleted == 0),
            )
            .where(Category.is_deleted == 0)
            .group_by(Category.id)
            .order_by(Category.title)
        ).all()
    return templates.TemplateResponse(
        request=request,
        name="admin/dashboard.html",
        context={
            "request": request,
            "user": admin,
            "queue": pending_items(),
            "accounts": accounts,
            "search": search,
            "categories": categories,
        },
    )


def review_profile(request, request_id, approve, reason=""):
    actor = require_admin(request)
    with database(True) as db:
        item = db.get(ProfileRequest, request_id)
        if not item or item.status != "pending":
            raise HTTPException(404, "Заявка не найдена или уже рассмотрена")
        if actor["id"] == item.user_id:
            raise HTTPException(403, "Нельзя проверять свою заявку")
        if approve:
            account = item.user
            for field in (
                "full_name",
                "group_name",
                "position",
                "institute",
                "irnitu_url",
            ):
                setattr(account, field, getattr(item, field))
            account.display_name = (
                item.display_name or account.display_name or account.username
            )
            if item.request_type == "registration":
                account.is_verified = 1
        item.status = "approved" if approve else "rejected"
        item.reviewer_id = actor["id"]
        item.reviewed_at = func.current_timestamp()
        item.review_reason = reason
    return RedirectResponse("/moderation#profiles", status_code=303)


@router.post("/moderation/profiles/{request_id}/approve")
def approve_profile(request: Request, request_id: int):
    return review_profile(request, request_id, True)


@router.post("/moderation/profiles/{request_id}/reject")
def reject_profile(
    request: Request, request_id: int, reason: str = Form(..., max_length=500)
):
    if not reason.strip():
        raise HTTPException(400, "Укажите причину отклонения")
    return review_profile(request, request_id, False, reason.strip())


def required(text):
    if not text.strip():
        raise HTTPException(400, "Поле не должно быть пустым")
    return text.strip()


def pending_items():
    with database() as db:
        profiles = (
            select(
                ProfileRequest.id,
                ProfileRequest.user_id,
                ProfileRequest.request_type,
                ProfileRequest.profile_type,
                ProfileRequest.full_name,
                ProfileRequest.group_name,
                ProfileRequest.position,
                ProfileRequest.institute,
                ProfileRequest.irnitu_url,
                ProfileRequest.display_name,
                ProfileRequest.status,
                ProfileRequest.created_at,
                User.username,
                User.full_name.label("old_full_name"),
                User.institute.label("old_institute"),
                User.group_name.label("old_group_name"),
                User.position.label("old_position"),
                User.display_name.label("old_display_name"),
            )
            .join(ProfileRequest.user)
            .where(ProfileRequest.status == "pending")
            .order_by(ProfileRequest.id)
        )
        topics = (
            select(
                Topic.id,
                Topic.title,
                User.username,
                Topic.author_id,
                Topic.review_reason,
                Topic.pending_edit,
                Post.content,
            )
            .join(Topic.author)
            .outerjoin(
                Post, and_(Post.topic_id == Topic.id, Post.is_first_post == 1)
            )
            .where(Topic.needs_review == 1, Topic.is_deleted == 0)
            .order_by(Topic.id)
        )
        posts = (
            select(
                Post.id,
                Post.topic_id,
                Topic.title,
                User.username,
                Post.author_id,
                Post.content,
                Post.review_reason,
                Post.pending_edit,
            )
            .join(Post.topic)
            .join(Post.author)
            .where(
                Post.needs_review == 1,
                Post.is_deleted == 0,
                Topic.is_deleted == 0,
            )
            .order_by(Post.id)
        )
        return {
            "profiles": db.execute(profiles).mappings().all(),
            "topics": db.execute(topics).mappings().all(),
            "posts": db.execute(posts).mappings().all(),
        }


@router.post("/moderation/topics/{topic_id}/close")
def close_topic(request: Request, topic_id: int, closed: bool = Form(True)):
    require_admin(request)
    with database(True) as db:
        topic = db.get(Topic, topic_id)
        if not topic or topic.is_deleted or topic.category.is_deleted:
            raise HTTPException(404, "Тема недоступна")
        topic.is_closed = closed
    if request.query_params.get("topic"):
        return RedirectResponse(f"/topics/{topic_id}", status_code=303)
    return {"closed": closed}


@router.post("/moderation/review/{kind}/{item_id}")
def review(
    request: Request,
    kind: str,
    item_id: int,
    approve: bool = Form(...),
    reason: str = Form("", max_length=500),
):
    require_admin(request)
    if kind not in ("posts", "topics"):
        raise HTTPException(400, "Укажите posts или topics")
    with database(True) as db:
        item = db.get(Topic if kind == "topics" else Post, item_id)
        if not item or not item.needs_review or item.is_deleted:
            raise HTTPException(404, "Нет такой публикации в очереди")
        if kind == "posts" and item.topic.is_deleted:
            raise HTTPException(
                404, "Тема удалена. Рассмотреть сообщение уже нельзя."
            )
        item.review_reason = "" if approve else required(reason)
        # При отказе отклоняем только правку, сохраняя исходный текст.
        if item.pending_edit is not None:
            field = "title" if kind == "topics" else "content"
            if approve and getattr(item, field) != item.pending_edit:
                setattr(item, field, item.pending_edit)
                item.edited_at = func.current_timestamp()
            item.pending_edit = None
        else:
            item.is_hidden = 0
            item.is_deleted = not approve
        item.needs_review = 0
        item.updated_at = func.current_timestamp()
        if kind == "posts":
            item.topic.updated_at = func.current_timestamp()
    if request.query_params.get("dashboard"):
        return RedirectResponse("/moderation", status_code=303)
    return {"approved": approve}


def users():
    with database() as db:
        active = User.mute_until > func.current_timestamp()
        return (
            db.execute(
                select(
                    User.id,
                    User.username,
                    User.display_name,
                    Role.name.label("role"),
                    User.is_verified,
                    case((active, User.mute_until)).label("mute_until"),
                    case((active, User.mute_reason)).label("mute_reason"),
                )
                .join(User.role)
                .where(User.id > 0)
                .order_by(User.username)
            )
            .mappings()
            .all()
        )


@router.post("/admin/users/{user_id}/admin")
def set_admin(request: Request, user_id: int, grant: bool = Form(...)):
    owner = require_admin(request)
    if not owner["is_owner"] or user_id == owner["id"]:
        raise HTTPException(
            403, "Только владелец может менять права других пользователей."
        )
    with database(True) as db:
        target = db.get(User, user_id)
        if not target or target.id <= 0 or not target.is_verified:
            raise HTTPException(404, "Подтверждённый пользователь не найден.")
        if target.muted:
            raise HTTPException(409, "Сначала снимите мут.")
        if grant == (target.role.name == "admin"):
            raise HTTPException(409, "Эти права уже установлены.")
        # У преподавателя заполнена должность, у студента — группа.
        role = (
            "admin" if grant else ("teacher" if target.position else "student")
        )
        target.role = db.scalar(select(Role).filter_by(name=role))
    return RedirectResponse("/moderation#users", status_code=303)


@router.post("/admin/users/{user_id}/mute")
def mute(
    request: Request,
    user_id: int,
    reason: str = Form(..., max_length=500),
    hours: int = Form(...),
):
    require_admin(request)
    if hours not in (1, 6, 24, 72, 168):
        raise HTTPException(400, "Недопустимый срок мута")
    with database(True) as db:
        target = db.get(User, user_id)
        if (
            not target
            or target.id <= 0
            or target.role.name not in ("student", "teacher")
        ):
            raise HTTPException(
                400, "Мут доступен только для студентов и преподавателей"
            )
        target.mute_reason = required(reason)
        target.mute_until = func.datetime("now", f"+{hours} hours")
    if request.query_params.get("dashboard"):
        return RedirectResponse("/moderation#users", status_code=303)
    return {"hours": hours}


@router.post("/admin/users/{user_id}/unmute")
def unmute(request: Request, user_id: int):
    require_admin(request)
    with database(True) as db:
        target = db.get(User, user_id)
        if not target or not target.muted:
            raise HTTPException(404, "Активного мута нет")
        target.mute_until = None
        target.mute_reason = None
    if request.query_params.get("dashboard"):
        return RedirectResponse("/moderation#users", status_code=303)
    return {"muted": False}


def category_result(request, data):
    if request.query_params.get("dashboard"):
        return RedirectResponse("/moderation#categories", status_code=303)
    return data


@router.post("/admin/categories")
def save_category(
    request: Request,
    title: str = Form(..., max_length=100),
    description: str = Form("", max_length=500),
    category_id: int = Form(0),
):
    require_admin(request)
    title = required(title)
    with database(True) as db:
        existing = db.scalar(
            select(Category).where(
                func.casefold(Category.title) == title.casefold(),
                Category.id != category_id,
            )
        )
        if existing and (not existing.is_deleted or category_id):
            raise HTTPException(409, "Категория уже существует")
        if category_id:
            category = db.get(Category, category_id)
            if not category or category.is_deleted:
                raise HTTPException(404, "Категория недоступна")
        else:
            category = existing or Category()
            category.is_deleted = 0
            db.add(category)
        category.title = title
        category.description = description
        db.flush()
        category_id = category.id
    return category_result(request, {"id": category_id})


@router.post("/admin/categories/{category_id}/delete")
def delete_category(request: Request, category_id: int):
    require_admin(request)
    with database(True) as db:
        category = db.get(Category, category_id)
        if not category or category.is_deleted:
            raise HTTPException(404, "Категория недоступна")
        if db.scalar(
            select(Topic.id)
            .filter_by(category_id=category_id, is_deleted=0)
            .limit(1)
        ):
            raise HTTPException(
                409,
                "Сначала удалите темы категории, включая ожидающие проверки",
            )
        # Не удаляем связанные записи через ON DELETE CASCADE.
        category.is_deleted = 1
    return category_result(request, {"deleted": category_id})
