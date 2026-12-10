"""Password plan A: at least 8 characters, not only digits (backend is authoritative)."""
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from argon2 import PasswordHasher, Type
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.core.auth import RequestActor, get_request_actor
from app.core.config import Settings
from app.core.db import get_db
from app.core.password_policy import PasswordPolicyError, violates_password_policy
from app.main import app
from app.schemas.security import ChangePasswordRequest, Principal, UserCreateRequest
from app.services.auth import AuthService, InvalidCredentialsError

WEAK = ["", "1", "1234567", "abcdefg", "12345678", "001234567890", "１２３４５６７８", "١٢٣٤٥٦٧٨"]
ACCEPTED = ["abcd1234", "1234567a", "Passw0rd", "        ", "工厂账号口令一二", "existing-strong-password-2026!"]


def fast_hasher():
    return PasswordHasher(type=Type.ID, time_cost=1, memory_cost=8192, parallelism=1)


@pytest.mark.parametrize("password", WEAK)
def test_policy_rejects_short_or_digit_only(password):
    assert violates_password_policy(password)
    service = AuthService(Settings(_env_file=None), object(), password_hasher=fast_hasher())  # type: ignore[arg-type]
    with pytest.raises(PasswordPolicyError, match="至少 8 位，且不能全是数字"):
        service.hash_new_password(password)


@pytest.mark.parametrize("password", ACCEPTED)
def test_policy_accepts_eight_with_a_non_digit(password):
    assert not violates_password_policy(password)
    hasher = fast_hasher()
    service = AuthService(Settings(_env_file=None), object(), password_hasher=hasher)  # type: ignore[arg-type]
    assert hasher.verify(service.hash_new_password(password), password)


def test_schemas_leave_policy_to_the_service_but_keep_existing_guards():
    # Requests reach AuthService so every violation gets password_policy_violation.
    assert UserCreateRequest(username="operator", display_name="Operator", role="TEST_EXECUTOR", password="123456").password == "123456"
    assert ChangePasswordRequest(current_password="previous-password", new_password="123456").new_password == "123456"
    with pytest.raises(ValidationError):
        UserCreateRequest(username="operator", display_name="Operator", role="TEST_EXECUTOR", password="")
    with pytest.raises(ValidationError):
        ChangePasswordRequest(current_password="previous-password", new_password="x" * 1025)
    with pytest.raises(ValidationError, match="differ"):
        ChangePasswordRequest(current_password="abcd1234", new_password="abcd1234")


class PasswordRepository:
    def __init__(self, user_id, hasher):
        self.user_id = user_id
        self.hasher = hasher
        self.saved = []

    def lookup_login_credential(self, username):
        return {"user_public_id": self.user_id, "password_hash": self.hasher.hash("previous-password")}

    def change_current_password(self, *args):
        self.saved.append(args)


def _principal(user_id, session_id=None):
    return Principal(id=user_id, username="operator", display_name="Operator", role="FACTORY_VIEWER", kind="HUMAN",
                     session_type="BROWSER", session_id=session_id or uuid4(), must_change_password=True)


def test_password_change_accepts_policy_password_and_clears_flag():
    hasher = fast_hasher()
    user_id, session_id = uuid4(), uuid4()
    repo = PasswordRepository(user_id, hasher)
    service = AuthService(Settings(_env_file=None), repo, password_hasher=hasher)
    result = service.change_password(_principal(user_id, session_id), "previous-password", "abcd1234", "unit-password-change", "127.0.0.1")
    assert result.role == "FACTORY_VIEWER"
    assert result.must_change_password is False
    assert len(repo.saved) == 1 and repo.saved[0][0] == session_id
    assert hasher.verify(repo.saved[0][1], "abcd1234")


@pytest.mark.parametrize("password", ["123456", "1234567", "12345678", "abc1234"])
def test_password_change_rejects_weak_without_saving(password):
    hasher = fast_hasher()
    user_id = uuid4()
    repo = PasswordRepository(user_id, hasher)
    service = AuthService(Settings(_env_file=None), repo, password_hasher=hasher)
    with pytest.raises(PasswordPolicyError):
        service.change_password(_principal(user_id), "previous-password", password, "unit-password-change", None)
    assert repo.saved == []


class Session:
    def __init__(self):
        self.commits = self.rollbacks = 0

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


class LoginRepository:
    """Records the calls AuthService.login makes inside its single transaction."""

    def __init__(self, password, role="FACTORY_VIEWER", must_change=False, locked_until=None):
        self.session = Session()
        self.user_id = uuid4()
        self.calls = []
        self.row = {"user_public_id": self.user_id, "normalized_username": "operator", "display_name": "Operator",
                    "role": role, "principal_kind": "HUMAN", "enabled": True, "must_change_password": must_change,
                    "password_hash": fast_hasher().hash(password), "failed_attempts": 0, "locked_until": locked_until}

    def lookup_login_credential(self, username):
        return self.row

    def record_login_failure(self, *args):
        self.calls.append("failure")

    def record_login_success(self, *args):
        self.calls.append("success")

    def require_password_change(self, user_id, request_id, source_ip):
        assert user_id == self.user_id
        self.calls.append("require_change")
        return True

    def create_browser_session(self, *args):
        self.calls.append("session")
        return {"session_public_id": uuid4(), "expires_at": datetime.now(timezone.utc) + timedelta(hours=8)}


def _login(repo, password):
    return AuthService(Settings(_env_file=None), repo, password_hasher=fast_hasher()).login(
        "operator", password, "unit-login", "127.0.0.1")


@pytest.mark.parametrize("role,password", [
    ("FACTORY_VIEWER", "123456"), ("FACTORY_REVIEWER", "123456"), ("TEST_EXECUTOR", "123456"),
    ("VIEWER", "12345678"), ("SYSTEM_ADMIN", "123456"), ("SYSTEM_ADMIN", "abcd12345"),
])
def test_existing_weak_password_logs_in_but_must_change(role, password):
    # Every human account; system administrators need twelve characters.
    repo = LoginRepository(password, role=role)
    grant = _login(repo, password)
    assert grant.principal.must_change_password is True
    assert grant.principal.user_view().must_change_password is True
    assert repo.calls == ["success", "require_change", "session"]
    assert repo.session.commits == 1


@pytest.mark.parametrize("role,password,must_change", [
    ("FACTORY_VIEWER", "abcd1234", False),  # compliant password
    ("TEST_EXECUTOR", "abcd1234", False),
    ("SYSTEM_ADMIN", "abcd12345678", False),  # twelve characters for administrators
    ("FACTORY_VIEWER", "123456", True),  # already flagged, nothing to add
    ("SYSTEM_ADMIN", "123456", True),
])
def test_login_does_not_flag_compliant_or_already_flagged_accounts(role, password, must_change):
    repo = LoginRepository(password, role=role, must_change=must_change)
    grant = _login(repo, password)
    assert "require_change" not in repo.calls
    assert grant.principal.must_change_password is must_change


def test_wrong_password_and_active_lock_never_flag_or_create_session():
    repo = LoginRepository("123456")
    with pytest.raises(InvalidCredentialsError):
        _login(repo, "1234567")
    locked = LoginRepository("123456", locked_until=datetime.now(timezone.utc) + timedelta(minutes=15))
    with pytest.raises(InvalidCredentialsError):
        _login(locked, "123456")
    assert repo.calls == ["failure"] and locked.calls == ["failure"]


def test_change_and_admin_create_routes_return_policy_error(monkeypatch):
    import app.api.routes.admin as admin_routes
    import app.api.routes.auth as auth_routes

    actor = RequestActor(public_id=uuid4(), request_id="unit", change_reason="unit", source_ip="127.0.0.1",
                         username="admin", display_name="Admin", role="SYSTEM_ADMIN", principal_kind="HUMAN",
                         session_public_id=uuid4(), session_type="BROWSER", expires_at=None, must_change_password=False)

    class Repo(PasswordRepository):
        created = []

        def create_user(self, **kwargs):
            self.created.append(kwargs)
            raise AssertionError("must not reach the database")

    repo = Repo(actor.public_id, fast_hasher())
    monkeypatch.setattr(admin_routes, "SecurityRepository", lambda session: repo)
    monkeypatch.setattr(auth_routes, "SecurityRepository", lambda session: repo)
    monkeypatch.setitem(app.dependency_overrides, get_request_actor, lambda: actor)
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: object())
    with TestClient(app) as client:
        for password in ("1234567", "12345678"):
            response = client.post("/api/v1/auth/change-password",
                                   json={"current_password": "previous-password", "new_password": password})
            assert response.status_code == 422, response.text
            # The actor is a system administrator, so its own new password needs twelve characters.
            assert response.json()["error"] == {"code": "password_policy_violation",
                                                "message": "新密码至少 12 位，且不能全是数字（系统管理员）。", "details": []}
            response = client.post("/api/v1/admin/users", json={"username": "operator-new", "display_name": "Operator",
                                                                "role": "FACTORY_VIEWER", "password": password})
            assert response.status_code == 422, response.text
            assert response.json()["error"]["code"] == "password_policy_violation"
            assert response.json()["error"]["message"] == "初始密码至少 8 位，且不能全是数字。"
    assert repo.saved == [] and repo.created == []


@pytest.mark.parametrize("password,role,rejected", [
    ("abcd1234", "FACTORY_VIEWER", False),
    ("abcd1234", "TEST_EXECUTOR", False),
    ("abcd1234", "SYSTEM_ADMIN", True),
    ("abcd1234567", "SYSTEM_ADMIN", True),
    ("abcd12345678", "SYSTEM_ADMIN", False),
    ("123456789012", "SYSTEM_ADMIN", True),
    ("１２３４５６７８９０１２", "SYSTEM_ADMIN", True),
])
def test_system_administrators_need_twelve_characters(password, role, rejected):
    assert violates_password_policy(password, role) is rejected


def test_admin_change_and_create_use_the_twelve_character_rule(monkeypatch):
    import app.api.routes.admin as admin_routes
    import app.api.routes.auth as auth_routes

    actor = RequestActor(public_id=uuid4(), request_id="unit", change_reason="unit", source_ip="127.0.0.1",
                         username="admin", display_name="Admin", role="SYSTEM_ADMIN", principal_kind="HUMAN",
                         session_public_id=uuid4(), session_type="BROWSER", expires_at=None, must_change_password=False)

    class Repo(PasswordRepository):
        created = []

        def create_user(self, **kwargs):
            self.created.append(kwargs)
            raise AssertionError("must not reach the database")

    repo = Repo(actor.public_id, fast_hasher())
    monkeypatch.setattr(admin_routes, "SecurityRepository", lambda session: repo)
    monkeypatch.setattr(auth_routes, "SecurityRepository", lambda session: repo)
    monkeypatch.setitem(app.dependency_overrides, get_request_actor, lambda: actor)
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: object())
    message = "密码至少 12 位，且不能全是数字（系统管理员）。"
    with TestClient(app) as client:
        response = client.post("/api/v1/auth/change-password",
                               json={"current_password": "previous-password", "new_password": "abcd1234567"})
        assert response.status_code == 422 and response.json()["error"]["message"] == "新" + message
        response = client.post("/api/v1/admin/users", json={"username": "admin-new", "display_name": "Admin",
                                                            "role": "SYSTEM_ADMIN", "password": "abcd1234567"})
        assert response.status_code == 422 and response.json()["error"]["message"] == "初始" + message
    assert repo.saved == [] and repo.created == []


@pytest.mark.parametrize("password", ["Short-pass1", "123456789012", "RP1-admin"])
def test_seed_admin_password_needs_twelve_characters_and_a_non_digit(monkeypatch, password):
    monkeypatch.delenv("SEED_ADMIN_PASSWORD", raising=False)
    with pytest.raises(ValueError, match="at least 12 characters"):
        Settings(_env_file=None, seed_admin_username="local-admin", seed_admin_password=password)
    assert Settings(_env_file=None, seed_admin_username="local-admin",
                    seed_admin_password="RP1-Local-Admin-2026!").seed_admin_password
