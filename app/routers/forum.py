from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app.config import templates
from app.database import database, empty_forum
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
            registration = db.execute(
                """
                SELECT status, review_reason FROM profile_requests
                WHERE user_id=? AND request_type='registration'
                ORDER BY id DESC LIMIT 1
                """,
                (user["id"],),
            ).fetchone()
        categories = db.execute("""
            SELECT
                c.id, c.title, c.description,
                COUNT(t.id) AS topic_count
            FROM categories c
            LEFT JOIN topics t
                ON t.category_id = c.id
                AND t.is_deleted = 0
                AND t.is_hidden = 0
            WHERE c.is_deleted=0
            GROUP BY c.id
            ORDER BY
                CASE WHEN c.title = 'Прочее' THEN 1 ELSE 0 END,
                c.title COLLATE NOCASE
        """).fetchall()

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
        category = db.execute(
            """
            SELECT id, title, description
            FROM categories
            WHERE id = ? AND is_deleted=0
            """,
            (category_id,),
        ).fetchone()

        if category is None:
            raise HTTPException(
                status_code=404, detail="Категория не найдена."
            )

        topics = db.execute(
            """
            SELECT
                t.id, t.author_id, t.title, t.created_at, t.updated_at,
                t.is_closed,
                u.username, u.display_name,
                (SELECT COUNT(*) FROM posts p
                 WHERE p.topic_id = t.id
                   AND p.is_first_post = 0
                   AND p.is_deleted = 0
                   AND p.is_hidden = 0) AS post_count
            FROM topics t
            JOIN users u ON u.id = t.author_id
            WHERE t.category_id = ?
                AND t.is_deleted = 0
                AND t.is_hidden = 0
            ORDER BY t.updated_at DESC, t.created_at DESC
            """,
            (category_id,),
        ).fetchall()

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
        topic = db.execute(
            """
            SELECT
                t.id, t.title, t.created_at, t.edited_at,
                t.is_closed, t.author_id,
                c.id AS category_id, c.title AS category_title,
                u.username, u.display_name
            FROM topics t
            JOIN categories c ON c.id = t.category_id
            JOIN users u ON u.id = t.author_id
            WHERE t.id = ?
                AND t.is_deleted = 0
                AND t.is_hidden = 0
            """,
            (topic_id,),
        ).fetchone()

        if topic is None:
            raise HTTPException(status_code=404, detail="Тема не найдена.")

        posts = db.execute(
            """
            SELECT
                p.id, p.content, p.created_at, p.edited_at,
                u.id AS author_id, u.username, u.display_name,
                p.is_first_post
            FROM posts p
            JOIN users u ON u.id = p.author_id
            WHERE p.topic_id = ?
                AND p.is_deleted = 0
                AND p.is_hidden = 0
            ORDER BY p.created_at, p.id
            """,
            (topic_id,),
        ).fetchall()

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
    if not db.execute(
        "SELECT id FROM categories WHERE id=? AND is_deleted=0", (category_id,)
    ).fetchone():
        raise HTTPException(404, "Категория недоступна")


def check_open_topic(db, topic_id):
    topic = db.execute(
        "SELECT is_closed FROM topics WHERE id=? AND "
        "is_deleted=0 AND is_hidden=0",
        (topic_id,),
    ).fetchone()
    if not topic:
        raise HTTPException(404, "Тема не найдена")
    if topic["is_closed"]:
        raise HTTPException(403, "Тема закрыта")


def editable_item(db, kind, item_id, user, deleting):
    if kind == "topics":
        item = db.execute(
            """
            SELECT id AS topic_id, author_id, is_closed, title, pending_edit, 0
                AS first_post
            FROM topics WHERE id=? AND is_deleted=0 AND is_hidden=0
            """,
            (item_id,),
        ).fetchone()
        field = "title"
    else:
        item = db.execute(
            """
            SELECT p.topic_id, p.author_id, t.is_closed, p.content,
                p.pending_edit,
            p.is_first_post AS first_post
            FROM posts p JOIN topics t ON p.topic_id=t.id
            WHERE p.id=? AND p.is_deleted=0 AND p.is_hidden=0
                AND t.is_deleted=0 AND t.is_hidden=0
            """,
            (item_id,),
        ).fetchone()
        field = "content"
    if not item:
        raise HTTPException(404, "Публикация не найдена")
    if item["author_id"] != user["id"] and not (deleting and _is_admin(user)):
        raise HTTPException(403, "Недостаточно прав")
    if item["is_closed"] and not (deleting and _is_admin(user)):
        raise HTTPException(403, "Тема закрыта")
    return item, field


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
        topic_id = db.execute(
            """
            INSERT INTO topics(category_id, author_id, title, is_hidden,
                needs_review, review_reason, updated_at)
            VALUES(?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            """,
            (
                category_id,
                user["id"],
                title,
                bool(reason),
                bool(reason),
                reason,
            ),
        ).lastrowid
        # Первый ответ в пустой теме остаётся обычным ответом.
        if content:
            db.execute(
                """
                INSERT INTO posts(topic_id, author_id, content, is_first_post)
                VALUES(?, ?, ?, 1)
                """,
                (topic_id, user["id"], content),
            )
    return publication_result(request, topic_id, reason, category_id)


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
        check_open_topic(db, topic_id)
        db.execute(
            """
            INSERT INTO posts(topic_id, author_id, content, is_hidden,
                needs_review, review_reason, updated_at)
            VALUES(?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            """,
            (
                topic_id,
                user["id"],
                content,
                bool(reason),
                bool(reason),
                reason,
            ),
        )
        if not reason:
            db.execute(
                "UPDATE topics SET updated_at=CURRENT_TIMESTAMP WHERE id=?",
                (topic_id,),
            )
    return publication_result(request, topic_id, reason)


def same_text(first, second):
    # Браузер может отправить переносы строк Windows вместо обычных LF.
    return second is not None and first.strip().replace(
        "\r\n", "\n"
    ) == second.strip().replace("\r\n", "\n")


def change_item(request, kind, item_id, text=None):
    deleting = text is None
    user = get_current_user(request)
    if deleting:
        require_verified_user(user)
    else:
        require_writer(user)
    reason = ""
    if not deleting:
        text = clean(text)
        with database() as db:
            item, field = editable_item(db, kind, item_id, user, deleting)
        if same_text(text, item[field]) or (
            not _is_admin(user) and same_text(text, item["pending_edit"])
        ):
            return RedirectResponse(
                f"/topics/{item['topic_id']}?unchanged=1", status_code=303
            )
        if not _is_admin(user):
            text, reason = check_text(text)
    with database(True) as db:
        item, field = editable_item(db, kind, item_id, user, deleting)
        topic_id = item["topic_id"]
        # После цензуры текст тоже может совпасть с опубликованным.
        if not deleting and same_text(text, item[field]):
            return RedirectResponse(
                f"/topics/{topic_id}?unchanged=1", status_code=303
            )
        # Имена таблиц и полей задаются только в коде маршрутов.
        if deleting:
            if item["first_post"]:
                raise HTTPException(
                    400, "Первое сообщение удаляется вместе с темой"
                )
            db.execute(
                f"UPDATE {kind} SET is_deleted=1,review_reason='' WHERE id=?",
                (item_id,),
            )
        else:
            if reason:
                # Пока правка на проверке, на форуме остаётся исходная версия.
                db.execute(
                    f"""
                    UPDATE {kind} SET pending_edit=?, needs_review=1,
                        review_reason=?
                    WHERE id=?
                    """,
                    (text.strip(), reason, item_id),
                )
            else:
                db.execute(
                    f"""
                    UPDATE {kind} SET {field}=?, pending_edit=NULL,
                        needs_review=0,
                        review_reason='', edited_at=CURRENT_TIMESTAMP,
                        updated_at=CURRENT_TIMESTAMP WHERE id=?
                    """,
                    (text.strip(), item_id),
                )
        db.execute(
            "UPDATE topics SET updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (topic_id,),
        )
    if deleting and kind == "topics":
        return RedirectResponse("/", status_code=303)
    return publication_result(request, topic_id, reason)


@router.post("/topics/{topic_id}/edit")
def edit_topic(
    request: Request, topic_id: int, title: str = Form(..., max_length=160)
):
    return change_item(request, "topics", topic_id, title)


@router.post("/topics/{topic_id}/delete")
def delete_topic(request: Request, topic_id: int):
    return change_item(request, "topics", topic_id)


@router.post("/posts/{post_id}/edit")
def edit_post(
    request: Request, post_id: int, content: str = Form(..., max_length=10000)
):
    return change_item(request, "posts", post_id, content)


@router.post("/posts/{post_id}/delete")
def delete_post(request: Request, post_id: int):
    return change_item(request, "posts", post_id)
