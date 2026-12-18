import pytest
from fastapi import FastAPI, HTTPException, Request
from sqlalchemy import func, inspect, select, update
from sqlalchemy.exc import IntegrityError

from app.config import config
from app.database import database, init_db
from app.models import (
    Category,
    LoginSession,
    Post,
    ProfileRequest,
    Role,
    Topic,
    User,
)
from app.routers import admin as api
from app.routers import auth, forum, profile
from app.services import review
from app.services.permissions import digest, get_current_user


def client(token):
    cookie = ("forum_session=" + token).encode()
    return Request(
        {
            "type": "http",
            "query_string": b"",
            "app": FastAPI(),
            "headers": [(b"cookie", cookie)],
        }
    )


@pytest.fixture
def users(tmp_path, monkeypatch):
    # У каждого теста своя база, рабочие данные форума не затрагиваются.
    monkeypatch.setattr(config, "DATABASE_URL", str(tmp_path / "test.db"))
    monkeypatch.setattr(config, "VIDEOCENSOR_ENABLED", True)
    monkeypatch.setattr(config, "VIDEOCENSOR_API_KEY", "")
    init_db()
    init_db()
    with database(True) as db:
        for name in ("admin", "student", "teacher"):
            account = User(
                username=name,
                password_hash=digest("pass"),
                is_verified=1,
                role=db.scalar(select(Role).filter_by(name=name)),
            )
            if name == "student":
                account.full_name = "Студент"
                account.institute = "ИИТ"
                account.group_name = "Г1"
            db.add(
                LoginSession(
                    user=account,
                    token_hash=digest(name),
                    expires=func.datetime("now", "+1 day"),
                )
            )
    return client("admin"), client("student"), client("teacher")


def test_login(users):
    assert not get_current_user(client("1"))
    response = auth.login(client(""), "student", "pass")
    token = response.headers["set-cookie"].split(";")[0].split("=")[1]
    request = client(token)
    assert get_current_user(request)["username"] == "student"
    auth.logout(request)
    assert get_current_user(request) is None


def test_registration(users):
    admin, student, teacher = users
    auth.register(
        client(""),
        "newuser",
        "pass",
        "student",
        "Тест",
        "ИИТ",
        "Группа",
        "",
        "",
    )
    api.approve_profile(admin, 1)
    with database() as db:
        assert db.scalar(
            select(User.is_verified).filter_by(username="newuser")
        )


def test_profile(users):
    admin, user, teacher = users
    profile.edit_profile(user, "Student", None, None, None, None)
    assert not profile.profile(user).context["current"]["display_name"]
    api.approve_profile(admin, 1)
    assert (
        profile.profile(user).context["current"]["display_name"] == "Student"
    )
    profile.edit_profile(user, "Other", None, None, None, None)
    api.reject_profile(admin, 2, "Нет")
    assert (
        profile.profile(user).context["current"]["display_name"] == "Student"
    )


def test_title_only_topic(users):
    admin, student, teacher = users
    category = api.save_category(admin, "New", "", 0)["id"]
    assert (
        forum.create_topic(student, category, "Title", "  ")["status"]
        == "pending"
    )
    assert api.pending_items()["topics"][0]["content"] is None
    api.review(admin, "topics", 1, True)
    assert "Сообщений пока нет" in forum.topic_page(student, 1).body.decode()
    with pytest.raises(HTTPException):
        forum.create_post(teacher, 1, "  ")
    forum.create_post(teacher, 1, "Reply")
    api.review(admin, "posts", 1, True)
    init_db()
    assert "Ответов: 1" in forum.category_page(student, category).body.decode()
    forum.edit_topic(student, 1, "New title")
    assert api.pending_items()["topics"][0]["content"] is None
    forum.delete_post(teacher, 1)
    assert "Ответов: 0" in forum.category_page(student, category).body.decode()


def test_title_only_limit(users):
    admin, student, _ = users
    category = api.save_category(admin, "New", "", 0)["id"]
    for i in range(5):
        forum.create_topic(student, category, str(i), "")
    with pytest.raises(HTTPException) as error:
        forum.create_topic(student, category, "Sixth", "")
    assert error.value.status_code == 429


def test_existing_topic_migration(users):
    admin, _, _ = users
    category = api.save_category(admin, "New", "", 0)["id"]
    forum.create_topic(admin, category, "Title", "Intro")
    forum.create_post(admin, 1, "Reply")
    with database(True) as db:
        db.connection().exec_driver_sql(
            "ALTER TABLE posts DROP COLUMN is_first_post"
        )
    init_db()
    with database() as db:
        assert db.scalars(
            select(Post.is_first_post).order_by(Post.id)
        ).all() == [1, 0]


def test_topic(users):
    admin, user, teacher = users
    category = api.save_category(admin, "New", "", 0)["id"]
    assert (
        forum.create_topic(user, category, "Title", "Hello")["status"]
        == "pending"
    )
    assert api.pending_items()["topics"][0]["content"] == "Hello"
    api.review(admin, "topics", 1, True)
    assert forum.create_post(user, 1, "Hello")["status"] == "pending"
    assert "повтор" in api.pending_items()["posts"][0]["review_reason"]
    api.review(admin, "posts", 2, False, "Причина")
    forum.create_post(user, 1, "Reply")
    api.review(admin, "posts", 3, True)
    forum.edit_post(user, 3, "Edited")
    api.review(admin, "posts", 3, False, "Причина")
    api.close_topic(admin, 1, True)
    with pytest.raises(HTTPException):
        forum.create_post(user, 1, "Closed")
    with pytest.raises(HTTPException) as error:
        api.delete_category(admin, category)
    assert error.value.status_code == 409
    forum.delete_topic(admin, 1)
    api.delete_category(admin, category)
    with pytest.raises(HTTPException):
        forum.category_page(user, category)
    with database() as db:
        assert db.get(Topic, 1).is_deleted
    assert api.save_category(admin, "New", "", 0)["id"] == category


def test_mute(users):
    admin, user, teacher = users
    category = api.save_category(admin, "New", "", 0)["id"]
    forum.create_topic(user, category, "Title", "Hello")
    api.review(admin, "topics", 1, True)
    api.mute(admin, 2, "spam", 24)
    assert get_current_user(user)["mute_until"]
    for action in (
        lambda: forum.create_topic(user, category, "Title", "Text"),
        lambda: forum.create_post(user, 1, "Reply"),
        lambda: forum.edit_topic(user, 1, "Edit"),
        lambda: forum.edit_post(user, 1, "Edit"),
    ):
        with pytest.raises(HTTPException) as error:
            action()
        assert error.value.status_code == 403
    assert forum.topic_page(user, 1).status_code == 200
    forum.delete_topic(user, 1)
    api.unmute(admin, 2)
    assert not get_current_user(user)["mute_until"]
    api.mute(admin, 2, "spam", 1)
    with database(True) as db:
        db.get(User, 2).mute_until = func.datetime("now", "-1 minute")
    assert not get_current_user(user)["mute_until"]
    assert (
        forum.create_topic(user, category, "New", "New topic")["status"]
        == "pending"
    )


def test_permissions(users):
    admin, user, teacher = users
    for person in (user, teacher):
        with pytest.raises(HTTPException):
            api.mute(person, 2, "spam", 1)
        with pytest.raises(HTTPException):
            api.moderation_dashboard(person)
    with pytest.raises(HTTPException):
        api.mute(admin, 1, "spam", 1)


@pytest.mark.parametrize(
    "error, reason",
    [
        (review.requests.ConnectTimeout, "установить соединение"),
        (review.requests.ReadTimeout, "время ожидания"),
        (review.requests.Timeout, "время ожидания"),
        (review.requests.ConnectionError, "Ошибка соединения"),
        (review.requests.exceptions.SSLError, "SSL"),
        (ValueError, "Ошибка запроса"),
        (review.requests.RequestException, "Ошибка запроса"),
    ],
)
def test_filter(monkeypatch, error, reason):
    monkeypatch.setattr(config, "VIDEOCENSOR_ENABLED", True)
    monkeypatch.setattr(config, "VIDEOCENSOR_API_KEY", "test")

    def offline(*args, **kwargs):
        raise error()

    monkeypatch.setattr(review.requests, "post", offline)
    assert reason in review.check_text("Текст")[1]
    assert review.check_text("https://example.org " * 4)[1] == "Возможный спам"


@pytest.mark.parametrize("failures", [1, 2])
def test_tls_timeout(monkeypatch, failures):
    monkeypatch.setattr(config, "VIDEOCENSOR_ENABLED", True)
    monkeypatch.setattr(config, "VIDEOCENSOR_API_KEY", "test")
    attempts = []

    def post(*args, **kwargs):
        attempts.append(1)
        if len(attempts) <= failures:
            try:
                raise TimeoutError("The handshake operation timed out")
            except TimeoutError:
                raise review.requests.ReadTimeout()
        response = review.requests.Response()
        response.status_code = 200
        response._content = b'{"flaggedCount": 0}'
        return response

    monkeypatch.setattr(review.requests, "post", post)
    text, reason = review.check_text("Текст")
    assert len(attempts) == 2
    assert text == "Текст"
    if failures == 1:
        assert not reason
    else:
        assert "установить соединение" in reason


def test_no_retry_after_send(monkeypatch):
    monkeypatch.setattr(config, "VIDEOCENSOR_ENABLED", True)
    monkeypatch.setattr(config, "VIDEOCENSOR_API_KEY", "test")
    calls = []

    def post(*args, **kwargs):
        calls.append(1)
        raise review.requests.ReadTimeout()

    monkeypatch.setattr(review.requests, "post", post)
    assert "время ожидания" in review.check_text("Текст")[1]
    assert len(calls) == 1


def test_invalid_video_response(monkeypatch):
    monkeypatch.setattr(config, "VIDEOCENSOR_ENABLED", True)
    monkeypatch.setattr(config, "VIDEOCENSOR_API_KEY", "test")
    response = review.requests.Response()
    response.status_code = 200
    response._content = b"<html>Unavailable</html>"
    monkeypatch.setattr(review.requests, "post", lambda *a, **kw: response)
    assert review.check_text("Текст") == (
        "Текст",
        "VideoCensor вернул некорректный JSON",
    )


def test_pending_edit(users):
    admin, user, teacher = users
    category = api.save_category(admin, "New", "", 0)["id"]
    forum.create_topic(user, category, "Title", "Hello")
    api.review(admin, "topics", 1, True)
    forum.edit_post(user, 1, "Change")
    api.review(admin, "posts", 1, False, "Причина")
    with database() as db:
        post = db.get(Post, 1)
        assert not post.is_deleted and post.content == "Hello"
    forum.edit_topic(user, 1, "New title")
    api.review(admin, "topics", 1, True)
    assert profile.profile(user).context["topics"][0]["title"] == "New title"


@pytest.mark.parametrize(
    "url, expected",
    [
        ("https://www.istu.edu/staff/123", 303),
        ("http://istu.edu/", 303),
        ("https://", 400),
        ("https:///staff", 400),
        ("https://example org/", 400),
        ("javascript:alert(1)", 400),
    ],
)
def test_teacher_url(users, url, expected):
    response = auth.register(
        client(""),
        "teacher1",
        "pass",
        "teacher",
        "Тест",
        "ИИТ",
        "",
        "Доцент",
        url,
    )
    assert response.status_code == expected


def test_dashboard(users):
    admin, user, teacher = users
    category = api.save_category(admin, "New", "", 0)["id"]
    forum.create_topic(user, category, "Title", "Hello")
    profile.edit_profile(user, "UpdatedName", None, None, None, None)
    page = api.moderation_dashboard(admin).body.decode()
    assert "UpdatedName" in page and "Hello" in page
    assert "/moderation/review/topics/1?dashboard=1" in page
    admin = client("admin")
    admin.scope["query_string"] = b"dashboard=1"
    result = api.review(admin, "topics", 1, True)
    assert (
        result.status_code == 303
        and result.headers["location"] == "/moderation"
    )
    forum.create_post(user, 1, "Reply")
    assert "Reply" in api.moderation_dashboard(admin).body.decode()
    api.review(admin, "posts", 2, False, "Причина")
    assert "Reply" not in api.moderation_dashboard(admin).body.decode()
    with pytest.raises(HTTPException):
        api.moderation_dashboard(user)


def test_disabled_api(monkeypatch):
    monkeypatch.setattr(config, "VIDEOCENSOR_ENABLED", False)
    monkeypatch.setattr(config, "VIDEOCENSOR_API_KEY", "test")

    def unexpected_request(*args, **kwargs):
        pytest.fail("Запрос к отключённому API")

    monkeypatch.setattr(review.requests, "post", unexpected_request)
    assert (
        review.check_text("Ура" + "!" * 30)[1]
        == "Автоматическая проверка отключена"
    )
    assert (
        review.check_text("Тестовая публикация")[1]
        == "Автоматическая проверка отключена"
    )
    assert review.check_text("https://example.org " * 4)[1] == "Возможный спам"


def test_env_file(tmp_path, monkeypatch):
    from app.config import read_env, setting, settings

    path = tmp_path / ".env"
    assert read_env(path) == {}
    path.write_text(
        '# test\nVIDEOCENSOR_API_KEY="test=key"\nVIDEOCENSOR_ENABLED=0\n',
        encoding="utf-8-sig",
    )
    values = read_env(path)
    assert values["VIDEOCENSOR_API_KEY"] == "test=key"
    monkeypatch.delenv("VIDEOCENSOR_ENABLED", raising=False)
    monkeypatch.setitem(
        settings, "VIDEOCENSOR_ENABLED", values["VIDEOCENSOR_ENABLED"]
    )
    assert setting("VIDEOCENSOR_ENABLED", "1") == "0"
    monkeypatch.setenv("VIDEOCENSOR_ENABLED", "1")
    assert setting("VIDEOCENSOR_ENABLED", "0") == "1"


def test_pending_in_browser(users, monkeypatch):
    admin, user, teacher = users
    user.scope["headers"].append((b"accept", b"text/html"))
    category = api.save_category(admin, "New", "", 0)["id"]
    result = forum.create_topic(user, category, "Title", "блять")
    assert result.status_code == 303
    assert result.headers["location"] == f"/categories/{category}?pending=1"
    api.review(admin, "topics", 1, True)
    monkeypatch.setattr(config, "VIDEOCENSOR_ENABLED", False)
    reply = forum.create_post(user, 1, "https://example.org " * 4)
    assert reply.headers["location"] == "/topics/1?pending=1"
    assert (
        forum.create_post(user, 1, "Привет").headers["location"]
        == "/topics/1?pending=1"
    )
    monkeypatch.setattr(config, "VIDEOCENSOR_ENABLED", True)
    edit = forum.edit_post(user, 1, "БЛЯТЬ!")
    assert edit.headers["location"] == "/topics/1?pending=1"


def test_auto_censor(users, monkeypatch):
    admin, user, teacher = users
    monkeypatch.setattr(config, "VIDEOCENSOR_API_KEY", "test")
    calls = []

    class Reply:
        status_code = 200

        def json(self):
            text = calls[-1]
            return {
                "flaggedCount": text.count("мат"),
                "cleanText": text.replace("мат", "***"),
            }

    def post(url, json, **kwargs):
        assert url == "https://videocensor.ru/api/v1/analyze/text"
        calls.append(json["text"])
        return Reply()

    monkeypatch.setattr(review.requests, "post", post)
    category = api.save_category(admin, "New", "", 0)["id"]
    forum.create_topic(user, category, "Тема мат", "Текст мат")
    assert len(calls) == 1
    forum.create_post(user, 1, "Ответ мат")
    forum.create_post(user, 1, "Обычный ответ")
    with database() as db:
        assert (
            db.scalar(select(Topic.title).filter_by(is_hidden=0)) == "Тема ***"
        )
        visible = select(Post.content).filter_by(is_hidden=0).order_by(Post.id)
        assert db.scalars(visible).all() == [
            "Текст ***",
            "Ответ ***",
            "Обычный ответ",
        ]
    forum.edit_topic(user, 1, "Правка мат")
    forum.edit_post(user, 2, "Правка ответа мат")
    with database() as db:
        assert db.get(Topic, 1).title == "Правка ***"
        assert db.get(Post, 2).content == "Правка ответа ***"
    assert (
        not api.pending_items()["topics"] and not api.pending_items()["posts"]
    )
    forum.create_post(user, 1, "https://example.org " * 4)
    assert len(calls) == 5
    text = "Ура" + "а" * 30 + "!" * 30
    assert review.check_text(text) == (text, "")
    assert api.pending_items()["posts"][0]["review_reason"] == "Возможный спам"


@pytest.mark.parametrize("code", [200, 402, 429, 503])
def test_failed_censorship(users, monkeypatch, code):
    monkeypatch.setattr(config, "VIDEOCENSOR_API_KEY", "test")
    response = review.requests.Response()
    response.status_code = code
    response._content = b'{"flaggedCount":1}'
    monkeypatch.setattr(
        review.requests, "post", lambda *args, **kwargs: response
    )
    assert review.check_text("Тест")[1]


def test_retry_registration(users):
    admin, student, teacher = users
    response = auth.register(
        client(""),
        "newuser",
        "pass",
        "student",
        "Тест",
        "ИИТ",
        "Группа",
        "",
        "",
    )
    token = response.headers["set-cookie"].split(";")[0].split("=")[1]
    user = client(token)
    user_id = get_current_user(user)["id"]
    assert auth.retry_page(user).status_code == 303
    api.reject_profile(admin, 1, "Уточните группу")
    home = forum.forum_home(user).body.decode()
    assert "Уточните группу" in home and "/register/retry" in home
    page = auth.retry_page(user).body.decode()
    assert 'value="Группа"' in page and 'name="password"' not in page
    assert (
        auth.retry_registration(
            user, "admin", "Тест", "ИИТ", "", "", ""
        ).status_code
        == 400
    )
    assert (
        auth.retry_registration(
            user, "student", "Тест", "ИИТ", "", "", ""
        ).status_code
        == 400
    )
    for _ in range(2):
        auth.retry_registration(
            user, "student", "Тест", "ИИТ", "Группа-2", "", ""
        )
    assert not get_current_user(user)["is_verified"]
    assert "/register/retry" not in forum.forum_home(user).body.decode()
    assert len(api.pending_items()["profiles"]) == 1
    api.approve_profile(admin, 2)
    auth.retry_registration(
        user, "teacher", "Тест", "ИИТ", "", "Доцент", "https://example.org"
    )
    assert get_current_user(user)["is_verified"]
    assert get_current_user(user)["role_name"] == "student"
    assert profile.profile(user).context["current"]["group_name"] == "Группа-2"
    with database() as db:
        assert db.scalar(select(func.count(User.id))) == 4
        history = (
            select(ProfileRequest.status)
            .filter_by(user_id=user_id)
            .order_by(ProfileRequest.id)
        )
        assert db.scalars(history).all() == ["rejected", "approved"]


def test_retry_teacher(users):
    admin, student, teacher = users
    response = auth.register(
        client(""),
        "lecturer",
        "pass",
        "teacher",
        "Тест",
        "ИИТ",
        "",
        "Доцент",
        "https://example.org/person",
    )
    token = response.headers["set-cookie"].split(";")[0].split("=")[1]
    user = client(token)
    api.reject_profile(admin, 1, "Проверьте ссылку")
    assert (
        auth.retry_registration(
            client(""),
            "teacher",
            "Тест",
            "ИИТ",
            "",
            "Доцент",
            "https://example.org",
        ).headers["location"]
        == "/login"
    )
    auth.register(
        client(""),
        "second",
        "pass",
        "teacher",
        "Другой",
        "ИИТ",
        "",
        "Доцент",
        "https://example.org/other",
    )
    assert (
        auth.retry_registration(
            user,
            "teacher",
            "другой",
            "ИИТ",
            "",
            "Доцент",
            "https://example.org/other",
        ).status_code
        == 400
    )
    auth.retry_registration(
        user, "teacher", "Тест", "ИИТ", "", "Доцент", "https://example.org/new"
    )
    api.approve_profile(admin, 3)
    assert (
        profile.profile(user).context["current"]["irnitu_url"]
        == "https://example.org/new"
    )


def test_student_changes(users):
    admin, user, teacher = users
    before = profile.profile(user).context["current"]
    profile.edit_profile(user, "Student", "Новое ФИО", "ИС", "Г2", None)
    assert profile.profile(user).context["current"] == before
    assert get_current_user(user)["is_verified"]
    with pytest.raises(HTTPException) as error:
        profile.edit_profile(
            user, "Student", "Другая заявка", "ИС", "Г2", None
        )
    assert error.value.status_code == 409
    page = api.moderation_dashboard(admin).body.decode()
    assert "Г1 → Г2" in page and "Студент → Новое ФИО" in page
    api.reject_profile(admin, 1, "Уточните данные")
    assert profile.profile(user).context["current"] == before
    profile.edit_profile(user, "Student", "Новое ФИО", "ИС", "Г2", None)
    api.approve_profile(admin, 2)
    after = profile.profile(user).context["current"]
    assert (after["full_name"], after["institute"], after["group_name"]) == (
        "Новое ФИО",
        "ИС",
        "Г2",
    )
    assert after["is_verified"] and not after["position"]


def test_teacher_changes(users):
    admin, student, teacher = users
    response = auth.register(
        client(""),
        "lecturer2",
        "pass",
        "teacher",
        "Иванов",
        "ИИТ",
        "",
        "Доцент",
        "https://example.org/person",
    )
    user = client(response.headers["set-cookie"].split(";")[0].split("=")[1])
    api.approve_profile(admin, 1)
    with pytest.raises(HTTPException):
        profile.edit_profile(user, "teacher", "Иванов", "ИИТ", "Г1", None)
    profile.edit_profile(user, "teacher", "Иванов", "ИС", None, "Профессор")
    assert profile.profile(user).context["current"]["position"] == "Доцент"
    api.approve_profile(admin, 2)
    current = profile.profile(user).context["current"]
    assert current["position"] == "Профессор" and current["is_verified"]
    assert current["irnitu_url"] == "https://example.org/person"
    assert not current["group_name"]


def test_duplicate_profile_changes(users):
    admin, user, teacher = users
    profile.edit_profile(user, "Student", "Петров", "ИС", "Г2", None)
    response = auth.register(
        client(""), "other", "pass", "student", "петров", "ис", "г2", "", ""
    )
    assert response.status_code == 400


def test_simple_schema(users):
    with database() as db:
        schema = inspect(db.connection())
        tables = set(schema.get_table_names())
        assert tables == {
            "roles",
            "users",
            "sessions",
            "categories",
            "topics",
            "posts",
            "profile_requests",
        }
        assert set(db.scalars(select(Role.name))) == {
            "student",
            "teacher",
            "admin",
        }
        assert not db.scalar(select(Category).filter_by(title="Архив"))
        assert "description" not in {
            c["name"] for c in schema.get_columns("users")
        }


def test_mute_allows_profile_change(users):
    admin, student, teacher = users
    api.mute(admin, 2, "Спам", 6)
    profile.edit_profile(student, "Student", None, None, "Г2", None)
    api.approve_profile(admin, 1)
    assert profile.profile(student).context["current"]["group_name"] == "Г2"
    assert get_current_user(student)["mute_until"]


def test_pending_topic_blocks_category_deletion(users):
    admin, student, teacher = users
    category = api.save_category(admin, "Новый раздел", "", 0)["id"]
    forum.create_topic(student, category, "Вопрос", "Текст")
    with pytest.raises(HTTPException) as error:
        api.delete_category(admin, category)
    assert error.value.status_code == 409
    assert len(api.pending_items()["topics"]) == 1


def test_admin_saves_own_profile(users):
    admin, student, teacher = users
    before = profile.profile(student).context["current"]
    result = profile.edit_profile(
        admin, "NewAdmin", "Иванов", "ИИТ", "Г2", None
    )
    assert result == {"saved": True}
    data = profile.profile(admin).context
    assert data["user"]["full_name"] == "Иванов"
    assert data["current"]["group_name"] == "Г2"
    assert data["user"]["role_name"] == "admin" and data["user"]["is_verified"]
    assert not data["latest"] and not api.pending_items()["profiles"]
    assert profile.profile(student).context["current"] == before
    with pytest.raises(HTTPException):
        profile.edit_profile(admin, "NewAdmin", "Студент", "ИИТ", "Г1", None)


def test_admin_replaces_pending_edit(users):
    admin, student, teacher = users
    with database(True) as db:
        db.add(
            ProfileRequest(
                user_id=1,
                request_type="edit",
                full_name="Старые данные",
                institute="ИИТ",
            )
        )
    admin.scope["headers"].append((b"accept", b"text/html"))
    assert "Сохранить изменения" in profile.profile(admin).body.decode()
    response = profile.edit_profile(
        admin, "Updated", "Иванов", "ИИТ", "Г2", None
    )
    assert response.headers["location"] == "/profile?saved=1"
    assert not api.pending_items()["profiles"]


def test_denied_posts_skip_video_service(users, monkeypatch):
    admin, student, teacher = users
    category = api.save_category(admin, "Section", "", 0)["id"]
    forum.create_topic(student, category, "Title", "Original")
    api.review(admin, "topics", 1, True)

    def unexpected_call(text):
        pytest.fail("Недоступная публикация попала на проверку")

    monkeypatch.setattr(forum, "check_text", unexpected_call)
    monkeypatch.setattr(
        forum, "check_topic", lambda title, text: unexpected_call(text)
    )
    with pytest.raises(HTTPException):
        forum.create_topic(student, 999, "Title", "Test")
    with pytest.raises(HTTPException):
        forum.create_post(student, 999, "Test")
    with pytest.raises(HTTPException):
        forum.edit_topic(teacher, 1, "Test")
    with pytest.raises(HTTPException):
        forum.edit_post(teacher, 1, "Test")
    api.close_topic(admin, 1, True)
    with pytest.raises(HTTPException):
        forum.create_post(student, 1, "Test")
    with pytest.raises(HTTPException):
        forum.edit_post(student, 1, "Test")


def test_closed_during_check(users, monkeypatch):
    admin, student, teacher = users
    category = api.save_category(admin, "Section", "", 0)["id"]
    forum.create_topic(student, category, "Title", "Original")
    api.review(admin, "topics", 1, True)

    def close_before_reply(text):
        api.close_topic(admin, 1, True)
        return text, ""

    monkeypatch.setattr(forum, "check_text", close_before_reply)
    with pytest.raises(HTTPException) as error:
        forum.create_post(student, 1, "Reply")
    assert error.value.status_code == 403
    with database() as db:
        assert db.scalar(select(func.count(Post.id))) == 1


@pytest.mark.parametrize("enabled", [True, False])
def test_unchanged_edits_skip_review(users, monkeypatch, enabled):
    admin, student, _ = users
    category = api.save_category(admin, "Section", "", 0)["id"]
    forum.create_topic(student, category, "Title", "First\nSecond")
    api.review(admin, "topics", 1, True)
    monkeypatch.setattr(config, "VIDEOCENSOR_ENABLED", enabled)

    def unexpected_check(text):
        pytest.fail("Неизменённый текст отправлен на проверку")

    monkeypatch.setattr(forum, "check_text", unexpected_check)
    with database(True) as db:
        db.get(Topic, 1).updated_at = "2020-01-01"
        db.get(Post, 1).updated_at = "2020-01-01"
    for title in ("Title", " Title "):
        assert (
            forum.edit_topic(student, 1, title).headers["location"]
            == "/topics/1?unchanged=1"
        )
    assert (
        forum.edit_post(student, 1, "First\r\nSecond").headers["location"]
        == "/topics/1?unchanged=1"
    )
    with database() as db:
        for model in (Topic, Post):
            row = db.get(model, 1)
            assert (row.updated_at, row.needs_review, row.pending_edit) == (
                "2020-01-01",
                0,
                None,
            )


def test_unchanged_edit_keeps_pending_version(users, monkeypatch):
    admin, student, _ = users
    category = api.save_category(admin, "Section", "", 0)["id"]
    forum.create_topic(student, category, "Title", "Text")
    api.review(admin, "topics", 1, True)
    forum.edit_topic(student, 1, "New title")
    monkeypatch.setattr(
        forum, "check_text", lambda text: pytest.fail("Повторная проверка")
    )
    forum.edit_topic(student, 1, "Title")
    forum.edit_topic(student, 1, "New title")
    assert api.pending_items()["topics"][0]["pending_edit"] == "New title"


def test_edit_labels_only_for_published_changes(users, monkeypatch):
    admin, student, _ = users
    category = api.save_category(admin, "Section", "", 0)["id"]
    forum.create_topic(student, category, "Title", "First")
    api.review(admin, "topics", 1, True)
    forum.create_post(student, 1, "привет")
    api.review(admin, "posts", 2, True)

    def page():
        return forum.topic_page(student, 1).body.decode()

    with database(True) as db:
        db.execute(
            update(Post).values(
                created_at="2026-12-18 05:02:19",
                updated_at="2026-12-18 05:02:25",
            )
        )
        db.execute(update(Topic).values(created_at="2026-12-18 05:00:00"))
    assert "Изменено:" not in page() and "Изменена:" not in page()
    forum.edit_post(student, 2, "Привет всем")
    assert "Изменено:" not in page()
    api.review(admin, "posts", 2, False, "Причина")
    assert "Изменено:" not in page()
    forum.edit_post(student, 2, "Добрый день")
    api.review(admin, "posts", 2, True)
    assert page().count("Изменено:") == 1 and "Изменена:" not in page()
    monkeypatch.setattr(forum, "check_text", lambda text: (text, ""))
    forum.edit_topic(student, 1, "New title")
    assert "Изменена:" in page()
    forum.edit_post(student, 1, "Updated first post")
    assert page().count("Изменено:") == 2


def test_profile_page_latest_status_and_own_topics(users):
    admin, student, teacher = users
    student.scope["headers"].append((b"accept", b"text/html"))
    category = api.save_category(admin, "New", "", 0)["id"]
    forum.create_topic(student, category, "My topic", "Hello")
    profile.edit_profile(student, "Updated", None, None, None, None)
    page = profile.profile(student).body.decode()
    assert "My topic" in page and 'href="/topics/1"' not in page
    assert "История заявок" not in page and "Заявка на проверке" in page
    api.review(admin, "topics", 1, True)
    api.reject_profile(admin, 1, "Исправьте никнейм")
    page = profile.profile(student).body.decode()
    assert 'href="/topics/1"' in page and "Исправьте никнейм" in page
    teacher.scope["headers"].append((b"accept", b"text/html"))
    other = profile.profile(teacher).body.decode()
    assert "My topic" not in other and "Исправьте никнейм" not in other


def test_profile_default_name_unchanged(users):
    admin, student, _ = users
    student.scope["headers"].append((b"accept", b"text/html"))
    result = profile.edit_profile(
        student, "student", "Студент", "ИИТ", "Г1", None
    )
    assert "Вы не изменили" in result.body.decode()
    assert not api.pending_items()["profiles"]


def test_dashboard_search(users):
    admin, student, _ = users
    profile.edit_profile(student, "Nickname", None, None, None, None)
    api.approve_profile(admin, 1)
    for query in (b"q=STUD", b"q=nick"):
        request = client("admin")
        request.scope["query_string"] = query
        page = api.moderation_dashboard(request).body.decode()
        assert (
            "/admin/users/2/mute" in page and "/admin/users/3/mute" not in page
        )


def test_dashboard_categories(users):
    admin, student, _ = users
    admin.scope["query_string"] = b"dashboard=1"
    result = api.save_category(admin, "Test section", "Info", 0)
    assert result.headers["location"] == "/moderation#categories"
    with database() as db:
        category = db.scalar(
            select(Category.id).filter_by(title="Test section")
        )
    api.save_category(admin, "Renamed", "", category)
    link = f"/admin/categories/{category}/delete?dashboard=1"
    page = api.moderation_dashboard(admin).body.decode()
    assert "Renamed" in page and link in page
    forum.create_topic(student, category, "Waiting", "Hello")
    assert link not in api.moderation_dashboard(admin).body.decode()
    api.review(admin, "topics", 1, False, "Причина")
    result = api.delete_category(admin, category)
    assert result.headers["location"] == "/moderation#categories"
    assert "Renamed" not in api.moderation_dashboard(admin).body.decode()


def test_password_change(users):
    admin, student, _ = users
    student.scope["headers"].append((b"accept", b"text/html"))
    with database(True) as db:
        db.add(
            LoginSession(
                token_hash=digest("other"),
                user_id=2,
                expires=func.datetime("now", "+1 day"),
            )
        )
    for old, new, confirm in [
        ("wrong", "newpass", "newpass"),
        ("pass", "newpass", "different"),
        ("pass", "abc", "abc"),
        ("pass", "pass", "pass"),
    ]:
        result = profile.change_password(student, old, new, confirm)
        assert result.status_code == 400 and b"newpass" not in result.body
    assert get_current_user(client("other"))
    result = profile.change_password(student, "pass", "newpass", "newpass")
    assert result.status_code == 303
    assert get_current_user(student) and get_current_user(admin)
    assert not get_current_user(client("other"))
    assert auth.login(client(""), "student", "pass").status_code == 401
    assert auth.login(client(""), "student", "newpass").status_code == 303
    with pytest.raises(HTTPException) as error:
        profile.change_password(client(""), "pass", "newpass", "newpass")
    assert error.value.status_code == 401


def test_author_profile(users):
    admin, student, teacher = users
    category = api.save_category(admin, "New", "", 0)["id"]
    forum.create_topic(student, category, "Published", "Text")
    api.review(admin, "topics", 1, True)
    forum.create_topic(student, category, "Hidden", "Another")
    with database(True) as db:
        account = db.get(User, 2)
        account.full_name = "Иванов Иван Иванович"
        account.display_name = "Public"
    page = profile.author_profile(teacher, 2).body.decode()
    assert "Public" in page and "Г1" in page and "Published" not in page
    assert "ФИО — Иванов Иван Иванович" in page
    for private in (
        "Темы автора",
        "Мои темы",
        "Hidden",
        "История заявок",
        "Сменить пароль",
        'name="full_name"',
    ):
        assert private not in page
    assert "/users/2" in forum.category_page(teacher, category).body.decode()
    assert forum.topic_page(teacher, 1).body.decode().count("/users/2") == 2
    assert "/users/2" not in forum.topic_page(client(""), 1).body.decode()
    with database(True) as db:
        db.get(User, 3).is_verified = 0
    for viewer, target, status in [
        (client(""), 2, 401),
        (teacher, 2, 403),
        (student, 3, 404),
    ]:
        with pytest.raises(HTTPException) as error:
            profile.author_profile(viewer, target)
        assert error.value.status_code == status


def test_admin_skips_moderation(users, monkeypatch):
    admin, student, _ = users
    category = api.save_category(admin, "New", "", 0)["id"]

    def unexpected_check(*args):
        pytest.fail("Проверка публикации администратора")

    for name in ("check_text", "check_topic", "check_frequency"):
        monkeypatch.setattr(forum, name, unexpected_check)
    forum.create_topic(admin, category, "Title", "Hello")
    forum.create_post(admin, 1, "Hello")
    forum.edit_topic(admin, 1, "Updated title")
    forum.edit_post(admin, 2, "Updated reply")
    page = forum.topic_page(student, 1).body.decode()
    assert "Updated title" in page and "Updated reply" in page
    assert (
        not api.pending_items()["topics"] and not api.pending_items()["posts"]
    )
    api.close_topic(admin, 1, True)
    with pytest.raises(HTTPException) as error:
        forum.create_post(admin, 1, "Closed")
    assert error.value.status_code == 403


def test_profile_names_and_moderation_links(users):
    admin, student, teacher = users
    with database(True) as db:
        db.get(User, 1).full_name = "ФИО администратора"
        account = db.get(User, 3)
        account.full_name = "Петров Пётр Петрович"
        account.position = "Доцент"
    assert (
        "ФИО администратора"
        not in profile.author_profile(student, 1).body.decode()
    )
    profile.edit_profile(
        teacher, "Lecturer", "Новое ФИО", "ИИТ", None, "Доцент"
    )
    page = profile.author_profile(student, 3).body.decode()
    assert "Петров Пётр Петрович" in page and "Новое ФИО" not in page
    category = api.save_category(admin, "New", "", 0)["id"]
    forum.create_topic(student, category, "Title", "Hello")
    page = api.moderation_dashboard(admin).body.decode()
    assert '<a href="/users/2">student</a>' in page
    assert '<a href="/users/3">teacher</a>' in page
    assert '<a href="/users/3">Открыть профиль</a>' in page
    api.approve_profile(admin, 1)
    assert "Новое ФИО" in profile.author_profile(student, 3).body.decode()


def test_registration_profile_for_admin(users):
    admin, student, _ = users
    auth.register(
        client(""),
        "newuser",
        "pass",
        "student",
        "Заявитель",
        "ИИТ",
        "Группа",
        "",
        "",
    )
    with database() as db:
        uid = db.scalar(select(User.id).filter_by(username="newuser"))
    assert (
        f'href="/users/{uid}">newuser</a>'
        in api.moderation_dashboard(admin).body.decode()
    )
    assert (
        "Аккаунт ещё не подтверждён"
        in profile.author_profile(admin, uid).body.decode()
    )
    with pytest.raises(HTTPException) as error:
        profile.author_profile(student, uid)
    assert error.value.status_code == 404


def test_delete_profile_keeps_posts(users):
    admin, student, teacher = users
    category = api.save_category(admin, "New", "", 0)["id"]
    forum.create_topic(student, category, "Title", "First")
    api.review(admin, "topics", 1, True)
    forum.create_post(teacher, 1, "Second")
    api.review(admin, "posts", 2, True)
    forum.create_post(student, 1, "Pending")
    profile.edit_profile(student, "Alias", None, None, None, None)
    with pytest.raises(HTTPException):
        profile.delete_profile(student, "wrong")
    assert get_current_user(student)
    for account in (student, teacher):
        assert profile.delete_profile(account, "pass").status_code == 303
        assert not get_current_user(account)
    assert not api.pending_items()["profiles"]
    assert "Удалённый профиль" in api.moderation_dashboard(admin).body.decode()
    assert [person["id"] for person in api.users()] == [1]
    for uid in (-1, 2, 3):
        with pytest.raises(HTTPException) as error:
            profile.author_profile(admin, uid)
        assert error.value.status_code == 404
    page = forum.topic_page(admin, 1).body.decode()
    assert page.count("Удалённый профиль") == 3 and "/users/-1" not in page
    assert "First" in page and "Second" in page and "Pending" not in page
    assert (
        "Удалённый профиль"
        in forum.category_page(client(""), category).body.decode()
    )
    assert auth.login(client(""), "student", "pass").status_code == 401
    with database() as db:
        assert (
            not db.connection()
            .exec_driver_sql("PRAGMA foreign_key_check")
            .all()
        )


def test_only_owner_assigns_admin(users):
    admin, student, owner = users
    with database(True) as db:
        account = db.get(User, 3)
        account.username = "Rezhek"
        account.is_owner = 1
        account.role = db.scalar(select(Role).filter_by(name="admin"))
    assert (
        "Назначить администратором"
        in api.moderation_dashboard(owner).body.decode()
    )
    assert (
        "Назначить администратором"
        not in api.moderation_dashboard(admin).body.decode()
    )
    with pytest.raises(HTTPException) as error:
        api.set_admin(admin, 2, True)
    assert error.value.status_code == 403
    with pytest.raises(HTTPException):
        api.set_admin(owner, 3, False)
    with pytest.raises(HTTPException):
        profile.delete_profile(owner, "pass")
    api.set_admin(owner, 2, True)
    assert get_current_user(student)["role_name"] == "admin"
    with pytest.raises(HTTPException):
        api.set_admin(student, 1, False)
    assert (
        "Снять права администратора"
        in api.moderation_dashboard(owner).body.decode()
    )
    api.set_admin(owner, 2, False)
    assert get_current_user(student)["role_name"] == "student"
    with database(True) as db:
        db.get(User, 1).position = "Доцент"
    api.set_admin(owner, 1, False)
    assert get_current_user(admin)["role_name"] == "teacher"
    with database(True) as db:
        db.get(User, 2).is_verified = 0
    with pytest.raises(HTTPException):
        api.set_admin(owner, 2, True)


def test_only_visible_replies_are_counted(users):
    admin, student, _ = users
    category = api.save_category(admin, "New", "", 0)["id"]
    forum.create_topic(admin, category, "Title", "First")

    def page():
        return forum.category_page(student, category).body.decode()

    assert "Ответов: 0" in page()
    forum.create_post(student, 1, "Pending")
    assert "Ответов: 0" in page()
    api.review(admin, "posts", 2, True)
    assert "Ответов: 1" in page()
    forum.delete_post(student, 2)
    assert "Ответов: 0" in page()


@pytest.mark.parametrize("approve", [True, False])
def test_review_after_topic_deletion(users, approve):
    admin, student, _ = users
    category = api.save_category(admin, "New", "", 0)["id"]
    forum.create_topic(admin, category, "Title", "First")
    forum.create_post(student, 1, "Pending")
    assert api.pending_items()["posts"]
    forum.delete_topic(admin, 1)
    assert not api.pending_items()["posts"]
    with pytest.raises(HTTPException) as error:
        api.review(admin, "posts", 2, approve)
    assert error.value.status_code == 404
    with database() as db:
        post = db.get(Post, 2)
        assert (post.is_hidden, post.needs_review, post.is_deleted) == (
            1,
            1,
            0,
        )


def test_moderation_reason_only_for_rejection(users):
    admin, student, _ = users
    category = api.save_category(admin, "New", "", 0)["id"]
    forum.create_topic(student, category, "Title", "First")
    profile.edit_profile(student, "Nickname", None, None, None, None)
    page = api.moderation_dashboard(admin).body.decode()
    publications = page.split('<h2 id="profiles">')[0]
    assert "/moderation/review/topics/" in publications
    approve, reject = publications.split("<details>", 1)
    assert 'name="reason"' not in approve and 'name="reason"' in reject
    with pytest.raises(HTTPException):
        api.review(admin, "topics", 1, False, "  ")
    api.review(admin, "topics", 1, False, "Исправьте формулировку")
    assert "Исправьте формулировку" in profile.profile(student).body.decode()
    assert (
        "Исправьте формулировку"
        not in profile.author_profile(admin, 2).body.decode()
    )
    assert "Причина отклонения" in page


def test_setup_once(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATABASE_URL", str(tmp_path / "setup.db"))
    init_db()
    request = client("")
    request.scope.update(
        path="/setup",
        scheme="http",
        server=("127.0.0.1", 8000),
        client=("127.0.0.1", 12345),
    )
    home = forum.forum_home(client(""))
    assert home.status_code == 303 and home.headers["location"] == "/setup"
    assert auth.register_page(request).headers["location"] == "/setup"
    assert (
        auth.register(
            request, "first", "pass", "student", "Name", "Inst", "G", "", ""
        ).headers["location"]
        == "/setup"
    )
    assert "Создать администратора" in auth.setup_page(request).body.decode()
    with pytest.raises(HTTPException):
        auth.create_first_admin(
            request, "Owner", "Name", "password", "different"
        )
    response = auth.create_first_admin(
        request, "Owner", "Name", "password", "password"
    )
    token = response.headers["set-cookie"].split(";")[0].split("=")[1]
    owner = get_current_user(client(token))
    assert (
        owner["is_owner"]
        and owner["is_verified"]
        and owner["role_name"] == "admin"
    )
    for visitor in (client(""), client(token)):
        assert "Категории форума" in forum.forum_home(visitor).body.decode()
    with pytest.raises(HTTPException) as error:
        auth.create_first_admin(
            request, "Other", "Name", "password", "password"
        )
    assert error.value.status_code == 403
    with pytest.raises(HTTPException):
        auth.setup_page(request)
    with database() as db:
        assert db.scalar(select(func.count(User.id))) == 1


def test_rejection_comments(users):
    admin, student, teacher = users
    category = api.save_category(admin, "New", "", 0)["id"]
    forum.create_topic(admin, category, "Title", "First")
    forum.create_post(student, 1, "Reply")
    api.review(admin, "posts", 2, False, "Причина ответа")
    forum.create_post(student, 1, "Published")
    api.review(admin, "posts", 3, True, "Ignored")
    forum.edit_post(student, 3, "New version")
    api.review(admin, "posts", 3, False, "Причина правки")
    page = profile.profile(student).body.decode()
    assert (
        "Причина ответа" in page
        and "Причина правки" in page
        and "Ignored" not in page
    )
    assert "Причина ответа" not in profile.profile(teacher).body.decode()
    assert "Published" in forum.topic_page(teacher, 1).body.decode()


def test_orm_transaction_rollback(users):
    with pytest.raises(IntegrityError):
        with database(True) as db:
            db.add(Category(title="Rollback"))
            db.flush()
            db.add(Post(topic_id=999, author_id=1, content="Missing topic"))
    with database() as db:
        assert db.scalar(select(Category).filter_by(title="Rollback")) is None
        assert db.scalar(select(Post)) is None


def test_orm_relationships(users):
    admin, _, _ = users
    category = api.save_category(admin, "ORM", "", 0)["id"]
    forum.create_topic(admin, category, "Question", "Intro")
    with database() as db:
        post = db.get(Post, 1)
        assert post.topic.category.title == "ORM"
        assert post.author is post.topic.author
        assert post.author.role.name == "admin"
