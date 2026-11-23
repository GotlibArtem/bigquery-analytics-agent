"""Application settings. The only place that reads environment variables."""

from functools import lru_cache
from pathlib import Path

from pydantic import AliasChoices, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="AGENT_",
        env_file=PROJECT_ROOT / ".env",
        extra="ignore",
    )

    # --- GCP / BigQuery ---
    gcp_project: str | None = Field(
        default=None,
        validation_alias=AliasChoices("AGENT_GCP_PROJECT", "GOOGLE_CLOUD_PROJECT"),
    )
    source_dataset: str = "bigquery-public-data.thelook_ecommerce"
    max_bytes_billed: int = 2 * 10**9
    query_timeout_s: float = 30.0
    max_result_rows: int = 200

    # --- Gemini ---
    google_api_key: SecretStr | None = Field(
        default=None,
        validation_alias=AliasChoices("AGENT_GOOGLE_API_KEY", "GOOGLE_API_KEY"),
    )
    orchestrator_model: str = "gemini-3.5-flash"
    analyst_model: str = "gemini-3.5-flash"
    fallback_model: str = "gemini-3.5-flash-lite"

    # --- Safety ---
    pseudonym_salt: SecretStr = SecretStr("")
    min_group_size: int = 10  # small-group suppression threshold (k)

    # --- Budgets (per user turn) ---
    max_sql_corrections: int = 3
    max_tool_calls: int = 12

    # --- Reports / delete flow ---
    deletion_plan_ttl_s: int = 300
    undo_window_days: int = 30

    # --- Paths ---
    users_config: Path = PROJECT_ROOT / "config" / "users.yaml"
    metrics_config: Path = PROJECT_ROOT / "config" / "metrics.yaml"
    db_path: Path = PROJECT_ROOT / "logs" / "agent.sqlite"
    trace_path: Path = PROJECT_ROOT / "logs" / "traces.jsonl"


@lru_cache
def get_settings() -> Settings:
    return Settings()
