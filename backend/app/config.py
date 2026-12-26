from __future__ import annotations

from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict


ROOT_DIR = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(ROOT_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    database_path: str = str(ROOT_DIR / "backend" / "data" / "followup.db")
    invoices_csv_path: str = str(ROOT_DIR / "invoices.csv")
    playbook_json_path: str = str(ROOT_DIR / "playbook.json")

    ms_per_day: int = 60_000
    final_wait_days: int = 3
    confidence_threshold: float = 0.75

    email_dry_run: bool = True
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 587
    imap_host: str = "imap.gmail.com"
    imap_port: int = 993
    gmail_user: str = ""
    gmail_app_password: str = ""
    test_customer_email_override: str = ""
    imap_poll_seconds: int = 20

    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash-lite"
    gemini_complex_model: str = "gemini-3-flash-preview"
    gemini_embedding_model: str = "gemini-embedding-001"

    cors_origins: str = "http://localhost:5173,http://127.0.0.1:5173"


settings = Settings()
