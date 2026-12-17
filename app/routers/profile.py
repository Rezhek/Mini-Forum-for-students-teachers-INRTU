from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates

from app.database import database, profile_exists, rows
from app.services.permissions import get_current_user, require_account, require_verified_user

templates = Jinja2Templates(directory="app/templates")
router = APIRouter(tags=["Профиль"])


@router.get("/profile")
def profile(request: Request):
    user = require_account(get_current_user(request))
    args = (user["id"],)
    with database() as db:
        data = {
            "user": dict(db.execute("""SELECT username, display_name,
                full_name, institute, group_name, position, irnitu_url, is_verified FROM users WHERE id=?""", args).fetchone()),
            "role": user["role_name"],
            "topics": rows(db, """SELECT id,title,needs_review FROM topics
                WHERE author_id=? AND is_deleted=0 ORDER BY id DESC""", args),
            "requests": rows(db, """SELECT id,request_type,status,review_reason FROM profile_requests
                WHERE user_id=? ORDER BY id DESC""", args),
        }

    if "text/html" in request.headers.get("accept", ""):
        return profile_page(request, user, data["user"], data["requests"])
    return data


def profile_page(request, user, current, history, error=None, form=None):
    return templates.TemplateResponse(
        request=request, name="profile.html",
        context={"user": user, "current": current, "form": form or current,
                 "latest": history[0] if history else None, "error": error},
        status_code=400 if error else 200,
    )


@router.post("/profile")
def edit_profile(request: Request, display_name: str = Form(..., max_length=50),
                 full_name: str | None = Form(None), institute: str | None = Form(None),
                 group_name: str | None = Form(None), position: str | None = Form(None)):
    user = require_verified_user(get_current_user(request))
    browser = "text/html" in request.headers.get("accept", "")
    with database(True) as db:
        current = db.execute("""SELECT username, display_name, full_name,
            institute, group_name, position, irnitu_url FROM users WHERE id=?""",
            (user["id"],)).fetchone()
        is_admin = user["role_name"] == "admin"
        if not is_admin and db.execute(
            "SELECT 1 FROM profile_requests WHERE user_id=? AND status='pending'",
            (user["id"],)
        ).fetchone():
            if browser:
                return RedirectResponse("/profile", status_code=303)
            raise HTTPException(409, "Уже есть заявка на проверке")

        teacher = bool(current["position"])
        profile_type = "teacher" if teacher else "student"
        field = "position" if teacher else "group_name"
        values = dict(current)
        values["display_name"] = display_name.strip()
        for name, value in (("full_name", full_name), ("institute", institute),
                            (field, position if teacher else group_name)):
            if value is not None:
                values[name] = value.strip()

        error = None
        if (teacher and group_name) or (not teacher and position):
            error = "Поле не соответствует типу профиля."
        elif not all(values[key] for key in ("display_name", "full_name", "institute", field)):
            error = "Заполните все обязательные поля."
        elif profile_exists(db, profile_type, values, user["id"]):
            error = "Профиль с такими данными уже существует или ожидает проверки."
        elif values == dict(current):
            error = "Вы не изменили данные профиля."
        if error:
            if browser:
                return profile_page(request, user, current, [], error, values)
            raise HTTPException(400, error)

        values.update(user_id=user["id"], profile_type=profile_type)
        if is_admin:
            db.execute("""UPDATE users SET display_name=:display_name, full_name=:full_name,
                       institute=:institute, group_name=:group_name, position=:position
                       WHERE id=:user_id""", values)
            # Старая заявка не должна перезаписать новые данные.
            db.execute("""UPDATE profile_requests SET status='cancelled', reviewed_at=CURRENT_TIMESTAMP
                       WHERE user_id=? AND request_type='edit' AND status='pending'""", (user["id"],))
            if browser:
                return RedirectResponse("/profile?saved=1", status_code=303)
            return {"saved": True}

        cursor = db.execute("""
            INSERT INTO profile_requests(user_id,request_type,profile_type,full_name,
                group_name,position,institute,irnitu_url,display_name)
            VALUES(:user_id,'edit',:profile_type,:full_name,:group_name,:position,
                   :institute,:irnitu_url,:display_name)
        """, values)
        if browser:
            return RedirectResponse("/profile", status_code=303)
        return {"request_id": cursor.lastrowid}
