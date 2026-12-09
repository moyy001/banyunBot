from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Process-only configuration. Secret fields must never be rendered by the Bot."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    app_env: str = "production"
    log_level: str = "INFO"
    telegram_api_id: int = 0
    telegram_api_hash: SecretStr = SecretStr("")
    telegram_bot_token: SecretStr
    telegram_user_session: SecretStr = SecretStr("")
    admin_user_ids_raw: str = Field(default="", validation_alias="ADMIN_USER_IDS")
    database_url: SecretStr
    timezone: str = "Asia/Shanghai"
    temp_dir: Path = Path("/tmp/telegram-relay")
    max_task_concurrency: int = Field(default=8, ge=1, le=100)
    history_prefetch_batches: int = Field(default=32, ge=1, le=1000)
    album_settle_ms: int = Field(default=900, ge=100, le=10_000)
    album_recheck_ms: int = Field(default=800, ge=100, le=10_000)
    max_retry_attempts: int = Field(default=5, ge=1, le=20)
    retry_base_seconds: float = Field(default=2.0, ge=0.1, le=300)
    retry_max_seconds: float = Field(default=120.0, ge=1, le=3600)
    log_retention_days: int = Field(default=30, ge=1, le=3650)
    backup_dir: Path = Path("/data/backups")
    logo_template_dir: Path = Path("/data/logo-templates")
    health_file: Path = Path("/tmp/telegram-relay/healthy")
    stale_processing_minutes: int = Field(default=15, ge=1, le=1440)
    maintenance_interval_seconds: int = Field(default=60, ge=10, le=3600)
    gap_scan_interval_seconds: int = Field(default=30, ge=5, le=3600)
    global_send_min_interval_seconds: float = Field(default=0.25, ge=0, le=60)
    media_snapshot_dir: Path = Path("/data/relay-snapshots")
    account_store_path: Path = Path("/data/accounts/telegram-accounts.json")
    account_assignment_ttl_seconds: int = Field(default=300, ge=30, le=3600)
    max_media_bytes: int = Field(default=2 * 1024 * 1024 * 1024, ge=1, le=4 * 1024 * 1024 * 1024)
    max_task_snapshot_bytes: int = Field(
        default=20 * 1024 * 1024 * 1024, ge=1, le=1024 * 1024 * 1024 * 1024
    )
    max_total_snapshot_bytes: int = Field(default=100 * 1024**3, ge=1, le=10 * 1024**4)
    snapshot_min_free_bytes: int = Field(default=1024**3, ge=0, le=1024**4)
    snapshot_download_concurrency: int = Field(default=2, ge=1, le=16)
    snapshot_retention_days: int = Field(default=7, ge=1, le=3650)
    reconciliation_max_messages: int = Field(default=50_000, ge=100, le=1_000_000)
    ops_alert_admin_id: int | None = None
    ops_alert_queue_minutes: int = Field(default=15, ge=1, le=1440)
    default_notification_mode: str = "private"
    default_notification_channel_id: int | None = None
    admin_web_enabled: bool = False
    admin_web_host: str = "0.0.0.0"
    admin_web_port: int = Field(default=8080, ge=1, le=65535)
    admin_web_token: SecretStr = SecretStr("")
    admin_web_cookie_secure: bool = False
    admin_web_public_url: str = "http://127.0.0.1:8080/admin/"
    ocr_enabled: bool = False
    qr_enabled: bool = True
    logo_enabled: bool = False
    tesseract_lang: str = "eng"
    image_api_enabled: bool = False
    image_api_key: SecretStr = SecretStr("")
    image_api_region: str = "beijing"

    @property
    def admin_user_ids(self) -> frozenset[int]:
        return frozenset(
            int(part.strip()) for part in self.admin_user_ids_raw.split(",") if part.strip()
        )

    @field_validator("default_notification_channel_id", "ops_alert_admin_id", mode="before")
    @classmethod
    def empty_channel_is_none(cls, value: object) -> object:
        return None if value == "" else value

    @field_validator("default_notification_mode")
    @classmethod
    def validate_notification_mode(cls, value: str) -> str:
        allowed = {"private", "channel", "both"}
        if value not in allowed:
            raise ValueError(f"notification mode must be one of {sorted(allowed)}")
        return value


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
