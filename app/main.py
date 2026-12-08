from fastapi import FastAPI
from app.config import config
from app.database import init_db

app = FastAPI(title=config.APP_NAME)


@app.on_event("startup")
def on_startup() -> None:
    init_db()


@app.get("/health")
def health_check() -> dict:
    return {"status": "ok", "app": config.APP_NAME}