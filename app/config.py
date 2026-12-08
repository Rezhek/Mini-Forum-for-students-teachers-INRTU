import os


class Config:
    APP_NAME = os.getenv("APP_NAME", "INRTU Mini-Forum")
    DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./data/forum.db")
    API_NINJAS_KEY = os.getenv("API_NINJAS_KEY", "")
    SECRET_KEY = os.getenv("SECRET_KEY", "dev-secret-key")


config = Config()