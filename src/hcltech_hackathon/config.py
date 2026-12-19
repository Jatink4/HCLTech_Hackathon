"""Typed application settings, loaded from environment variables / `.env`.

Every tunable lives here so there is exactly one place to look. Secrets are
`SecretStr` so they never appear in reprs or logs.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

# hide_input_in_errors: a bad secret (e.g. a too-short API_KEY) must never be printed in errors.
_ENV = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore",
                          env_ignore_empty=True, hide_input_in_errors=True)


class Settings(BaseSettings):
    model_config = _ENV

    # --- app ---
    app_env: Literal["dev", "prod", "test"] = "dev"
    log_level: str = "INFO"
    db_path: Path = Path("var/tickets.db")
    seed_path: Path = Path("data/tickets.json")

    # --- API security ---
    api_key: SecretStr = Field(..., min_length=16)
    cors_origins: Annotated[list[str], NoDecode] = Field(default_factory=list)

    # --- matching ---
    strong_match_min: float = Field(0.70, ge=0.0, le=1.0)
    possible_match_min: float = Field(0.45, ge=0.0, le=1.0)
    top_k: int = Field(3, ge=1, le=10)

    # --- optional LLM check (Groq). No key -> keyword matching only ---
    groq_api_key: SecretStr | None = None
    groq_model: str = "openai/gpt-oss-120b"
    groq_base_url: str = "https://api.groq.com/openai/v1"
    ai_min_score: float = Field(0.15, ge=0.0, le=1.0)
    ai_min_confidence: int = Field(85, ge=0, le=100)
    ai_timeout_s: float = Field(8.0, gt=0, le=60)

    @field_validator("cors_origins", mode="before")
    @classmethod
    def _split_origins(cls, v: object) -> object:
        if isinstance(v, str):
            return [o.strip() for o in v.split(",") if o.strip()]
        return v

    @model_validator(mode="after")
    def _check(self) -> Settings:
        if self.possible_match_min > self.strong_match_min:
            raise ValueError("POSSIBLE_MATCH_MIN must be <= STRONG_MATCH_MIN")
        if "*" in self.cors_origins:
            raise ValueError("CORS_ORIGINS='*' is not allowed; list explicit origins")
        return self

    @property
    def groq_key(self) -> str | None:
        key = self.groq_api_key.get_secret_value().strip() if self.groq_api_key else ""
        return key or None


class UISettings(BaseSettings):
    """Settings for the Streamlit agent page (separate process from the API)."""

    model_config = _ENV

    api_base_url: str = "http://127.0.0.1:8000"
    api_key: SecretStr = Field(..., min_length=16)
    admin_password: SecretStr = Field(..., min_length=8)
    examples_path: Path = Path("data/new_tickets_example.json")


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]  # values come from env
