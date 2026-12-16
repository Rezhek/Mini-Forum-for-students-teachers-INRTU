from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse

from app.config import config
from app.database import init_db
from app.routers import auth, bootstrap, forum, moderation
from app.services.permissions import get_current_user

app = FastAPI(title=config.APP_NAME)
app.include_router(auth.router)
app.include_router(moderation.router)
app.include_router(bootstrap.router)
app.include_router(forum.router)


@app.on_event("startup")
def on_startup() -> None:
    init_db()


@app.get("/health")
def health_check() -> dict:
    return {"status": "ok", "app": config.APP_NAME}
