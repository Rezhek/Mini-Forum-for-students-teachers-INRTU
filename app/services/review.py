import re

import requests
from fastapi import HTTPException

from app.config import config


def check_text(text):
    """Возвращает текст и причину ручной проверки, если она нужна."""
    if len(re.findall(r"https?://", text, re.I)) >= 4:
        return text, "Возможный спам"
    if not config.VIDEOCENSOR_ENABLED:
        return text, "Автоматическая проверка отключена"
    if not config.VIDEOCENSOR_API_KEY:
        return text, "Ключ API не задан"

    try:
        response = requests.post(
            "https://videocensor.ru/api/v1/analyze/text",
            headers={"X-API-Key": config.VIDEOCENSOR_API_KEY},
            json={
                "text": text,
                "language": "ru",
                "preset": "standard",
                "categories": ["profanity", "insults"],
            },
            timeout=(5, 15),
            allow_redirects=False,
        )
        if response.status_code in (402, 429):
            return text, "Достигнут лимит VideoCensor"
        if response.status_code != 200:
            return text, f"Ошибка VideoCensor ({response.status_code})"
        result = response.json()
    except (requests.RequestException, ValueError):
        return text, "Ошибка запроса к VideoCensor"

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
    recent = db.execute(
        """
        SELECT content FROM posts WHERE author_id=?
            AND created_at >= datetime('now', '-1 minute')
        UNION ALL
        SELECT title FROM topics t WHERE t.author_id=?
            AND t.created_at >= datetime('now', '-1 minute')
            AND NOT EXISTS (
                SELECT 1 FROM posts p
                WHERE p.topic_id=t.id AND p.is_first_post=1
            )
        """,
        (user_id, user_id),
    ).fetchall()
    if len(recent) >= 5:
        raise HTTPException(429, "Слишком много сообщений. Подождите минуту.")
    if any(row[0].casefold() == content.casefold() for row in recent):
        return "Возможный спам: повтор сообщения"
    return ""
