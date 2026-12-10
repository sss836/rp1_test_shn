"""Password plan A against the real migrated database: policy, login-time flag and lockout.

Time is controlled by moving the stored lock deadline back by the simulated
elapsed time (equivalent to advancing the clock); the tests never sleep.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import os
from uuid import uuid4

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.core.config import get_settings
from app.main import app
from test_hmi_presence_integration import environment, signed_in  # noqa: F401

pytestmark = [pytest.mark.integration, pytest.mark.skipif(not os.environ.get("HMI_TEST_ADMIN_URL"), reason="requires isolated HMI_TEST_ADMIN_URL")]
STRONG = "Factory-Policy-2026"
LOCKED_BODY = {"error": {"code": "invalid_credentials", "message": "用户名或密码错误。同一账号连续 5 次错误将锁定 15 分钟。", "details": []}}


def existing_user(engine, role, password, must_change=False):
    """An account created before T9, e.g. with the former six-digit rule."""
    username = f"policy-{role.lower().replace('_', '-')}-{uuid4().hex[:10]}"
    with engine.begin() as db:
        user_id = db.execute(text("INSERT INTO iam.app_user(username,display_name,role,principal_kind,must_change_password) "
                                  "VALUES (:name,:name,:role,'HUMAN',:must) RETURNING id"),
                             {"name": username, "role": role, "must": must_change}).scalar_one()
        db.execute(text("INSERT INTO iam.user_credential(user_id,password_hash) VALUES (:id,:hash)"),
                   {"id": user_id, "hash": PasswordHasher().hash(password)})
    return username


def credential(engine, username):
    with engine.connect() as db:
        return db.execute(text("SELECT c.failed_attempts, c.locked_until, c.locked_until > clock_timestamp() AS locked, "
                               "u.must_change_password FROM iam.user_credential c JOIN iam.app_user u ON u.id=c.user_id "
                               "WHERE u.username=:name"), {"name": username}).mappings().one()


def events(engine, username, event_type):
    with engine.connect() as db:
        return db.execute(text("SELECT metadata, created_at FROM audit.security_event WHERE username=:name AND event_type=:type ORDER BY id"),
                          {"name": username, "type": event_type}).mappings().all()


def advance_lock_clock(engine, username, elapsed):
    with engine.begin() as db:
        db.execute(text("UPDATE iam.user_credential SET locked_until = locked_until - :elapsed "
                        "WHERE user_id = (SELECT id FROM iam.app_user WHERE username=:name)"),
                   {"elapsed": elapsed, "name": username})


def login(client, username, password, **extra):
    return client.post("/api/v1/auth/login", json={"username": username, "password": password, **extra})


def test_admin_create_and_change_reject_weak_passwords(environment):
    engine, users = environment
    username = "policy-new-" + uuid4().hex[:10]
    with signed_in(users["admin"]) as admin, TestClient(app, client=("127.0.0.1", 50301)) as operator:
        for weak in ("1234567", "12345678", "１２３４５６７８"):
            response = admin.post("/api/v1/admin/users", json=dict(username=username, display_name="口令测试", role="FACTORY_VIEWER",
                                                                   password=weak, must_change_password=True))
            assert response.status_code == 422, response.text
            assert response.json()["error"]["code"] == "password_policy_violation"
        with engine.connect() as db:
            assert db.execute(text("SELECT count(*) FROM iam.app_user WHERE username=:name"), {"name": username}).scalar_one() == 0
        created = admin.post("/api/v1/admin/users", json=dict(username=username, display_name="口令测试", role="FACTORY_VIEWER",
                                                              password="Init-Pass-01", must_change_password=True))
        assert created.status_code == 201, created.text
        assert login(operator, username, "Init-Pass-01").json()["data"]["user"]["must_change_password"] is True
        operator.headers["X-CSRF-Token"] = operator.cookies["rp1_csrf"]
        for weak in ("87654321", "short1", "１２３４５６７８"):
            response = operator.post("/api/v1/auth/change-password", json=dict(current_password="Init-Pass-01", new_password=weak))
            assert response.status_code == 422, response.text
            assert response.json()["error"] == {"code": "password_policy_violation", "message": "新密码至少 8 位，且不能全是数字。", "details": []}
        assert credential(engine, username)["must_change_password"] is True
        changed = operator.post("/api/v1/auth/change-password", json=dict(current_password="Init-Pass-01", new_password=STRONG))
        assert changed.status_code == 200, changed.text
        assert changed.json()["data"]["must_change_password"] is False
    with TestClient(app, client=("127.0.0.1", 50302)) as again:
        assert login(again, username, "Init-Pass-01").status_code == 401
        assert login(again, username, STRONG).json()["data"]["user"]["must_change_password"] is False


def test_existing_weak_factory_password_requires_change_on_web_and_native(environment, monkeypatch):
    engine, _users = environment
    monkeypatch.setattr(get_settings(), "mfg_site_integrated", True)
    web_user = existing_user(engine, "FACTORY_REVIEWER", "123456")
    native_user = existing_user(engine, "FACTORY_VIEWER", "001234")
    research_user = existing_user(engine, "TEST_EXECUTOR", "123456")
    with TestClient(app, client=("127.0.0.1", 50311)) as web:
        response = login(web, web_user, "123456")
        assert response.status_code == 200, response.text
        assert response.json()["data"]["user"]["must_change_password"] is True
        assert credential(engine, web_user)["must_change_password"] is True
        assert [row["metadata"] for row in events(engine, web_user, "PASSWORD_CHANGE_REQUIRED")] == [
            {"reason": "PASSWORD_POLICY", "policy": "MIN_8_NOT_ALL_DIGITS"}]
        assert web.get("/api/v1/auth/me").json()["data"]["user"]["must_change_password"] is True
        blocked = web.get("/api/v1/factory/monitor")
        assert blocked.status_code == 403 and blocked.json()["error"]["code"] == "password_change_required"
    with TestClient(app, client=("127.0.0.1", 50312)) as native:
        native.headers["X-RP1-System"] = "MFG"
        body = login(native, native_user, "001234", workstation="PC-QA").json()["data"]
        assert body["user"]["must_change_password"] is True
        assert body["user"]["password_change_supported"] is True and body["user"]["mfg_roles"] == ["MFG_OPERATOR"]
        native.headers["X-CSRF-Token"] = native.cookies["rp1_csrf"]
        identity = native.get("/api/v1/factory/site-identity")
        assert identity.status_code == 403 and identity.json()["error"]["code"] == "password_change_required"
        weak = native.post("/api/v1/auth/change-password", json=dict(current_password="001234", new_password="00123456"))
        assert weak.status_code == 422 and weak.json()["error"]["code"] == "password_policy_violation"
        native.post("/api/v1/auth/change-password", json=dict(current_password="001234", new_password=STRONG)).raise_for_status()
        me = native.get("/api/v1/auth/me").json()["data"]["user"]
        assert me["must_change_password"] is False and me["system"] == "MFG"
        assert native.get("/api/v1/factory/site-identity").status_code == 200
    with TestClient(app, client=("127.0.0.1", 50313)) as again:
        assert login(again, native_user, STRONG).json()["data"]["user"]["must_change_password"] is False
        # Research accounts are asked to change a weak password too (all human accounts).
        assert login(again, research_user, "123456").json()["data"]["user"]["must_change_password"] is True
    assert credential(engine, research_user)["must_change_password"] is True
    assert [row["metadata"] for row in events(engine, research_user, "PASSWORD_CHANGE_REQUIRED")] == [
        {"reason": "PASSWORD_POLICY", "policy": "MIN_8_NOT_ALL_DIGITS"}]


def test_sixth_attempt_is_locked_and_unlocks_after_fifteen_minutes(environment):
    engine, _users = environment
    username = existing_user(engine, "FACTORY_VIEWER", STRONG)
    with TestClient(app, client=("127.0.0.1", 50321)) as client:
        for attempt in range(1, 6):
            response = login(client, username, "wrong-password-1")
            assert response.status_code == 401 and response.json() == LOCKED_BODY
            assert credential(engine, username)["failed_attempts"] == attempt
        state = credential(engine, username)
        assert state["locked"] is True
        lock_event = events(engine, username, "LOGIN_FAILURE")[-1]
        assert lock_event["metadata"]["lock_started"] is True
        assert timedelta(minutes=14, seconds=59) < state["locked_until"] - lock_event["created_at"] < timedelta(minutes=15, seconds=1)

        sixth = login(client, username, STRONG)  # correct password, still refused
        assert sixth.status_code == 401 and sixth.json() == LOCKED_BODY
        after = credential(engine, username)
        assert (after["failed_attempts"], after["locked_until"]) == (5, state["locked_until"])  # not counted, not extended
        assert events(engine, username, "LOGIN_FAILURE")[-1]["metadata"]["counted"] is False
        assert events(engine, username, "LOGIN_SUCCESS") == []

        advance_lock_clock(engine, username, timedelta(minutes=14))
        assert login(client, username, STRONG).status_code == 401
        advance_lock_clock(engine, username, timedelta(minutes=1))
        unlocked = login(client, username, STRONG)
        assert unlocked.status_code == 200, unlocked.text
        state = credential(engine, username)
        assert (state["failed_attempts"], state["locked_until"]) == (0, None)


def test_counting_restarts_after_expired_lock_and_unknown_users_look_the_same(environment):
    engine, _users = environment
    username = existing_user(engine, "FACTORY_REVIEWER", STRONG)
    with TestClient(app, client=("127.0.0.1", 50331)) as client:
        for _ in range(5):
            login(client, username, "wrong-password-1")
        advance_lock_clock(engine, username, timedelta(minutes=15))
        # Former rule: the first failure after expiry re-locked at once (6 >= 5).
        assert login(client, username, "wrong-password-1").json() == LOCKED_BODY
        state = credential(engine, username)
        assert (state["failed_attempts"], state["locked_until"]) == (1, None)
        assert login(client, username, STRONG).status_code == 200
        assert login(client, "missing-" + uuid4().hex, "whatever-1").json() == LOCKED_BODY


def test_concurrent_failures_count_individually_and_survive_restart(environment):
    from app.core import db as db_module

    engine, _users = environment
    username = existing_user(engine, "FACTORY_VIEWER", STRONG)

    def attempt(index):
        with TestClient(app, client=("127.0.0.1", 50400 + index)) as client:
            return login(client, username, f"wrong-password-{index}").status_code

    with ThreadPoolExecutor(max_workers=10) as pool:
        assert list(pool.map(attempt, range(10))) == [401] * 10
    failures = events(engine, username, "LOGIN_FAILURE")
    assert len(failures) == 10
    assert sum(row["metadata"]["counted"] for row in failures) == 5
    assert sum(row["metadata"]["lock_started"] for row in failures) == 1
    state = credential(engine, username)
    assert state["failed_attempts"] == 5 and state["locked"] is True

    # Counter and lock are database state: a fresh connection pool and app lifecycle still see them.
    db_module.engine.dispose()
    with TestClient(app, client=("127.0.0.1", 50420)) as restarted:
        assert login(restarted, username, STRONG).status_code == 401
        advance_lock_clock(engine, username, timedelta(minutes=15))
        assert login(restarted, username, STRONG).status_code == 200


def test_system_administrator_needs_twelve_characters(environment):  # noqa: F811
    engine, _users = environment
    admin = existing_user(engine, "SYSTEM_ADMIN", "Admin-2026x")  # eleven characters
    with TestClient(app, client=("127.0.0.1", 50331)) as client:
        body = login(client, admin, "Admin-2026x").json()["data"]
        assert body["user"]["must_change_password"] is True
        client.headers["X-CSRF-Token"] = client.cookies["rp1_csrf"]
        short = client.post("/api/v1/auth/change-password",
                            json=dict(current_password="Admin-2026x", new_password="Admin-2026-y"[:11]))
        assert short.status_code == 422
        assert short.json()["error"]["message"] == "新密码至少 12 位，且不能全是数字（系统管理员）。"
        client.post("/api/v1/auth/change-password",
                    json=dict(current_password="Admin-2026x", new_password="Admin-2026-long")).raise_for_status()
    assert [row["metadata"] for row in events(engine, admin, "PASSWORD_CHANGE_REQUIRED")] == [
        {"reason": "PASSWORD_POLICY", "policy": "MIN_12_NOT_ALL_DIGITS"}]
    with TestClient(app, client=("127.0.0.1", 50332)) as again:
        assert login(again, admin, "Admin-2026-long").json()["data"]["user"]["must_change_password"] is False
