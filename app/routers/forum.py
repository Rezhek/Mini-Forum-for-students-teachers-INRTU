
from fastapi import APIRouter, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from app.database import get_connection
from app.services.permissions import (
    get_current_user,
    require_verified_user,
)

router = APIRouter(tags=["forum"])
templates = Jinja2Templates(directory="app/templates")


def _is_moderator(user) -> bool:
    return bool(user and user.get("role_name") in ("moderator", "admin"))


@router.get("/", response_class=HTMLResponse)
def forum_home(request: Request):
    user = get_current_user(request)
    conn = get_connection()
    try:
        categories = conn.execute("""
            SELECT
                c.id, c.title, c.description,
                COUNT(t.id) AS topic_count
            FROM categories c
            LEFT JOIN topics t
                ON t.category_id = c.id
                AND t.is_deleted = 0
                AND t.is_hidden = 0
            WHERE c.is_system = 0
            GROUP BY c.id
            ORDER BY
                CASE WHEN c.title = 'Прочее' THEN 1 ELSE 0 END,
                c.title COLLATE NOCASE
        """).fetchall()
    finally:
        conn.close()

    return templates.TemplateResponse(
        request=request,
        name="forum/index.html",
        context={"request": request, "user": user, "categories": categories},
    )


@router.get("/categories/{category_id}", response_class=HTMLResponse)
def category_page(request: Request, category_id: int):
    user = get_current_user(request)
    conn = get_connection()
    try:
        category = conn.execute("""
            SELECT id, title, description
            FROM categories
            WHERE id = ? AND is_system = 0
        """, (category_id,)).fetchone()

        if category is None:
            raise HTTPException(status_code=404, detail="Категория не найдена.")

        topics = conn.execute("""
            SELECT
                t.id, t.title, t.created_at, t.updated_at, t.is_closed,
                u.username, u.full_name, u.display_name,
                (SELECT COUNT(*) FROM posts p
                 WHERE p.topic_id = t.id
                   AND p.is_deleted = 0
                   AND p.is_hidden = 0) AS post_count
            FROM topics t
            JOIN users u ON u.id = t.author_id
            WHERE t.category_id = ?
              AND t.is_deleted = 0
              AND t.is_hidden = 0
            ORDER BY t.updated_at DESC, t.created_at DESC
        """, (category_id,)).fetchall()
    finally:
        conn.close()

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
    conn = get_connection()
    try:
        topic = conn.execute("""
            SELECT
                t.id, t.title, t.created_at, t.updated_at,
                t.is_closed, t.author_id,
                c.id AS category_id, c.title AS category_title,
                u.id AS author_id, u.username, u.full_name, u.display_name
            FROM topics t
            JOIN categories c ON c.id = t.category_id
            JOIN users u ON u.id = t.author_id
            WHERE t.id = ?
              AND t.is_deleted = 0
              AND t.is_hidden = 0
        """, (topic_id,)).fetchone()

        if topic is None:
            raise HTTPException(status_code=404, detail="Тема не найдена.")

        posts = conn.execute("""
            SELECT
                p.id, p.content, p.created_at, p.updated_at,
                u.id AS author_id, u.username, u.full_name, u.display_name,
                (p.id = (
                    SELECT MIN(first_post.id)
                    FROM posts AS first_post
                    WHERE first_post.topic_id = p.topic_id
                )) AS is_first_post
            FROM posts p
            JOIN users u ON u.id = p.author_id
            WHERE p.topic_id = ?
              AND p.is_deleted = 0
              AND p.is_hidden = 0
            ORDER BY p.created_at, p.id
        """, (topic_id,)).fetchall()
    finally:
        conn.close()

    is_moderator = _is_moderator(user)
    can_manage_topic = bool(
        user
        and not topic["is_closed"]
        and (
            user["id"] == topic["author_id"]
            or is_moderator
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
            "is_moderator": is_moderator,
            "can_manage_topic": can_manage_topic,
            "can_post": bool(
                user
                and user.get("is_verified")
                and not user.get("is_banned")
            ),
        },
    )


@router.post("/topics")
def create_topic(
    request: Request,
    category_id: int = Form(...),
    title: str = Form(...),
    content: str = Form(...),
):
    user = require_verified_user(get_current_user(request))
    clean_title = title.strip()
    clean_content = content.strip()

    if not clean_title or len(clean_title) > 160:
        raise HTTPException(
            status_code=400,
            detail="Название темы должно содержать от 1 до 160 символов.",
        )
    if not clean_content or len(clean_content) > 10000:
        raise HTTPException(
            status_code=400,
            detail="Сообщение должно содержать от 1 до 10000 символов.",
        )

    conn = get_connection()
    try:
        category = conn.execute(
            "SELECT id FROM categories WHERE id = ? AND is_system = 0",
            (category_id,),
        ).fetchone()

        if category is None:
            raise HTTPException(status_code=404, detail="Категория не найдена.")

        cursor = conn.execute("""
            INSERT INTO topics (category_id, author_id, title)
            VALUES (?, ?, ?)
        """, (category_id, user["id"], clean_title))

        topic_id = cursor.lastrowid

        conn.execute("""
            INSERT INTO posts (topic_id, author_id, content)
            VALUES (?, ?, ?)
        """, (topic_id, user["id"], clean_content))

        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    return RedirectResponse(
        url=f"/topics/{topic_id}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/topics/{topic_id}/posts")
def create_post(
    request: Request,
    topic_id: int,
    content: str = Form(...),
):
    user = require_verified_user(get_current_user(request))
    clean_content = content.strip()

    if not clean_content or len(clean_content) > 10000:
        raise HTTPException(
            status_code=400,
            detail="Сообщение должно содержать от 1 до 10000 символов.",
        )

    conn = get_connection()
    try:
        topic = conn.execute("""
            SELECT id, is_closed
            FROM topics
            WHERE id = ?
              AND is_deleted = 0
              AND is_hidden = 0
        """, (topic_id,)).fetchone()

        if topic is None:
            raise HTTPException(status_code=404, detail="Тема не найдена.")

        if topic["is_closed"]:
            raise HTTPException(
                status_code=403,
                detail="Тема закрыта. Отправлять сообщения нельзя.",
            )

        conn.execute("""
            INSERT INTO posts (topic_id, author_id, content)
            VALUES (?, ?, ?)
        """, (topic_id, user["id"], clean_content))

        conn.execute("""
            UPDATE topics
            SET updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
        """, (topic_id,))

        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    return RedirectResponse(
        url=f"/topics/{topic_id}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/topics/{topic_id}/edit")
def edit_topic(
    request: Request,
    topic_id: int,
    title: str = Form(...),
):
    user = get_current_user(request)
    clean_title = title.strip()

    if not clean_title or len(clean_title) > 160:
        raise HTTPException(
            status_code=400,
            detail="Название темы должно содержать от 1 до 160 символов.",
        )

    conn = get_connection()
    try:
        topic = conn.execute("""
            SELECT author_id, is_closed
            FROM topics
            WHERE id = ? AND is_deleted = 0
        """, (topic_id,)).fetchone()

        if topic is None:
            raise HTTPException(status_code=404, detail="Тема не найдена.")

        if topic["is_closed"]:
            raise HTTPException(status_code=403, detail="Тема закрыта.")

        if not user or (
            user["id"] != topic["author_id"] and not _is_moderator(user)
        ):
            raise HTTPException(
                status_code=403,
                detail="Вы не можете редактировать эту тему.",
            )

        conn.execute("""
            UPDATE topics
            SET title = ?, updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
        """, (clean_title, topic_id))

        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    return RedirectResponse(
        url=f"/topics/{topic_id}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/topics/{topic_id}/delete")
def delete_topic(request: Request, topic_id: int):
    user = get_current_user(request)

    conn = get_connection()
    try:
        topic = conn.execute("""
            SELECT author_id, is_closed
            FROM topics
            WHERE id = ? AND is_deleted = 0
        """, (topic_id,)).fetchone()

        if topic is None:
            raise HTTPException(status_code=404, detail="Тема не найдена.")

        if topic["is_closed"]:
            raise HTTPException(status_code=403, detail="Тема закрыта.")

        if not user or (
            user["id"] != topic["author_id"] and not _is_moderator(user)
        ):
            raise HTTPException(
                status_code=403,
                detail="Вы не можете удалить эту тему.",
            )

        conn.execute("""
            UPDATE topics
            SET is_deleted = 1, updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
        """, (topic_id,))

        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    return RedirectResponse(
        url="/",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/posts/{post_id}/edit")
def edit_post(
    request: Request,
    post_id: int,
    content: str = Form(...),
):
    user = get_current_user(request)
    clean_content = content.strip()

    if not clean_content or len(clean_content) > 10000:
        raise HTTPException(
            status_code=400,
            detail="Сообщение должно содержать от 1 до 10000 символов.",
        )

    conn = get_connection()
    try:
        post = conn.execute("""
            SELECT
                p.author_id, p.topic_id,
                t.is_closed, t.is_deleted
            FROM posts p
            JOIN topics t ON t.id = p.topic_id
            WHERE p.id = ? AND p.is_deleted = 0
        """, (post_id,)).fetchone()

        if post is None:
            raise HTTPException(status_code=404, detail="Сообщение не найдено.")

        if post["is_closed"] or post["is_deleted"]:
            raise HTTPException(status_code=403, detail="Тема недоступна для изменений.")

        if not user or (
            user["id"] != post["author_id"] and not _is_moderator(user)
        ):
            raise HTTPException(
                status_code=403,
                detail="Вы не можете редактировать это сообщение.",
            )

        conn.execute("""
            UPDATE posts
            SET content = ?, updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
        """, (clean_content, post_id))

        conn.execute("""
            UPDATE topics
            SET updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
        """, (post["topic_id"],))

        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    return RedirectResponse(
        url=f"/topics/{post['topic_id']}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/posts/{post_id}/delete")
def delete_post(request: Request, post_id: int):
    user = get_current_user(request)

    conn = get_connection()
    try:
        post = conn.execute("""
            SELECT
                p.author_id, p.topic_id,
                t.is_closed, t.is_deleted,
                (p.id = (
                    SELECT MIN(first_post.id)
                    FROM posts AS first_post
                    WHERE first_post.topic_id = p.topic_id
                )) AS is_first_post
            FROM posts p
            JOIN topics t ON t.id = p.topic_id
            WHERE p.id = ? AND p.is_deleted = 0
        """, (post_id,)).fetchone()

        if post is None:
            raise HTTPException(status_code=404, detail="Сообщение не найдено.")

        if post["is_closed"] or post["is_deleted"]:
            raise HTTPException(status_code=403, detail="Тема недоступна для изменений.")

        if not user or (
            user["id"] != post["author_id"] and not _is_moderator(user)
        ):
            raise HTTPException(
                status_code=403,
                detail="Вы не можете удалить это сообщение.",
            )

        if post["is_first_post"]:
            raise HTTPException(
                status_code=400,
                detail="Первое сообщение темы нельзя удалить отдельно. Удалите всю тему.",
            )

        conn.execute("""
            UPDATE posts
            SET is_deleted = 1, updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
        """, (post_id,))

        conn.execute("""
            UPDATE topics
            SET updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
        """, (post["topic_id"],))

        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    return RedirectResponse(
        url=f"/topics/{post['topic_id']}",
        status_code=status.HTTP_303_SEE_OTHER,
    )
