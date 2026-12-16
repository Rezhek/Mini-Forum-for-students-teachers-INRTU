import sqlite3

from fastapi import APIRouter, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from app.database import get_connection
from app.services.permissions import get_current_user, require_role


router = APIRouter(prefix="/moderation", tags=["moderation"])
templates = Jinja2Templates(directory="app/templates")
ALLOWED_ROLES = ["moderator", "admin"]


@router.get("", response_class=HTMLResponse)
def moderation_dashboard(request: Request):
    moderator = require_role(get_current_user(request), ALLOWED_ROLES)
    conn = get_connection()
    try:
        requests = conn.execute("""
            SELECT
                pr.id,
                pr.user_id,
                pr.request_type,
                pr.profile_type,
                pr.full_name,
                pr.group_name,
                pr.position,
                pr.institute,
                pr.irnitu_url,
                pr.created_at,
                u.username,
                pr.profile_type AS role_name
            FROM profile_requests pr
            JOIN users u ON u.id = pr.user_id
            WHERE pr.status = 'pending'
              AND pr.request_type = 'registration'
            ORDER BY pr.created_at, pr.id
        """).fetchall()
    finally:
        conn.close()

    return templates.TemplateResponse(
        request=request,
        name="moderation/dashboard.html",
        context={
            "request": request,
            "moderator": moderator,
            "profile_requests": requests,
        },
    )


@router.post("/profiles/{request_id}/approve")
def approve_registration(request: Request, request_id: int):
    moderator = require_role(get_current_user(request), ALLOWED_ROLES)
    conn = get_connection()
    try:
        profile_request = conn.execute("""
            SELECT *
            FROM profile_requests
            WHERE id = ?
              AND status = 'pending'
              AND request_type = 'registration'
        """, (request_id,)).fetchone()

        if profile_request is None:
            raise HTTPException(
                status_code=404,
                detail="Заявка не найдена или уже рассмотрена.",
            )

        profile_type = profile_request["profile_type"]
        if profile_type not in ("student", "teacher"):
            raise HTTPException(
                status_code=400,
                detail="Для этой заявки указан некорректный тип профиля.",
            )

        is_student = profile_type == "student"

        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""
            UPDATE users
            SET full_name = ?,
                group_name = ?,
                position = ?,
                institute = ?,
                irnitu_url = ?,
                display_name = COALESCE(NULLIF(display_name, ''), username),
                description = ?,
                avatar = ?,
                is_verified = 1
            WHERE id = ?
        с            raise exc
""", (
            profile_request["full_name"],
            profile_request["group_name"] if is_student else None,
            profile_request["position"] if not is_student else None,
            profile_request["institute"],
            profile_request["irnitu_url"] if not is_student else None,
            profile_request["description"] or "",
            profile_request["avatar"],
            profile_request["user_id"],
        ))

        conn.execute("""
            UPDATE profile_requests
            SET status = 'approved',
                reviewer_id = ?,
                reviewed_at = CURRENT_TIMESTAMP,
                review_reason = ''
            WHERE id = ? AND status = 'pending'
        """, (moderator["id"], request_id))

        conn.execute("""
            INSERT INTO moderation_actions
                (moderator_id, target_type, target_id, action, reason)
            VALUES (?, 'profile_request', ?, 'approve_registration', '')
        """, (moderator["id"], request_id))

        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    return RedirectResponse(
        url="/moderation",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/profiles/{request_id}/reject")
def reject_registration(
    request: Request,
    request_id: int,
    reason: str = Form(...),
):
    moderator = require_role(get_current_user(request), ALLOWED_ROLES)
    clean_reason = reason.strip()
    if not clean_reason:
        raise HTTPException(
            status_code=400,
            detail="Укажите причину отклонения заявки.",
        )

    conn = get_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        profile_request = conn.execute("""
            SELECT id
            FROM profile_requests
            WHERE id = ?
              AND status = 'pending'
              AND request_type = 'registration'
        """, (request_id,)).fetchone()

        if profile_request is None:
            raise HTTPException(
                status_code=404,
                detail="Заявка не найдена или уже рассмотрена.",
            )

        conn.execute("""
            UPDATE profile_requests
            SET status = 'rejected',
                reviewer_id = ?,
                review_reason = ?,
                reviewed_at = CURRENT_TIMESTAMP
            WHERE id = ? AND status = 'pending'
        """, (moderator["id"], clean_reason, request_id))

        conn.execute("""
            INSERT INTO moderation_actions
                (moderator_id, target_type, target_id, action, reason)
            VALUES (?, 'profile_request', ?, 'reject_registration', ?)
        """, (moderator["id"], request_id, clean_reason))

        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    return RedirectResponse(
        url="/moderation",
        status_code=status.HTTP_303_SEE_OTHER,
    )
