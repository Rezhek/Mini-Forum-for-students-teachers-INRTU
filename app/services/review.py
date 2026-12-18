import re

import requests
from fastapi import HTTPException
from sqlalchemy import func, select

from app.config import config
from app.models import Post, Topic


def connection_timed_out(error):
    if isinstance(error, requests.ConnectTimeout):
        return True
    # requests может назвать тайм-аут TLS-рукопожатия ошибкой чтения.
    cause = error
    while cause.__cause__ or cause.__context__:
        cause = cause.__cause__ or cause.__context__
    return isinstance(cause, TimeoutError) and (
        "handshake operation timed out" in str(cause)
    )


def request_check(text):
    return requests.post(
        "https://videocensor.ru/api/v1/analyze/text",
        headers={"X-API-Key": config.VIDEOCENSOR_API_KEY},
        json={
            "text": text,
            "language": "ru",
            "preset": "standard",
            "categories": ["profanity", "insults"],
        },
        timeout=(5, 25),
        allow_redirects=False,
    )


def check_text(text):
    """Возвращает текст и причину ручной проверки, если она нужна."""
    if len(re.findall(r"https?://", text, re.I)) >= 4:
        return text, "Возможный спам"
    if not config.VIDEOCENSOR_ENABLED:
        return text, "Автоматическая проверка отключена"
    if not config.VIDEOCENSOR_API_KEY:
        return text, "Ключ API не задан"

    try:
        try:
            response = request_check(text)
        except requests.Timeout as error:
            # Повторяем только если текст ещё не ушёл на сервер.
            if not connection_timed_out(error):
                raise
            response = request_check(text)
        if response.status_code in (402, 429):
            return text, "Достигнут лимит VideoCensor"
        if response.status_code != 200:
            return text, f"Ошибка VideoCensor ({response.status_code})"
    except requests.Timeout as error:
        if connection_timed_out(error):
            return text, "Не удалось установить соединение с VideoCensor"
        return text, "Истекло время ожидания ответа VideoCensor"
    except requests.exceptions.SSLError:
        return text, "Ошибка защищённого соединения с VideoCensor (SSL)"
    except requests.ConnectionError:
        return text, "Ошибка соединения с VideoCensor"
    except (requests.RequestException, ValueError):
        return text, "Ошибка запроса к VideoCensor"

    try:
        result = response.json()
    except ValueError:
        return text, "VideoCensor вернул некорректный JSON"

    count = result.get("flaggedCount") if isinstance(result, dict) else None
    if type(count) is not int or count < 0:
        return text, "Неизвестный ответ API"
    if count == 0:
        return text, ""
    masked = result.get("cleanText")
    if not isinstance(masked, str) or masked == text or "***" not in masked:
        return text, "Сервис не вернул текст с цензурой"
    return masked, ""


def check_topic(title, content):
    # Один запрос на тему. Первая строка — заголовок, остальные — сообщение.
    title = " ".join(title.splitlines())
    if not content:
        checked, reason = check_text(title)
        return checked, "", reason
    checked, reason = check_text(title + "\n" + content)
    if reason:
        return title, content, reason
    heading, _, body = checked.partition("\n")
    if not heading.strip() or not body.strip() or len(heading) > 160:
        return (
            title,
            content,
            "Не удалось разделить заголовок и текст после проверки",
        )
    return heading.strip(), body.strip(), ""


def check_frequency(db, user_id, content):
    # Тему без стартового сообщения учитываем по заголовку.
    cutoff = func.datetime("now", "-1 minute")
    messages = select(Post.content).where(
        Post.author_id == user_id, Post.created_at >= cutoff
    )
    has_intro = (
        select(Post.id)
        .where(Post.topic_id == Topic.id, Post.is_first_post == 1)
        .exists()
    )
    titles = select(Topic.title).where(
        Topic.author_id == user_id, Topic.created_at >= cutoff, ~has_intro
    )
    recent = db.scalars(messages.union_all(titles).limit(5)).all()
    if len(recent) >= 5:
        raise HTTPException(429, "Слишком много сообщений. Подождите минуту.")
    if any(text.casefold() == content.casefold() for text in recent):
        return "Возможный спам: повтор сообщения"
    return ""
