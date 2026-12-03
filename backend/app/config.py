from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict


BASE_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(BASE_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_env: str = "local"
    seed_showcase_on_empty: bool | None = None  # None = auto-seed showcase incidents when app_env=cloudrun & DB is empty
    public_base_url: str = "http://localhost:8000"
    db_path: str = str(BASE_DIR / "data" / "incidentops.db")

    # ServiceNow
    servicenow_mode: str = "mock"  # "mock" | "pdi"
    servicenow_instance_url: str = ""
    servicenow_user: str = ""
    servicenow_password: str = ""

    # Gemini
    gemini_mode: str = "mock"  # "mock" | "live" | "adc"
    gemini_api_key: str = ""
    gcp_project_id: str = "gemini-inc-ops-hackathon"
    gcp_location: str = "global"
    gcp_live_location: str = "us-central1"
    gemini_hydrogen_model: str = "gemini-4-hydrogen"
    gemini_argon_model: str = "gemini-4-argon"
    gemini_live_model: str = "gemini-3.8-live"
    gemini_live_voice: str = "Aoede"
    # Optional Live features. If the Live model rejects them at connect, the War Room falls back to the
    # basic config automatically (see LiveVoiceLink.connect).
    gemini_live_affective_dialog: bool = True  # adapt tone to the speaker's stress/urgency
    gemini_live_proactive_audio: bool = True  # let the model stay quiet on chatter not meant for it
    gemini_live_vad_start_sensitivity: str = "low"  # "low" | "high" | "" (model default); low = fewer noise triggers
    gemini_live_vad_end_sensitivity: str = "high"  # "low" | "high" | ""; high = ends the turn sooner
    gemini_live_vad_silence_ms: int = 700  # silence that ends a spoken turn (0 = model default)
    decisions_api_profile: str = "decision-1"
    # Vertex AI Search (Discovery Engine) unstructured datastore grounding
    vertex_search_location: str = "global"  # "global" | "us" | "eu"
    rag_datastore_id: str = ""  # optional override for project YAML grounding.rag.datastore_id
    # Text agents (triage, RCA, remedy): a call that takes longer is abandoned and the safe fallback is used.
    gemini_call_timeout_sec: int = 120

    # Email & Git PR
    email_mode: str = "mock"  # "mock" | "smtp"
    # Declarative fix actions (remedies with executor: actions; see app/tools/action_runner.py):
    #   "mock"           - render and record the steps, run nothing (default)
    #   anything else    - run them (e.g. "postgres" for the local demo system, "live" in production)
    scheduler_mode: str = "mock"
    actions_allowed_hosts: str = ""  # comma-separated hosts that http actions may call; empty = none
    actions_allow_commands: bool = False  # allow kind: command actions (argument lists, never a shell)
    # Local Postgres demo system (schema bankops). Written by scripts/pg_setup.py.
    bankops_ro_dsn: str = ""  # read-only login, for diagnosis queries
    bankops_fix_dsn: str = ""  # limited write login, used only by approved fixes
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    email_from: str = "incidentops@example.com"
    email_default_to: str = "oncall-sre@example.com"

    git_pr_mode: str = "mock"  # "mock" | "github"
    github_token: str = ""
    github_repo: str = ""

    # Mock email: when EMAIL_MODE=mock, RCA emails (with the signed approve link) are written here as .html files
    email_outbox_dir: str = str(BASE_DIR / "data" / "outbox")

    # Security
    webhook_secret: str = "dev-webhook-secret"
    approval_token_secret: str = "dev-approval-secret"
    approval_token_ttl_minutes: int = 24 * 60
    # When set, privileged endpoints (approve/reject, project admin, learning-card publish) require
    # the X-Operator-Key header. Leave empty for single-user local development.
    operator_api_key: str = ""
    # Comma-separated list of allowed browser origins for CORS.
    cors_origins: str = "http://localhost:8000,http://127.0.0.1:8000"

    @property
    def should_seed_showcase(self) -> bool:
        if self.seed_showcase_on_empty is not None:
            return bool(self.seed_showcase_on_empty)
        return self.app_env.lower() == "cloudrun"

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    def insecure_defaults(self) -> list[str]:
        """Names of security settings still on development defaults."""
        problems = []
        if self.webhook_secret == "dev-webhook-secret":
            problems.append("WEBHOOK_SECRET")
        if self.approval_token_secret == "dev-approval-secret":
            problems.append("APPROVAL_TOKEN_SECRET")
        if not self.operator_api_key:
            problems.append("OPERATOR_API_KEY")
        return problems


settings = Settings()
