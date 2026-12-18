from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


def _bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().casefold() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    app_env: str
    database_url: str
    public_base_url: str
    trendyol_env: str
    trendyol_seller_id: str
    trendyol_api_key: str
    trendyol_api_secret: str
    trendyol_user_agent: str
    trendyol_poll_seconds: int
    auto_send_enabled: bool
    ai_base_url: str
    ai_api_key: str
    ai_model: str
    ai_timeout_seconds: int
    pairing_code_ttl_seconds: int
    token_pepper: str
    auto_reply_error_threshold: int
    auto_reply_hourly_limit: int
    auto_reply_daily_limit: int
    question_retention_days: int
    banned_answer_terms: tuple[str, ...]
    fcm_enabled: bool
    firebase_project_id: str
    firebase_credentials_file: str
    fcm_fid_encryption_key: str
    notification_error_cooldown_seconds: int
    notification_daily_warning_percent: int
    notification_max_attempts: int
    log_level: str

    @property
    def trendyol_configured(self) -> bool:
        return bool(
            self.trendyol_seller_id
            and self.trendyol_api_key
            and self.trendyol_api_secret
            and self.trendyol_user_agent
        )

    @property
    def ai_configured(self) -> bool:
        return bool(self.ai_base_url and self.ai_api_key and self.ai_model)

    @property
    def trendyol_base_url(self) -> str:
        if self.trendyol_env.lower() == "production":
            return "https://apigw.trendyol.com"
        return "https://stageapigw.trendyol.com"

    def validate_production(self) -> None:
        """Fail closed when a production process is started with unsafe defaults."""
        if self.app_env.casefold() != "production":
            return
        errors: list[str] = []
        if not self.database_url.startswith("postgresql+"):
            errors.append("production DATABASE_URL PostgreSQL kullanmalıdır")
        if not self.public_base_url.startswith("https://"):
            errors.append("production PUBLIC_BASE_URL HTTPS olmalıdır")
        if len(self.token_pepper) < 32 or self.token_pepper in {
            "development-only-change-me",
            "replace-with-a-long-random-server-only-value",
        }:
            errors.append("TOKEN_PEPPER en az 32 karakterlik benzersiz bir secret olmalıdır")
        trendyol_parts = (
            self.trendyol_seller_id,
            self.trendyol_api_key,
            self.trendyol_api_secret,
            self.trendyol_user_agent,
        )
        if any(trendyol_parts) and not all(trendyol_parts):
            errors.append("Trendyol yapılandırması kısmi bırakılamaz")
        if self.trendyol_configured and self.trendyol_env.casefold() != "production":
            errors.append("canlı Trendyol bilgileriyle TRENDYOL_ENV=production olmalıdır")
        if self.fcm_enabled:
            if not self.firebase_project_id:
                errors.append("FCM aciksa FIREBASE_PROJECT_ID zorunludur")
            if not self.firebase_credentials_file:
                errors.append("FCM aciksa FIREBASE_CREDENTIALS_FILE zorunludur")
            if len(self.fcm_fid_encryption_key) < 32:
                errors.append("FCM_FID_ENCRYPTION_KEY en az 32 karakter olmalidir")
        if errors:
            raise RuntimeError("Güvensiz production yapılandırması: " + "; ".join(errors))


@lru_cache
def get_settings() -> Settings:
    return Settings(
        app_env=os.getenv("APP_ENV", "development"),
        database_url=os.getenv("DATABASE_URL", "sqlite:///./data/store.db"),
        public_base_url=os.getenv("PUBLIC_BASE_URL", "http://127.0.0.1:8000"),
        trendyol_env=os.getenv("TRENDYOL_ENV", "stage"),
        trendyol_seller_id=os.getenv("TRENDYOL_SELLER_ID", ""),
        trendyol_api_key=os.getenv("TRENDYOL_API_KEY", ""),
        trendyol_api_secret=os.getenv("TRENDYOL_API_SECRET", ""),
        trendyol_user_agent=os.getenv("TRENDYOL_USER_AGENT", ""),
        trendyol_poll_seconds=max(30, _int("TRENDYOL_POLL_SECONDS", 60)),
        # Geri döndürülemez Trendyol cevapları için sunucu seviyesinde kapalı gelir.
        # Policy PILOT/ON olsa bile bu bayrak açık değilse otomatik POST yapılmaz.
        auto_send_enabled=_bool("AUTO_SEND_ENABLED", False),
        ai_base_url=os.getenv("AI_BASE_URL", "https://api.openai.com/v1").rstrip("/"),
        ai_api_key=str(
            os.getenv("AI_API_KEY")
            or os.getenv("GEMINI_API_KEY")
            or os.getenv("OPENAI_API_KEY", "")
        ),
        ai_model=os.getenv("AI_MODEL", ""),
        ai_timeout_seconds=_int("AI_TIMEOUT_SECONDS", 25),
        pairing_code_ttl_seconds=_int("PAIRING_CODE_TTL_SECONDS", 600),
        token_pepper=os.getenv("TOKEN_PEPPER", "development-only-change-me"),
        auto_reply_error_threshold=_int("AUTO_REPLY_ERROR_THRESHOLD", 5),
        auto_reply_hourly_limit=max(1, _int("AUTO_REPLY_HOURLY_LIMIT", 10)),
        auto_reply_daily_limit=max(1, _int("AUTO_REPLY_DAILY_LIMIT", 60)),
        question_retention_days=_int("QUESTION_RETENTION_DAYS", 90),
        banned_answer_terms=tuple(
            value.strip().casefold()
            for value in os.getenv("BANNED_ANSWER_TERMS", "").split(",")
            if value.strip()
        ),
        fcm_enabled=_bool("FCM_ENABLED", False),
        firebase_project_id=os.getenv("FIREBASE_PROJECT_ID", ""),
        firebase_credentials_file=os.getenv("FIREBASE_CREDENTIALS_FILE", ""),
        fcm_fid_encryption_key=os.getenv("FCM_FID_ENCRYPTION_KEY", ""),
        notification_error_cooldown_seconds=max(
            60, _int("NOTIFICATION_ERROR_COOLDOWN_SECONDS", 1800)
        ),
        notification_daily_warning_percent=min(
            100, max(1, _int("NOTIFICATION_DAILY_WARNING_PERCENT", 80))
        ),
        notification_max_attempts=max(1, _int("NOTIFICATION_MAX_ATTEMPTS", 5)),
        log_level=os.getenv("LOG_LEVEL", "INFO"),
    )
