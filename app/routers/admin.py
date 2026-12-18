from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app.config import templates
from app.database import database, rows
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
        categories = rows(
            db,
            """
            SELECT c.id, c.title, c.description, COUNT(t.id) AS topic_count
            FROM categories c LEFT JOIN topics t ON t.category_id=c.id
                AND t.is_deleted=0
            WHERE c.is_deleted=0 GROUP BY c.id ORDER BY c.title
            """,
        )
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
        item = db.execute(
            """
            SELECT * FROM profile_requests
            WHERE id=? AND status='pending'
            """,
            (request_id,),
        ).fetchone()
        if not item:
            raise HTTPException(404, "Заявка не найдена или уже рассмотрена")
        if actor["id"] == item["user_id"]:
            raise HTTPException(403, "Нельзя проверять свою заявку")
        if approve:
            db.execute(
                """
                UPDATE users
                SET full_name=:full_name, group_name=:group_name,
                    position=:position, institute=:institute,
                    irnitu_url=:irnitu_url,
                    display_name=COALESCE(
                        NULLIF(:display_name, ''), display_name, username
                    ),
                    is_verified=CASE WHEN :request_type='registration'
                        THEN 1 ELSE is_verified END
                WHERE id=:user_id
                """,
                dict(item),
            )
        decision = "approved" if approve else "rejected"
        db.execute(
            """
            UPDATE profile_requests SET status=?, reviewer_id=?,
                reviewed_at=CURRENT_TIMESTAMP, review_reason=? WHERE id=?
            """,
            (decision, actor["id"], reason, request_id),
        )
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
        result = {
            "profiles": rows(
                db,
                """
                SELECT pr.id, pr.user_id, pr.request_type, pr.profile_type,
                    pr.full_name, pr.group_name, pr.position, pr.institute,
                    pr.irnitu_url,
                    pr.display_name, pr.status, pr.created_at, u.username,
                    u.full_name AS old_full_name, u.institute AS old_institute,
                    u.group_name AS old_group_name, u.position AS old_position,
                    u.display_name AS old_display_name
                FROM profile_requests pr
                JOIN users u ON u.id=pr.user_id WHERE pr.status='pending'
                ORDER BY pr.id
                """,
            ),
            "topics": rows(
                db,
                """
                SELECT t.id, t.title, u.username, t.author_id, t.review_reason,
                    t.pending_edit,
                    (SELECT content FROM posts WHERE topic_id=t.id
                        AND is_first_post=1) AS content
                FROM topics t JOIN users u ON u.id=t.author_id
                WHERE needs_review=1 AND is_deleted=0 ORDER BY t.id
                """,
            ),
            "posts": rows(
                db,
                """
                SELECT p.id, p.topic_id, t.title, u.username, p.author_id,
                    p.content, p.review_reason, p.pending_edit
                FROM posts p JOIN topics t ON p.topic_id=t.id JOIN users u
                    ON u.id=p.author_id
                WHERE p.needs_review=1 AND p.is_deleted=0 AND t.is_deleted=0
                ORDER BY p.id
                """,
            ),
        }
        return result


@router.post("/moderation/topics/{topic_id}/close")
def close_topic(request: Request, topic_id: int, closed: bool = Form(True)):
    require_admin(request)
    with database(True) as db:
        if not db.execute(
            """
            UPDATE topics SET is_closed=? WHERE id=? AND is_deleted=0
                AND category_id IN (
                    SELECT id FROM categories WHERE is_deleted=0
                )
            """,
            (closed, topic_id),
        ).rowcount:
            raise HTTPException(404, "Тема недоступна")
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
        item = db.execute(
            f"""
            SELECT * FROM {kind} WHERE id=? AND needs_review=1
                AND is_deleted=0
            """,
            (item_id,),
        ).fetchone()
        if not item:
            raise HTTPException(404, "Нет такой публикации в очереди")
        if (
            kind == "posts"
            and not db.execute(
                "SELECT 1 FROM topics WHERE id=? AND is_deleted=0",
                (item["topic_id"],),
            ).fetchone()
        ):
            raise HTTPException(
                404, "Тема удалена. Рассмотреть сообщение уже нельзя."
            )
        comment = "" if approve else required(reason)
        # При отказе отклоняем только правку, сохраняя исходный текст.
        if item["pending_edit"] is not None:
            field = "title" if kind == "topics" else "content"
            if approve:
                db.execute(
                    f"""
                    UPDATE {kind} SET {field}=pending_edit,
                        edited_at=CURRENT_TIMESTAMP
                    WHERE id=? AND {field} != pending_edit
                    """,
                    (item_id,),
                )
            db.execute(
                f"""
                UPDATE {kind} SET pending_edit=NULL, needs_review=0,
                    review_reason=?,
                updated_at=CURRENT_TIMESTAMP WHERE id=?
                """,
                (comment, item_id),
            )
        else:
            db.execute(
                f"""
                UPDATE {kind} SET needs_review=0, is_hidden=0, is_deleted=?,
                    review_reason=?,
                updated_at=CURRENT_TIMESTAMP WHERE id=?
                """,
                (not approve, comment, item_id),
            )
        if kind == "posts":
            db.execute(
                "UPDATE topics SET updated_at=CURRENT_TIMESTAMP WHERE id=?",
                (item["topic_id"],),
            )
    if request.query_params.get("dashboard"):
        return RedirectResponse("/moderation", status_code=303)
    return {"approved": approve}


def users():
    with database() as db:
        return rows(
            db,
            """
            SELECT u.id, username, display_name, r.name AS role, is_verified,
                CASE WHEN mute_until>CURRENT_TIMESTAMP THEN mute_until END
                AS mute_until,
                CASE WHEN mute_until>CURRENT_TIMESTAMP THEN mute_reason END
                AS mute_reason
            FROM users u JOIN roles r ON r.id=u.role_id WHERE u.id>0
            ORDER BY username
            """,
        )


@router.post("/admin/users/{user_id}/admin")
def set_admin(request: Request, user_id: int, grant: bool = Form(...)):
    owner = require_admin(request)
    if not owner["is_owner"] or user_id == owner["id"]:
        raise HTTPException(
            403, "Только владелец может менять права других пользователей."
        )
    with database(True) as db:
        target = db.execute(
            """
            SELECT r.name AS role, u.position, u.mute_until>CURRENT_TIMESTAMP
                AS muted
            FROM users u JOIN roles r ON r.id=u.role_id
            WHERE u.id=? AND u.id>0 AND u.is_verified=1
            """,
            (user_id,),
        ).fetchone()
        if not target:
            raise HTTPException(404, "Подтверждённый пользователь не найден.")
        if target["muted"]:
            raise HTTPException(409, "Сначала снимите мут.")
        if grant == (target["role"] == "admin"):
            raise HTTPException(409, "Эти права уже установлены.")
        # У преподавателя заполнена должность, у студента — группа.
        role = (
            "admin"
            if grant
            else ("teacher" if target["position"] else "student")
        )
        db.execute(
            "UPDATE users SET role_id=(SELECT id FROM roles "
            "WHERE name=?) WHERE id=?",
            (role, user_id),
        )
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
        result = db.execute(
            """
            UPDATE users SET mute_until=datetime('now', ?), mute_reason=?
            WHERE id=? AND id>0 AND role_id IN (
                SELECT id FROM roles WHERE name IN ('student', 'teacher')
            )
            """,
            (f"+{hours} hours", required(reason), user_id),
        )
        if not result.rowcount:
            raise HTTPException(
                400, "Мут доступен только для студентов и преподавателей"
            )
    if request.query_params.get("dashboard"):
        return RedirectResponse("/moderation#users", status_code=303)
    return {"hours": hours}


@router.post("/admin/users/{user_id}/unmute")
def unmute(request: Request, user_id: int):
    require_admin(request)
    with database(True) as db:
        if not db.execute(
            """
            UPDATE users SET mute_until=NULL, mute_reason=NULL
            WHERE id=? AND mute_until>CURRENT_TIMESTAMP
            """,
            (user_id,),
        ).rowcount:
            raise HTTPException(404, "Активного мута нет")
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
        for row in db.execute("SELECT id,title,is_deleted FROM categories"):
            if (
                row["id"] != category_id
                and row["title"].casefold() == title.casefold()
            ):
                if row["is_deleted"] and not category_id:
                    db.execute(
                        "UPDATE categories SET is_deleted=0, title=?, "
                        "description=? WHERE id=?",
                        (title, description, row["id"]),
                    )
                    return category_result(request, {"id": row["id"]})
                raise HTTPException(409, "Категория уже существует")
        if category_id:
            if not db.execute(
                """
                UPDATE categories SET title=?, description=?
                WHERE id=? AND is_deleted=0
                """,
                (title, description, category_id),
            ).rowcount:
                raise HTTPException(404, "Категория недоступна")
        else:
            category_id = db.execute(
                "INSERT INTO categories(title,description) VALUES (?,?)",
                (title, description),
            ).lastrowid
    return category_result(request, {"id": category_id})


@router.post("/admin/categories/{category_id}/delete")
def delete_category(request: Request, category_id: int):
    require_admin(request)
    with database(True) as db:
        row = db.execute(
            "SELECT title FROM categories WHERE id=? AND is_deleted=0",
            (category_id,),
        ).fetchone()
        if not row:
            raise HTTPException(404, "Категория недоступна")
        if db.execute(
            "SELECT 1 FROM topics WHERE category_id=? AND is_deleted=0",
            (category_id,),
        ).fetchone():
            raise HTTPException(
                409,
                "Сначала удалите темы категории, включая ожидающие проверки",
            )
        # Не удаляем связанные записи через ON DELETE CASCADE.
        db.execute(
            "UPDATE categories SET is_deleted=1 WHERE id=?", (category_id,)
        )
    return category_result(request, {"deleted": category_id})
