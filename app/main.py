from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from app.config import config
from app.database import init_db
from app.routers import auth
from app.services.permissions import get_current_user

app = FastAPI(title=config.APP_NAME)
app.include_router(auth.router)


@app.on_event("startup")
def on_startup() -> None:
    init_db()


@app.get("/health")
def health_check() -> dict:
    return {"status": "ok", "app": config.APP_NAME}


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    user = get_current_user(request)
    if user:
        return f"""
        <h1>{config.APP_NAME}</h1>
        <p>Вы вошли как: <b>{user['username']}</b> (роль: {user['role_name']})</p>
        <p><a href="/logout">Выйти</a></p>
        """
    return f"""
    <h1>{config.APP_NAME}</h1>
    <p>Вы не вошли в аккаунт.</p>
    <p><a href="/login">Войти</a> | <a href="/register">Регистрация</a></p>
    """