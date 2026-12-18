from fastapi import FastAPI, Request
from fastapi.exception_handlers import (
    http_exception_handler,
    request_validation_exception_handler,
)
from fastapi.exceptions import RequestValidationError
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException

from app.config import config, templates
from app.database import init_db
from app.routers import admin, auth, forum, profile
from app.services.permissions import get_current_user

app = FastAPI(title=config.APP_NAME)
app.mount("/static", StaticFiles(directory="app/static"), name="static")
app.include_router(auth.router)
app.include_router(admin.router)
app.include_router(profile.router)
app.include_router(forum.router)


@app.on_event("startup")
def on_startup() -> None:
    init_db()


def error_page(request, code, message, headers=None):
    titles = {
        400: "Проверьте введённые данные",
        401: "Требуется вход",
        403: "Действие недоступно",
        404: "Страница не найдена",
        405: "Действие не поддерживается",
        409: "Не удалось применить изменения",
        422: "Проверьте заполнение формы",
        429: "Слишком много сообщений",
    }
    return templates.TemplateResponse(
        request=request,
        name="error.html",
        status_code=code,
        headers=headers,
        context={
            "user": get_current_user(request),
            "code": code,
            "message": message,
            "title": titles.get(code, "Не удалось выполнить запрос"),
        },
    )


@app.exception_handler(HTTPException)
async def forum_error(request: Request, exc: HTTPException):
    # Браузеру показываем страницу ошибки, для API оставляем JSON.
    if "text/html" not in request.headers.get("accept", ""):
        return await http_exception_handler(request, exc)
    message = {
        "Not Found": "Проверьте адрес или выберите раздел на главной.",
        "Method Not Allowed": "Откройте нужную страницу через меню форума.",
    }.get(exc.detail, exc.detail)
    return error_page(request, exc.status_code, message, exc.headers)


@app.exception_handler(RequestValidationError)
async def invalid_form(request: Request, exc: RequestValidationError):
    if "text/html" not in request.headers.get("accept", ""):
        return await request_validation_exception_handler(request, exc)
    return error_page(
        request, 422, "Проверьте обязательные поля, формат и длину текста."
    )
