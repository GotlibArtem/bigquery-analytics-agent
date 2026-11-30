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
    # Measured 2026-11-24..27 on an AI Studio key: flash-lite answers in ~1 s; flash queues
    # for 60-80 s and often returns 503. So lite is primary and flash is only a fallback.
    # ("gemini-flash-lite-latest" is the same model, so it is no fallback.)
    model: str = "gemini-3.5-flash-lite"
    fallback_models: list[str] = ["gemini-3.5-flash"]
    model_timeout_s: float = 60.0  # per model request; a hung call must not hang the turn
    # The whole turn, whatever retries and fallbacks happen inside it: a chat user waits.
    turn_timeout_s: float = 180.0
    # Gemini backend: AI Studio API key (prototype default) or Vertex AI (production path:
    # IAM instead of keys, regional residency, provisioned throughput). Same code, config only.
    use_vertexai: bool = Field(
        default=False,
        validation_alias=AliasChoices("AGENT_USE_VERTEXAI", "GOOGLE_GENAI_USE_VERTEXAI"),
    )
    vertex_location: str = "global"
    # --- Safety ---
    pseudonym_salt: SecretStr = SecretStr("")  # required: validated below, fails closed
    # k-anonymity: a group that describes fewer customers than this is left out of results.
    min_group_size: int = Field(default=5, ge=2)

    # --- Budgets (per user turn, both agents together) ---
    # A lookup costs 4 LLM calls, an investigation ("why" question: up to 4 queries in one
    # analyst call) 7, a report with two analyst calls 6-8.
    max_llm_calls_per_turn: int = 12  # then tools are refused and the model must answer
    max_llm_calls_hard: int = 16  # ADK RunConfig backstop per invocation
    max_tool_calls: int = 14
    # Analyst runs per turn. A report needs two; one per period, brand or metric is waste.
    max_analyst_calls_per_turn: int = 3
    # --- Cost ---
    # Tokens one user may spend per UTC day before new questions are refused; 0 = no limit.
    # 2,000,000 is about 150 lookups or 60 reports (docs/token-usage.md).
    daily_token_budget: int = Field(default=2_000_000, ge=0)
    # List prices, USD per million tokens (Flash-Lite, November 2026). Used for the cost
    # shown in /metrics and the eval scorecard; they change, so they are configuration.
    price_input_per_mtok: float = 0.30
    price_cached_input_per_mtok: float = 0.03
    price_output_per_mtok: float = 2.50
    max_sql_corrections: int = 3
    compaction_token_threshold: int = 30_000  # summarize older events beyond this

    # --- Reports / delete flow ---
    deletion_plan_ttl_s: int = 300
    undo_window_days: int = 30

    # --- Paths ---
    users_config: Path = PROJECT_ROOT / "config" / "users.yaml"
    metrics_config: Path = PROJECT_ROOT / "config" / "metrics.yaml"
    persona_path: Path = PROJECT_ROOT / "config" / "persona.md"  # edited by non-developers
    golden_bucket_path: Path = PROJECT_ROOT / "knowledge" / "golden_bucket"
    db_path: Path = PROJECT_ROOT / "logs" / "agent.sqlite"
    trace_path: Path = PROJECT_ROOT / "logs" / "traces.jsonl"
    log_path: Path = PROJECT_ROOT / "logs" / "agent.log"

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
