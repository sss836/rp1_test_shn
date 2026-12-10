from __future__ import annotations

from functools import lru_cache
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from app.core.password_policy import violates_password_policy


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_name: str = "RP1 Reliability Platform API"
    app_env: str = "development"
    app_version: str = "1.0.0"
    database_url: str = "postgresql+psycopg://rp1_app:change-this-app-password@postgres:5432/rp1_reliability"
    auth_mode: Literal["session", "development"] = "session"
    dev_user_public_id: str = "00000000-0000-7000-8000-000000000002"
    worker_user_public_id: str = "00000000-0000-7000-8000-000000000001"
    auth_cookie_name: str = "rp1_session"
    auth_csrf_cookie_name: str = "rp1_csrf"
    auth_browser_session_hours: int = Field(default=8, ge=1, le=24)
    auth_cookie_secure: bool | None = None
    service_api_key_hmac_secret: SecretStr = SecretStr(
        "development-only-change-service-api-key-hmac-secret"
    )
    seed_admin_username: str | None = None
    seed_admin_password: SecretStr | None = None
    seed_admin_display_name: str = "本地系统管理员"
    cors_origins: Annotated[list[str], NoDecode] = [
        "http://localhost:5173",
        "http://localhost:8088",
    ]
    mfg_site_integrated: bool = False
    mfg_reader_origin: str = "https://mfg-test.roboparty.com"
    mfg_reader_credentials_file: str = ""
    mfg_reader_ca_file: str = ""
    # Site mode: HMAC secret shared with mfg-api for X-RP1-Internal-Identity; empty disables it.
    mfg_internal_identity_secret_file: str = ""
    worker_poll_seconds: float = 1.0
    showcase_topics_json: str = "[]"
    archive_root: str = "/var/lib/rp1/archives"
    archive_max_chunk_bytes: int = Field(default=4 * 1024**2, ge=1024, le=16 * 1024**2)
    archive_max_file_bytes: int = Field(default=50 * 1024**3, ge=1024, le=50 * 1024**3)
    archive_query_memory_mb: int = Field(default=512, ge=128, le=4096)
    archive_worker_poll_seconds: float = Field(default=2, ge=.1, le=60)
    # Software distribution is independent of measurement archives and disabled
    # until an external persistent directory and trusted Ed25519 public key exist.
    hmi_updates_enabled: bool = False
    hmi_updates_root: str = ""
    hmi_updates_public_key_file: str = ""
    hmi_updates_max_package_bytes: int = Field(default=512 * 1024**2, ge=1024, le=4 * 1024**3)
    hmi_updates_max_manifest_bytes: int = Field(default=16 * 1024, ge=1024, le=64 * 1024)
    motor_parameters_enabled: bool = False
    motor_parameters_root: str = ""
    motor_firmware_enabled: bool = False
    motor_firmware_root: str = ""
    motor_firmware_public_key_file: str = ""
    motor_firmware_resources_enabled: bool = False
    motor_firmware_resources_root: str = ""
    motor_firmware_resources_public_key_file: str = ""
    # Milestone 2 is an isolated connection probe, never a production chat entry.
    assistant_enabled: bool = False
    assistant_pilot_user_ids: Annotated[list[UUID], NoDecode] = []
    assistant_pi_url: str = "http://pi:3000"
    assistant_service_secret_file: str | None = None
    assistant_legacy_probes: bool = False
    assistant_runtime_enabled: bool = False
    assistant_production_enabled: bool = False
    assistant_task_seconds: int = Field(default=120,ge=1,le=120)
    assistant_attachment_root: str = ""
    assistant_source_root: str = "/var/lib/rp1/assistant-source"
    # Verified official CNY peak rates per million tokens. Applying peak rates
    # at all times conservatively bounds spend without guessing holidays.
    assistant_price_valid_until: str = "2026-10-29T00:00:00+08:00"
    assistant_model_provider: str = "deepseek"
    assistant_tokenhub_profile_file: str = ""

    @field_validator("assistant_pilot_user_ids", mode="before")
    @classmethod
    def split_pilot_ids(cls, value: object) -> object:
        if isinstance(value, str):
            return [item.strip() for item in value.split(",") if item.strip()]
        return value

    @property
    def secure_auth_cookie(self) -> bool:
        if self.auth_cookie_secure is not None:
            return self.auth_cookie_secure
        return self.app_env.lower() not in {"development", "dev", "test", "testing"}

    @field_validator("cors_origins", mode="before")
    @classmethod
    def split_origins(cls, value: object) -> object:
        if isinstance(value, str):
            return [item.strip() for item in value.split(",") if item.strip()]
        return value

    @model_validator(mode="after")
    def validate_admin_seed(self) -> Settings:
        has_username = bool(self.seed_admin_username)
        has_password = self.seed_admin_password is not None
        if has_username != has_password:
            raise ValueError(
                "SEED_ADMIN_USERNAME and SEED_ADMIN_PASSWORD must be configured together"
            )
        if has_username:
            username = self.seed_admin_username or ""
            password = self.seed_admin_password.get_secret_value()
            if username != username.strip().lower():
                raise ValueError("SEED_ADMIN_USERNAME must be normalized")
            if violates_password_policy(password, "SYSTEM_ADMIN"):
                raise ValueError(
                    "SEED_ADMIN_PASSWORD must have at least 12 characters and not only digits"
                )
            if self.app_env.lower() not in {"development", "dev", "test", "testing"} and (
                username == "local-admin"
                or password == "RP1-Local-Admin-2026!"
            ):
                raise ValueError(
                    "production must override the local example administrator credentials"
                )
        if (
            self.app_env.lower() not in {"development", "dev", "test", "testing"}
            and self.service_api_key_hmac_secret.get_secret_value()
            == "development-only-change-service-api-key-hmac-secret"
        ):
            raise ValueError(
                "production must override SERVICE_API_KEY_HMAC_SECRET"
            )
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
