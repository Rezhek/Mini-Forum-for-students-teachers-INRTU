import pytest
from fastapi import FastAPI, HTTPException, Request

from app.config import config
from app.database import database, init_db
from app.routers import auth, forum, profile, admin as api
from app.services import review
from app.services.permissions import digest, get_current_user


def client(token):
    cookie = ("forum_session=" + token).encode()
    return Request({"type": "http", "query_string": b"", "app": FastAPI(), "headers": [(b"cookie", cookie)]})


@pytest.fixture
def users(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATABASE_URL", str(tmp_path / "test.db"))
    monkeypatch.setattr(config, "VIDEOCENSOR_ENABLED", True)
    monkeypatch.setattr(config, "VIDEOCENSOR_API_KEY", "")
    init_db()
    init_db()
    with database(True) as db:
        for name in ("admin", "student", "teacher"):
            user_id = db.execute("""INSERT INTO users(username,password_hash,role_id,is_verified)
                SELECT ?,?,id,1 FROM roles WHERE name=?""", (name,digest("pass"),name)).lastrowid
            db.execute("INSERT INTO sessions VALUES(?,?,datetime('now','+1 day'))",
                       (digest(name), user_id))
        db.execute("UPDATE users SET full_name='Студент', institute='ИИТ', group_name='Г1' WHERE id=2")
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
    auth.register(client(""), "newuser", "pass", "student", "Тест", "ИИТ", "Группа", "", "")
    api.approve_profile(admin, 1)
    with database() as db:
        assert db.execute("SELECT is_verified FROM users WHERE username='newuser'").fetchone()[0]


def test_profile(users):
    admin, user, teacher = users
    profile.edit_profile(user, "Student", None, None, None, None)
    assert not profile.profile(user)["user"]["display_name"]
    api.approve_profile(admin, 1)
    assert profile.profile(user)["user"]["display_name"] == "Student"
    profile.edit_profile(user, "Other", None, None, None, None)
    api.reject_profile(admin, 2, "Нет")
    assert profile.profile(user)["user"]["display_name"] == "Student"


def test_topic(users):
    admin, user, teacher = users
    category = api.save_category(admin, "New", "", 0)["id"]
    assert forum.create_topic(user, category, "Title", "Hello")["status"] == "pending"
    assert api.queue(admin)["topics"][0]["content"] == "Hello"
    api.review(admin, "topics", 1, True, "")
    assert forum.create_post(user, 1, "Hello")["status"] == "pending"
    assert "повтор" in api.queue(admin)["posts"][0]["review_reason"]
    api.review(admin, "posts", 2, False, "Спам")
    forum.create_post(user, 1, "Reply")
    api.review(admin, "posts", 3, True, "")
    forum.edit_post(user, 3, "Edited")
    api.review(admin, "posts", 3, False, "Спам")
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
        assert db.execute("SELECT is_deleted FROM topics WHERE id=1").fetchone()[0]
    assert api.save_category(admin, "New", "", 0)["id"] == category


def test_mute(users):
    admin, user, teacher = users
    category = api.save_category(admin, "New", "", 0)["id"]
    forum.create_topic(user, category, "Title", "Hello")
    api.review(admin, "topics", 1, True, "")
    api.mute(admin, 2, "spam", 24)
    assert get_current_user(user)["mute_until"]
    for action in (lambda: forum.create_topic(user, category, "Title", "Text"),
                   lambda: forum.create_post(user, 1, "Reply"),
                   lambda: forum.edit_topic(user, 1, "Edit"),
                   lambda: forum.edit_post(user, 1, "Edit")):
        with pytest.raises(HTTPException) as error:
            action()
        assert error.value.status_code == 403
    assert forum.topic_page(user, 1).status_code == 200
    forum.delete_topic(user, 1)
    api.unmute(admin, 2)
    assert not get_current_user(user)["mute_until"]
    api.mute(admin, 2, "spam", 1)
    with database(True) as db:
        db.execute("UPDATE users SET mute_until=datetime('now','-1 minute') WHERE id=2")
    assert not get_current_user(user)["mute_until"]
    assert forum.create_topic(user, category, "New", "New topic")["status"] == "pending"


def test_permissions(users):
    admin, user, teacher = users
    for person in (user, teacher):
        with pytest.raises(HTTPException):
            api.mute(person, 2, "spam", 1)
        with pytest.raises(HTTPException):
            api.queue(person)
    with pytest.raises(HTTPException):
        api.mute(admin, 1, "spam", 1)


@pytest.mark.parametrize("error, reason", [
    (review.requests.Timeout, "Превышено время ожидания VideoCensor"),
    (review.requests.ConnectionError, "Не удалось подключиться к VideoCensor"),
    (review.requests.exceptions.SSLError, "Ошибка защищённого соединения с VideoCensor"),
    (ValueError, "VideoCensor вернул некорректный ответ"),
    (review.requests.RequestException, "Ошибка запроса к VideoCensor"),
])
def test_filter(monkeypatch, error, reason):
    monkeypatch.setattr(config, "VIDEOCENSOR_ENABLED", True)
    monkeypatch.setattr(config, "VIDEOCENSOR_API_KEY", "test")
    def offline(*args, **kwargs):
        raise error()
    monkeypatch.setattr(review.requests, "post", offline)
    assert review.check_text("Текст")[1] == reason
    assert review.check_text("https://example.org " * 4)[1] == "Возможный спам"


def test_pending_edit(users):
    admin, user, teacher = users
    category = api.save_category(admin, "New", "", 0)["id"]
    forum.create_topic(user, category, "Title", "Hello")
    api.review(admin, "topics", 1, True, "")
    forum.edit_post(user, 1, "Change")
    api.review(admin, "posts", 1, False, "Нет")
    with database() as db:
        assert db.execute("SELECT content FROM posts WHERE id=1 AND is_deleted=0").fetchone()[0] == "Hello"
    forum.edit_topic(user, 1, "New title")
    api.review(admin, "topics", 1, True, "")
    assert profile.profile(user)["topics"][0]["title"] == "New title"


@pytest.mark.parametrize("url, expected", [
    ("https://www.istu.edu/staff/123", 303),
    ("http://istu.edu/", 303),
    ("https://", 400),
    ("https:///staff", 400),
    ("https://example org/", 400),
    ("javascript:alert(1)", 400),
])
def test_teacher_url(users, url, expected):
    response = auth.register(client(""), "teacher1", "pass", "teacher",
                             "Тест", "ИИТ", "", "Доцент", url)
    assert response.status_code == expected


def test_dashboard(users):
    admin, user, teacher = users
    category = api.save_category(admin, "New", "", 0)["id"]
    forum.create_topic(admin, category, "Title", "Hello")
    profile.edit_profile(user, "UpdatedName", None, None, None, None)
    page = api.moderation_dashboard(admin).body.decode()
    assert "UpdatedName" in page and "Hello" in page
    assert "/moderation/review/topics/1?dashboard=1" in page
    admin = client("admin")
    admin.scope["query_string"] = b"dashboard=1"
    result = api.review(admin, "topics", 1, True, "")
    assert result.status_code == 303 and result.headers["location"] == "/moderation"
    forum.create_post(user, 1, "Reply")
    assert "Reply" in api.moderation_dashboard(admin).body.decode()
    api.review(admin, "posts", 2, False, "Spam")
    assert "Reply" not in api.moderation_dashboard(admin).body.decode()
    with pytest.raises(HTTPException):
        api.moderation_dashboard(user)


def test_disabled_api(monkeypatch):
    monkeypatch.setattr(config, "VIDEOCENSOR_ENABLED", False)
    monkeypatch.setattr(config, "VIDEOCENSOR_API_KEY", "test")

    def unexpected_request(*args, **kwargs):
        pytest.fail("Запрос к отключённому API")

    monkeypatch.setattr(review.requests, "post", unexpected_request)
    assert review.check_text("Ура" + "!" * 30)[1] == "Автоматическая проверка отключена"
    assert review.check_text("Тестовая публикация")[1] == "Автоматическая проверка отключена"
    assert review.check_text("https://example.org " * 4)[1] == "Возможный спам"


def test_env_file(tmp_path, monkeypatch):
    from app.config import read_env, setting, settings

    path = tmp_path / ".env"
    assert read_env(path) == {}
    path.write_text('# test\nVIDEOCENSOR_API_KEY="test=key"\nVIDEOCENSOR_ENABLED=0\n', encoding="utf-8-sig")
    values = read_env(path)
    assert values["VIDEOCENSOR_API_KEY"] == "test=key"
    monkeypatch.delenv("VIDEOCENSOR_ENABLED", raising=False)
    monkeypatch.setitem(settings, "VIDEOCENSOR_ENABLED", values["VIDEOCENSOR_ENABLED"])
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
    api.review(admin, "topics", 1, True, "")
    monkeypatch.setattr(config, "VIDEOCENSOR_ENABLED", False)
    reply = forum.create_post(user, 1, "https://example.org " * 4)
    assert reply.headers["location"] == "/topics/1?pending=1"
    assert forum.create_post(user, 1, "Привет").headers["location"] == "/topics/1?pending=1"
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
            return {"flaggedCount": text.count("мат"), "cleanText": text.replace("мат", "***")}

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
        assert db.execute("SELECT title FROM topics WHERE is_hidden=0").fetchone()[0] == "Тема ***"
        assert [r[0] for r in db.execute("SELECT content FROM posts WHERE is_hidden=0 ORDER BY id")] == [
            "Текст ***", "Ответ ***", "Обычный ответ"]
    forum.edit_topic(user, 1, "Правка мат")
    forum.edit_post(user, 2, "Правка ответа мат")
    with database() as db:
        assert db.execute("SELECT title FROM topics").fetchone()[0] == "Правка ***"
        assert db.execute("SELECT content FROM posts WHERE id=2").fetchone()[0] == "Правка ответа ***"
    assert not api.queue(admin)["topics"] and not api.queue(admin)["posts"]
    forum.create_post(user, 1, "https://example.org " * 4)
    assert len(calls) == 5
    text = "Ура" + "а" * 30 + "!" * 30
    assert review.check_text(text) == (text, "")
    assert api.queue(admin)["posts"][0]["review_reason"] == "Возможный спам"


@pytest.mark.parametrize("code", [200, 402, 429, 503])
def test_failed_censorship(users, monkeypatch, code):
    monkeypatch.setattr(config, "VIDEOCENSOR_API_KEY", "test")
    response = review.requests.Response()
    response.status_code = code
    response._content = b'{"flaggedCount":1}'
    monkeypatch.setattr(review.requests, "post", lambda *args, **kwargs: response)
    assert review.check_text("Тест")[1]


def test_retry_registration(users):
    admin, student, teacher = users
    response = auth.register(client(""), "newuser", "pass", "student", "Тест", "ИИТ", "Группа", "", "")
    token = response.headers["set-cookie"].split(";")[0].split("=")[1]
    user = client(token)
    user_id = get_current_user(user)["id"]
    assert auth.retry_page(user).status_code == 303
    api.reject_profile(admin, 1, "Уточните группу")
    home = forum.forum_home(user).body.decode()
    assert "Уточните группу" in home and "/register/retry" in home
    page = auth.retry_page(user).body.decode()
    assert 'value="Группа"' in page and 'name="password"' not in page
    assert auth.retry_registration(user, "admin", "Тест", "ИИТ", "", "", "").status_code == 400
    assert auth.retry_registration(user, "student", "Тест", "ИИТ", "", "", "").status_code == 400
    for _ in range(2):
        auth.retry_registration(user, "student", "Тест", "ИИТ", "Группа-2", "", "")
    assert not get_current_user(user)["is_verified"]
    assert "/register/retry" not in forum.forum_home(user).body.decode()
    assert len(api.queue(admin)["profiles"]) == 1
    api.approve_profile(admin, 2)
    auth.retry_registration(user, "teacher", "Тест", "ИИТ", "", "Доцент", "https://example.org")
    assert get_current_user(user)["is_verified"]
    assert get_current_user(user)["role_name"] == "student"
    assert profile.profile(user)["user"]["group_name"] == "Группа-2"
    with database() as db:
        assert db.execute("SELECT count(*) FROM users").fetchone()[0] == 4
        history = db.execute("SELECT status FROM profile_requests WHERE user_id=? ORDER BY id",
                             (user_id,)).fetchall()
        assert [row[0] for row in history] == ["rejected", "approved"]


def test_retry_teacher(users):
    admin, student, teacher = users
    response = auth.register(client(""), "lecturer", "pass", "teacher", "Тест", "ИИТ",
                             "", "Доцент", "https://example.org/person")
    token = response.headers["set-cookie"].split(";")[0].split("=")[1]
    user = client(token)
    api.reject_profile(admin, 1, "Проверьте ссылку")
    assert auth.retry_registration(client(""), "teacher", "Тест", "ИИТ", "", "Доцент",
                                   "https://example.org").headers["location"] == "/login"
    auth.register(client(""), "second", "pass", "teacher", "Другой", "ИИТ",
                  "", "Доцент", "https://example.org/other")
    assert auth.retry_registration(user, "teacher", "другой", "ИИТ", "", "Доцент",
                                   "https://example.org/other").status_code == 400
    auth.retry_registration(user, "teacher", "Тест", "ИИТ", "", "Доцент", "https://example.org/new")
    api.approve_profile(admin, 3)
    assert profile.profile(user)["user"]["irnitu_url"] == "https://example.org/new"


def test_student_changes(users):
    admin, user, teacher = users
    before = profile.profile(user)["user"]
    profile.edit_profile(user, "Student", "Новое ФИО", "ИС", "Г2", None)
    assert profile.profile(user)["user"] == before
    assert get_current_user(user)["is_verified"]
    with pytest.raises(HTTPException) as error:
        profile.edit_profile(user, "Student", "Другая заявка", "ИС", "Г2", None)
    assert error.value.status_code == 409
    page = api.moderation_dashboard(admin).body.decode()
    assert "Г1 → Г2" in page and "Студент → Новое ФИО" in page
    api.reject_profile(admin, 1, "Уточните данные")
    assert profile.profile(user)["user"] == before
    profile.edit_profile(user, "Student", "Новое ФИО", "ИС", "Г2", None)
    api.approve_profile(admin, 2)
    after = profile.profile(user)["user"]
    assert (after["full_name"], after["institute"], after["group_name"]) == ("Новое ФИО", "ИС", "Г2")
    assert after["is_verified"] and not after["position"]


def test_teacher_changes(users):
    admin, student, teacher = users
    response = auth.register(client(""), "lecturer2", "pass", "teacher", "Иванов", "ИИТ",
                             "", "Доцент", "https://example.org/person")
    user = client(response.headers["set-cookie"].split(";")[0].split("=")[1])
    api.approve_profile(admin, 1)
    with pytest.raises(HTTPException):
        profile.edit_profile(user, "teacher", "Иванов", "ИИТ", "Г1", None)
    profile.edit_profile(user, "teacher", "Иванов", "ИС", None, "Профессор")
    assert profile.profile(user)["user"]["position"] == "Доцент"
    api.approve_profile(admin, 2)
    current = profile.profile(user)["user"]
    assert current["position"] == "Профессор" and current["is_verified"]
    assert current["irnitu_url"] == "https://example.org/person"
    assert not current["group_name"]


def test_duplicate_profile_changes(users):
    admin, user, teacher = users
    profile.edit_profile(user, "Student", "Петров", "ИС", "Г2", None)
    response = auth.register(client(""), "other", "pass", "student", "петров", "ис", "г2", "", "")
    assert response.status_code == 400



def test_simple_schema(users):
    with database() as db:
        tables = {row[0] for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
        assert tables == {"roles", "users", "sessions", "categories", "topics", "posts", "profile_requests"}
        assert {row[0] for row in db.execute("SELECT name FROM roles")} == {"student", "teacher", "admin"}
        assert not db.execute("SELECT 1 FROM categories WHERE title='Архив'").fetchone()
        assert "description" not in {row[1] for row in db.execute("PRAGMA table_info(users)")}


def test_mute_allows_profile_change(users):
    admin, student, teacher = users
    api.mute(admin, 2, "Спам", 6)
    profile.edit_profile(student, "Student", None, None, "Г2", None)
    api.approve_profile(admin, 1)
    assert profile.profile(student)["user"]["group_name"] == "Г2"
    assert get_current_user(student)["mute_until"]


def test_pending_topic_blocks_category_deletion(users):
    admin, student, teacher = users
    category = api.save_category(admin, "Новый раздел", "", 0)["id"]
    forum.create_topic(student, category, "Вопрос", "Текст")
    with pytest.raises(HTTPException) as error:
        api.delete_category(admin, category)
    assert error.value.status_code == 409
    assert len(api.queue(admin)["topics"]) == 1



def test_admin_saves_own_profile(users):
    admin, student, teacher = users
    before = profile.profile(student)
    result = profile.edit_profile(admin, "NewAdmin", "Иванов", "ИИТ", "Г2", None)
    assert result == {"saved": True}
    data = profile.profile(admin)
    assert data["user"]["full_name"] == "Иванов"
    assert data["user"]["group_name"] == "Г2"
    assert data["role"] == "admin" and data["user"]["is_verified"]
    assert not data["requests"] and not api.queue(admin)["profiles"]
    assert profile.profile(student) == before
    with pytest.raises(HTTPException):
        profile.edit_profile(admin, "NewAdmin", "Студент", "ИИТ", "Г1", None)


def test_admin_replaces_pending_edit(users):
    admin, student, teacher = users
    with database(True) as db:
        db.execute("""INSERT INTO profile_requests(user_id,request_type,full_name,institute)
                      VALUES(1,'edit','Старые данные','ИИТ')""")
    admin.scope["headers"].append((b"accept", b"text/html"))
    assert "Сохранить изменения" in profile.profile(admin).body.decode()
    response = profile.edit_profile(admin, "Updated", "Иванов", "ИИТ", "Г2", None)
    assert response.headers["location"] == "/profile?saved=1"
    assert not api.queue(admin)["profiles"]
