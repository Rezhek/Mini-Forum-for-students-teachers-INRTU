import os

from fastapi.templating import Jinja2Templates


def read_env(path):
    settings = {}
    if not os.path.isfile(path):
        return settings

    with open(path, encoding="utf-8-sig") as file:
        for line in file:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            name, value = line.split("=", 1)
            value = value.strip()
            if (
                len(value) >= 2
                and value[0] == value[-1]
                and value[0] in ("'", '"')
            ):
                value = value[1:-1]
            settings[name.strip()] = value
    return settings


project_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
settings = read_env(os.path.join(project_dir, ".env"))


def setting(name, default):
    # Переменные окружения имеют приоритет над файлом.
    return os.getenv(name, settings.get(name, default))


class Config:
    APP_NAME = setting("APP_NAME", "Мини-форум ИрНИТУ")
    DATABASE_URL = setting("DATABASE_URL", "sqlite:///./data/forum.db")
    # При значении 0 публикации пользователей проверяет администратор.
    VIDEOCENSOR_ENABLED = setting("VIDEOCENSOR_ENABLED", "0") == "1"
    VIDEOCENSOR_API_KEY = setting("VIDEOCENSOR_API_KEY", "")


config = Config()
templates = Jinja2Templates(
    directory=os.path.join(project_dir, "app", "templates")
)
