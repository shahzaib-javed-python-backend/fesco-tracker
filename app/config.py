import re
import warnings

from pydantic_settings import BaseSettings, SettingsConfigDict


DEFAULT_SECRET_KEY = "change-me-in-production"
REFERENCE_RE = re.compile(r"^[0-9]{14}$", flags=re.ASCII)


def is_valid_reference_no(value: str | None) -> bool:
    """Return True when value is exactly 14 ASCII digits."""
    return bool(value) and bool(REFERENCE_RE.match(value))


def mask_reference(ref_no: str | None) -> str:
    """Mask a reference number so logs never show all digits."""
    if not ref_no:
        return "****"
    text = str(ref_no)
    if len(text) <= 6:
        return "*" * len(text)
    return f"{text[:4]}****{text[-2:]}"


def validate_production_settings(
    debug: bool,
    allowed_origins: list[str],
    secret_key: str,
) -> None:
    """Reject unsafe production settings at startup."""
    if debug:
        return

    if any("*" in origin for origin in allowed_origins):
        raise RuntimeError(
            "ALLOWED_ORIGINS must not contain wildcard '*' when DEBUG=False"
        )

    if not secret_key or secret_key == DEFAULT_SECRET_KEY:
        warnings.warn(
            "SECRET_KEY is using the default value. "
            "Set a strong SECRET_KEY in production.",
            RuntimeWarning,
            stacklevel=2,
        )


class Settings(BaseSettings):
    """Application settings loaded from .env file."""
    
    # App Info
    app_name: str = "FESCO Bill Tracker"
    app_version: str = "1.0.0"
    debug: bool = False
    demo_mode: bool = False
    public_base_url: str = "http://localhost:8000"
    public_history_enabled: bool = False
    
    # Database
    database_url: str = "sqlite:///./fesco_tracker.db"
    
    # JWT (future use)
    secret_key: str = DEFAULT_SECRET_KEY
    algorithm: str = "HS256"
    access_token_expire_minutes: int = 30
    
    # Cache
    cache_ttl_minutes: int = 10
    
    # FESCO Scraper
    fesco_timeout: int = 15
    
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )


# Global settings instance
settings = Settings()