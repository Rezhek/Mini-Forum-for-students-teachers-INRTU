from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app.config import config
from app.database import init_db
from app.routers import admin, auth, forum, profile

app = FastAPI(title=config.APP_NAME)
app.mount("/static", StaticFiles(directory="app/static"), name="static")
app.include_router(auth.router)
app.include_router(admin.router)
app.include_router(profile.router)
app.include_router(forum.router)


@app.on_event("startup")
def on_startup() -> None:
    init_db()


@app.get("/health")
def health_check() -> dict:
    return {"status": "ok", "app": config.APP_NAME}
