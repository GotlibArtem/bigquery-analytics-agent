"""Application settings. The only place that reads environment variables."""

from functools import lru_cache
from pathlib import Path

from pydantic import AliasChoices, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[2]
MIN_SALT_LENGTH = 32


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
    # Free tier, measured 2026-11-24..26: flash-lite answers in ~1 s with 500 requests/day
    # (about 120 analytics questions); flash queues for 60-80 s, often returns 503 and is
    # capped at 20 requests/day. So lite is primary and flash is only a fallback.
    # ("gemini-flash-lite-latest" is the same model and quota, so it is no fallback.)
    model: str = "gemini-3.5-flash-lite"
    fallback_models: list[str] = ["gemini-3.5-flash"]
    model_timeout_s: float = 90.0  # per model request; a hung call must not hang the turn
    # Gemini backend: AI Studio API key (prototype default) or Vertex AI (production path:
    # IAM instead of keys, regional residency, higher quotas). Same code, config only.
    use_vertexai: bool = Field(
        default=False,
        validation_alias=AliasChoices("AGENT_USE_VERTEXAI", "GOOGLE_GENAI_USE_VERTEXAI"),
    )
    vertex_location: str = "global"
    # Optional, for development only: a "claude-*" model name switches to Anthropic via
    # ADK's native AnthropicLlm (`uv sync --extra claude`). Reviewers use Gemini.
    anthropic_api_key: SecretStr | None = Field(
        default=None,
        validation_alias=AliasChoices("AGENT_ANTHROPIC_API_KEY", "ANTHROPIC_API_KEY"),
    )

    # --- Safety ---
    pseudonym_salt: SecretStr = SecretStr("")  # required: validated below, fails closed

    # --- Budgets (per user turn, both agents together) ---
    max_llm_calls_per_turn: int = 8  # then tools are refused and the model must answer
    max_llm_calls_hard: int = 12  # ADK RunConfig backstop per invocation
    max_tool_calls: int = 10
    max_sql_corrections: int = 3
    compaction_token_threshold: int = 30_000  # summarize older events beyond this

    # --- Reports / delete flow ---
    deletion_plan_ttl_s: int = 300
    undo_window_days: int = 30

    # --- Paths ---
    users_config: Path = PROJECT_ROOT / "config" / "users.yaml"
    metrics_config: Path = PROJECT_ROOT / "config" / "metrics.yaml"
    db_path: Path = PROJECT_ROOT / "logs" / "agent.sqlite"
    trace_path: Path = PROJECT_ROOT / "logs" / "traces.jsonl"

    @field_validator("pseudonym_salt")
    @classmethod
    def salt_is_strong(cls, value: SecretStr) -> SecretStr:
        # Without a secret salt customer_key = SHA256(user_id) is reversible by brute force.
        if len(value.get_secret_value()) < MIN_SALT_LENGTH:
            raise ValueError(
                f"AGENT_PSEUDONYM_SALT must be at least {MIN_SALT_LENGTH} characters. "
                'Generate one: python -c "import secrets; print(secrets.token_hex(32))"'
            )
        return value


@lru_cache
def get_settings() -> Settings:
    return Settings()
