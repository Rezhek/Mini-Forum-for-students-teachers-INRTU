from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import and_, func, select

from app.config import templates
from app.database import database, empty_forum
from app.models import Category, Post, ProfileRequest, Topic, User
from app.services.permissions import (
    get_current_user,
    require_verified_user,
    require_writer,
)
from app.services.review import check_frequency, check_text, check_topic

router = APIRouter(tags=["forum"])


def _is_admin(user) -> bool:
    return bool(user and user.get("role_name") == "admin")


@router.get("/", response_class=HTMLResponse)
def forum_home(request: Request):
    user = get_current_user(request)
    with database() as db:
        if not user and empty_forum(db):
            return RedirectResponse("/setup", status_code=303)

        registration = None
        if user and not user["is_verified"]:
            registration = db.scalar(
                select(ProfileRequest)
                .filter_by(user_id=user["id"], request_type="registration")
                .order_by(ProfileRequest.id.desc())
                .limit(1)
            )
        categories = db.execute(
            select(
                Category.id,
                Category.title,
                Category.description,
                func.count(Topic.id).label("topic_count"),
            )
            .outerjoin(
                Topic,
                and_(
                    Topic.category_id == Category.id,
                    Topic.is_deleted == 0,
                    Topic.is_hidden == 0,
                ),
            )
            .where(Category.is_deleted == 0)
            .group_by(Category.id)
            .order_by(
                Category.title == "Прочее", Category.title.collate("NOCASE")
            )
        ).all()

    return templates.TemplateResponse(
        request=request,
        name="forum/index.html",
        context={
            "request": request,
            "user": user,
            "categories": categories,
            "registration": registration,
        },
    )


@router.get("/categories/{category_id}", response_class=HTMLResponse)
def category_page(request: Request, category_id: int):
    user = get_current_user(request)
    with database() as db:
        category = db.scalar(
            select(Category).filter_by(id=category_id, is_deleted=0)
        )

        if category is None:
            raise HTTPException(
                status_code=404, detail="Категория не найдена."
            )

        # Стартовый текст темы не входит в число ответов.
        topics = (
            db.execute(
                select(
                    Topic.id,
                    Topic.author_id,
                    Topic.title,
                    Topic.created_at,
                    Topic.updated_at,
                    Topic.is_closed,
                    User.username,
                    User.display_name,
                    func.count(Post.id).label("post_count"),
                )
                .join(Topic.author)
                .outerjoin(
                    Post,
                    and_(
                        Post.topic_id == Topic.id,
                        Post.is_first_post == 0,
                        Post.is_deleted == 0,
                        Post.is_hidden == 0,
                    ),
                )
                .where(
                    Topic.category_id == category_id,
                    Topic.is_deleted == 0,
                    Topic.is_hidden == 0,
                )
                .group_by(Topic.id)
                .order_by(Topic.updated_at.desc(), Topic.created_at.desc())
            )
            .mappings()
            .all()
        )

    return templates.TemplateResponse(
        request=request,
        name="forum/category.html",
        context={
            "request": request,
            "user": user,
            "category": category,
            "topics": topics,
        },
    )


@router.get("/topics/{topic_id}", response_class=HTMLResponse)
def topic_page(request: Request, topic_id: int):
    user = get_current_user(request)
    with database() as db:
        topic = (
            db.execute(
                select(
                    Topic.id,
                    Topic.title,
                    Topic.created_at,
                    Topic.edited_at,
                    Topic.is_closed,
                    Topic.author_id,
                    Topic.category_id,
                    Category.title.label("category_title"),
                    User.username,
                    User.display_name,
                )
                .join(Topic.category)
                .join(Topic.author)
                .where(
                    Topic.id == topic_id,
                    Topic.is_deleted == 0,
                    Topic.is_hidden == 0,
                )
            )
            .mappings()
            .first()
        )

        if topic is None:
            raise HTTPException(status_code=404, detail="Тема не найдена.")

        posts = (
            db.execute(
                select(
                    Post.id,
                    Post.content,
                    Post.created_at,
                    Post.edited_at,
                    Post.author_id,
                    User.username,
                    User.display_name,
                    Post.is_first_post,
                )
                .join(Post.author)
                .where(
                    Post.topic_id == topic_id,
                    Post.is_deleted == 0,
                    Post.is_hidden == 0,
                )
                .order_by(Post.created_at, Post.id)
            )
            .mappings()
            .all()
        )

    is_admin = _is_admin(user)
    can_manage_topic = bool(
        user
        and (
            is_admin
            or (user["id"] == topic["author_id"] and not topic["is_closed"])
        )
    )

    return templates.TemplateResponse(
        request=request,
        name="forum/topic.html",
        context={
            "request": request,
            "user": user,
            "topic": topic,
            "posts": posts,
            "is_admin": is_admin,
            "can_manage_topic": can_manage_topic,
            "can_post": bool(
                user
                and (user.get("is_verified") or is_admin)
                and not user.get("mute_until")
            ),
        },
    )


def publication_result(request, topic_id, reason, category_id=None):
    if reason:
        if "text/html" in request.headers.get("accept", ""):
            # Новая тема пока скрыта, поэтому возвращаем автора в категорию.
            path = (
                f"/categories/{category_id}"
                if category_id is not None
                else f"/topics/{topic_id}"
            )
            return RedirectResponse(path + "?pending=1", status_code=303)
        return {
            "status": "pending",
            "message": "Публикация отправлена на проверку",
        }
    return RedirectResponse(f"/topics/{topic_id}", status_code=303)


def clean(text):
    if not text.strip():
        raise HTTPException(400, "Введите текст")
    return text.strip()


# Проверяем доступ до запроса к VideoCensor и повторно перед записью:
# за время ответа сервиса тему могут закрыть или удалить.
def check_category(db, category_id):
    category = db.get(Category, category_id)
    if not category or category.is_deleted:
        raise HTTPException(404, "Категория недоступна")


def check_open_topic(db, topic_id):
    topic = db.get(Topic, topic_id)
    if not topic or topic.is_deleted or topic.is_hidden:
        raise HTTPException(404, "Тема не найдена")
    if topic.is_closed:
        raise HTTPException(403, "Тема закрыта")
    return topic


def editable_item(db, model, item_id, user, deleting):
    item = db.get(model, item_id)
    if not item or item.is_deleted or item.is_hidden:
        raise HTTPException(404, "Публикация не найдена")
    topic = item if model is Topic else item.topic
    if topic.is_deleted or topic.is_hidden:
        raise HTTPException(404, "Публикация не найдена")
    if not (deleting and _is_admin(user)):
        if item.author_id != user["id"]:
            raise HTTPException(403, "Недостаточно прав")
        if topic.is_closed:
            raise HTTPException(403, "Тема закрыта")
    return item, topic


@router.post("/topics")
def create_topic(
    request: Request,
    category_id: int = Form(...),
    title: str = Form(..., max_length=160),
    content: str = Form("", max_length=10000),
):
    user = require_writer(get_current_user(request))
    title, content = clean(title), content.strip()
    reason = ""
    if not _is_admin(user):
        with database() as db:
            check_category(db, category_id)
            reason = check_frequency(db, user["id"], content or title)
        if not reason:
            title, content, reason = check_topic(title, content)
    with database(True) as db:
        if not _is_admin(user):
            reason = (
                check_frequency(db, user["id"], content or title) or reason
            )
        check_category(db, category_id)
        topic = Topic(
            category_id=category_id,
            author_id=user["id"],
            title=title,
            is_hidden=bool(reason),
            needs_review=bool(reason),
            review_reason=reason,
        )
        db.add(topic)
        # SQLAlchemy сама подставит ID новой темы в стартовое сообщение.
        if content:
            db.add(
                Post(
                    topic=topic,
                    author_id=user["id"],
                    content=content,
                    is_first_post=1,
                )
            )
    return publication_result(request, topic.id, reason, category_id)


@router.post("/topics/{topic_id}/posts")
def create_post(
    request: Request, topic_id: int, content: str = Form(..., max_length=10000)
):
    user = require_writer(get_current_user(request))
    content = clean(content)
    reason = ""
    if not _is_admin(user):
        with database() as db:
            check_open_topic(db, topic_id)
            reason = check_frequency(db, user["id"], content)
        if not reason:
            content, reason = check_text(content)
    with database(True) as db:
        if not _is_admin(user):
            reason = check_frequency(db, user["id"], content) or reason
        topic = check_open_topic(db, topic_id)
        db.add(
            Post(
                topic=topic,
                author_id=user["id"],
                content=content,
                is_hidden=bool(reason),
                needs_review=bool(reason),
                review_reason=reason,
            )
        )
        if not reason:
            topic.updated_at = func.current_timestamp()
    return publication_result(request, topic_id, reason)


def same_text(first, second):
    # Браузер может отправить переносы строк Windows вместо обычных LF.
    return second is not None and first.strip().replace(
        "\r\n", "\n"
    ) == second.strip().replace("\r\n", "\n")


def change_item(request, model, item_id, text=None):
    deleting = text is None
    user = get_current_user(request)
    field = "title" if model is Topic else "content"
    reason = ""
    if deleting:
        require_verified_user(user)
    else:
        require_writer(user)
        text = clean(text)
        with database() as db:
            item, topic = editable_item(db, model, item_id, user, deleting)
            if same_text(text, getattr(item, field)) or (
                not _is_admin(user) and same_text(text, item.pending_edit)
            ):
                return RedirectResponse(
                    f"/topics/{topic.id}?unchanged=1", status_code=303
                )
        if not _is_admin(user):
            text, reason = check_text(text)

    with database(True) as db:
        item, topic = editable_item(db, model, item_id, user, deleting)
        if deleting:
            if model is Post and item.is_first_post:
                raise HTTPException(
                    400, "Первое сообщение удаляется вместе с темой"
                )
            item.is_deleted = 1
            item.review_reason = ""
        elif same_text(text, getattr(item, field)):
            # После цензуры текст тоже может совпасть с опубликованным.
            return RedirectResponse(
                f"/topics/{topic.id}?unchanged=1", status_code=303
            )
        elif reason:
            # До одобрения читатели видят прежнюю версию.
            item.pending_edit = text.strip()
            item.needs_review = 1
            item.review_reason = reason
        else:
            setattr(item, field, text.strip())
            item.pending_edit = None
            item.needs_review = 0
            item.review_reason = ""
            item.edited_at = func.current_timestamp()
            item.updated_at = func.current_timestamp()
        topic.updated_at = func.current_timestamp()
    if deleting and model is Topic:
        return RedirectResponse("/", status_code=303)
    return publication_result(request, topic.id, reason)


@router.post("/topics/{topic_id}/edit")
def edit_topic(
    request: Request, topic_id: int, title: str = Form(..., max_length=160)
):
    return change_item(request, Topic, topic_id, title)


@router.post("/topics/{topic_id}/delete")
def delete_topic(request: Request, topic_id: int):
    return change_item(request, Topic, topic_id)


@router.post("/posts/{post_id}/edit")
def edit_post(
    request: Request, post_id: int, content: str = Form(..., max_length=10000)
):
    return change_item(request, Post, post_id, content)


@router.post("/posts/{post_id}/delete")
def delete_post(request: Request, post_id: int):
    return change_item(request, Post, post_id)
