import logging
import re
from fnmatch import fnmatch
from pathlib import Path
from typing import Any
import yaml
from pydantic import BaseModel, Field, field_validator

logger = logging.getLogger(__name__)

PROJECT_ID_PATTERN = r"^[a-z0-9][a-z0-9_-]{1,63}$"


ROOT_DIR = Path(__file__).resolve().parent.parent.parent
DEFAULT_CONFIG_DIR = ROOT_DIR / "config"


class ContextBudgets(BaseModel):
    max_log_chars: int = 3500
    max_db_rows: int = 20
    max_rag_chunks: int = 4
    max_total_prompt_chars: int = 12000


class ModelArmorPolicy(BaseModel):
    enabled: bool = True
    block_prompt_injection: bool = True
    redact_pii: bool = True
    blocked_patterns: list[str] = Field(default_factory=list)


class SQLGuardrailPolicy(BaseModel):
    read_only_only: bool = True
    blocked_keywords: list[str] = Field(default_factory=list)
    max_rows: int = 50


class IncidentFamily(BaseModel):
    """A kind of incident the triage agent may choose. Defaults in global_policies.yaml; projects add their own."""

    name: str
    description: str = ""


DEFAULT_INCIDENT_FAMILIES = [
    IncidentFamily(name="batch_failure", description="A scheduled batch job failed because of the job itself or its data."),
    IncidentFamily(name="db_timeout", description="Database or query timeouts / connection exhaustion."),
    IncidentFamily(name="warehouse_saturated", description="A data warehouse is overloaded (queued queries, slow loads)."),
    IncidentFamily(name="infra_alert", description="Host, network or platform alert that is not a job defect."),
    IncidentFamily(name="environmental_transient", description="The job itself is fine and an environment problem (host/agent restart, network, storage, DNS, maintenance) made it fail."),
    IncidentFamily(name="other_unknown", description="Not an operational incident for this project, or not enough information."),
]


class GlobalPolicies(BaseModel):
    model_defaults: dict[str, str] = Field(default_factory=dict)
    incident_families: list[IncidentFamily] = Field(default_factory=lambda: list(DEFAULT_INCIDENT_FAMILIES))
    context_budgets: ContextBudgets = Field(default_factory=ContextBudgets)
    model_armor: ModelArmorPolicy = Field(default_factory=ModelArmorPolicy)
    sql_guardrail: SQLGuardrailPolicy = Field(default_factory=SQLGuardrailPolicy)


class DatabaseConfig(BaseModel):
    """One of the target application's databases. The project's ``databases`` list is the single source for
    how IncidentOps connects to them and what its agents are told about them."""

    id: str
    driver: str  # sqlite | postgres | snowflake | oracle | bigquery
    description: str = ""  # what this database holds; shown to the agents
    dsn_env: str = ""  # env var / .env key holding the read-only connection (never the DSN itself)
    write_dsn_env: str = ""  # optional limited-write connection, used ONLY by approved fixes
    db_schema: str = ""  # e.g. "bankops": the only schema queries may name
    secret_ref: str = ""
    read_only: bool = True
    allowed_tables: list[str] = Field(default_factory=list)
    schema_glossary: dict[str, str] = Field(default_factory=dict)
    masked_columns: list[str] = Field(default_factory=list)  # values hidden from agents and screens


class DataCheckConfig(BaseModel):
    """An automatic data-quality check run while gathering evidence. The SQL is a read-only SELECT that
    returns rows only when something is wrong (no rows = pass). Params: job_id, business_date."""

    name: str
    description: str
    database: str = ""  # DatabaseConfig.id; default: the first database that has every table the SQL uses
    sql: str
    params: list[str] = Field(default_factory=list)
    jobs: list[str] = Field(default_factory=list)  # job-id patterns this check applies to (empty: all)


class MCPServerConfig(BaseModel):
    name: str
    transport: str = "stdio"
    command: str = ""
    url: str = ""
    enabled: bool = False


class GroundingConfig(BaseModel):
    data_federation: dict[str, Any] = Field(default_factory=dict)
    rag: dict[str, Any] = Field(default_factory=dict)
    mcp_servers: list[MCPServerConfig] = Field(default_factory=list)


EXECUTORS = ("git_pr_and_change", "actions", "close_no_action")
# Older executor names: run as "actions" (and only recorded when the remedy defines no actions).
LEGACY_ACTION_EXECUTORS = {"scheduler_force_success", "scheduler_rerun", "db_config_fix", "data_reverse_duplicate_load"}


class ActionStep(BaseModel):
    """One step of a remedy's fix, run in order after approval (see app/tools/action_runner.py).

    Values available in every step: {job_id} {business_date} {incident_id} {project_id} {service_name}
    {approver} {proposal_id}, the remedy's `params`, and anything an earlier step captured.

      kind: sql      `sql` on `database`'s write login (write_dsn_env). Values are bound as :name
                     parameters, never pasted into the SQL. All SQL steps commit together at the end.
      kind: http     `method` `url` (values URL-encoded), optional `headers` / `json`; {env:NAME} reads a
                     secret from the environment. Only hosts in ACTIONS_ALLOWED_HOSTS are called.
      kind: command  `command` as an argument list (no shell). Values must be plain identifiers.
                     Disabled unless ACTIONS_ALLOW_COMMANDS=true.
    """

    name: str = ""
    kind: str  # sql | http | command
    database: str = ""
    sql: str = ""
    expect_rows: int | None = None  # sql: the statement must affect/return at least this many rows
    capture: str = ""  # store the first column of the first row (sql) or the response JSON (http) under this name
    method: str = "POST"
    url: str = ""
    headers: dict[str, str] = Field(default_factory=dict)
    json_body: dict[str, Any] | None = Field(default=None, alias="json")
    expect_status: list[int] = Field(default_factory=lambda: [200, 201, 202, 204])
    command: list[str] = Field(default_factory=list)
    timeout_sec: float = 30.0

    model_config = {"populate_by_name": True}


class VerifyCheck(BaseModel):
    """A post-check after a live fix: a read-only SELECT (with :name values) on the read login.
    expect: "rows" (at least one row), "no_rows", or a value the first column of the first row must equal."""

    name: str
    database: str = ""
    sql: str
    expect: str = "rows"


class ProposalTemplate(BaseModel):
    """
    One remedy's proposal, rendered with str.format(job_id=..., service_name=..., business_date=..., project_id=...).

    executor decides what approval actually does:
      git_pr_and_change   Git PR + ServiceNow change request (code/config fix)
      actions             run the remedy's `actions` steps (SQL / HTTP / command), then its `verify` checks
      close_no_action     resolve the incident with no change (false alarm / self-recovered)
    """

    description: str = ""  # When this remedy applies; shown to the RCA model and to people choosing a remedy.
    executor: str = "git_pr_and_change"
    # High-confidence diagnoses with this remedy may skip the War Room and go straight to approval.
    direct_when_confident: bool = False
    action_type: str = "git_pr_and_restart"
    target_env: str = "prod"
    title: str = "Apply remediation for {job_id}"
    diff_template: str = ""
    pre_checks: list[str] = Field(default_factory=list)
    rollback_plan: str = "Revert the remediation PR."
    post_checks: list[str] = Field(default_factory=list)
    # Dry-run strategy:
    #   "yaml_registry"     validates a YAML registry patch in a temp sandbox
    #   "terraform_diff"    checks a Terraform diff's format
    #   "scheduler_precheck" reads the audit table: the business date's run must have completed cleanly
    #                       (no error code, OK/SUCCESS status) before a job may be forced to SUCCESS
    #   "none"
    dry_run: str = "none"
    dry_run_params: dict[str, Any] = Field(default_factory=dict)
    # Declarative fix (executor: actions): the steps approval runs, extra values for them, and checks after.
    actions: list[ActionStep] = Field(default_factory=list)
    params: dict[str, Any] = Field(default_factory=dict)
    verify: list[VerifyCheck] = Field(default_factory=list)
    approve_label: str = ""  # button text, e.g. "Approve force success"
    # ServiceNow resolution code when this remedy resolves the ticket. Default: "Solution provided"
    # ("Resolved by change" for a code-fix PR, "No resolution provided" for a no-change close).
    close_code: str = ""
    # A failed pre-check blocks the proposal (not emailed, approval refused). Default: on for scheduler_precheck.
    block_if_precheck_fails: bool | None = None

    @property
    def runs_actions(self) -> bool:
        return self.executor == "actions" or self.executor in LEGACY_ACTION_EXECUTORS

    @property
    def blocks_on_failed_precheck(self) -> bool:
        if self.block_if_precheck_fails is not None:
            return self.block_if_precheck_fails
        return self.dry_run == "scheduler_precheck"


class RemediationConfig(BaseModel):
    """Project-specific investigation & remediation settings (replaces hardcoded project branches)."""

    audit_table: str = "BATCH_RUN_AUDIT"
    # Parameterized read-only SQL; positional params come from audit_params (job_id, business_date).
    audit_query: str = "SELECT * FROM BATCH_RUN_AUDIT WHERE job_id = ? ORDER BY business_date DESC"
    audit_params: list[str] = Field(default_factory=lambda: ["job_id"])
    audit_agent: str = "db-audit-agent"
    infra_agent: str = "infra-autosys-agent"
    # Which job scheduler executes force-success / rerun remedies: "autosys" | "airflow".
    scheduler: str = "autosys"
    # Post-checks for every live `actions` fix (each remedy can add its own `verify`), and whether the audit
    # row must also be clean afterwards. The project's data_checks always run too.
    verify: list[VerifyCheck] = Field(default_factory=list)
    verify_audit_clean: bool = True
    # Legacy single proposal. Still accepted: it becomes the "code_fix_pr" remedy when `remedies` omits it.
    proposal: ProposalTemplate = Field(default_factory=ProposalTemplate)
    # Remedy catalog, keyed by remedy name (e.g. code_fix_pr, force_success, rerun_job, close_no_action).
    remedies: dict[str, ProposalTemplate] = Field(default_factory=dict)
    # Used when the diagnosis doesn't recommend a known remedy.
    default_remedy: str = "code_fix_pr"

    def remedy_catalog(self) -> dict[str, ProposalTemplate]:
        catalog = dict(self.remedies)
        catalog.setdefault("code_fix_pr", self.proposal)
        return catalog

    def remedy(self, name: str | None) -> tuple[str, ProposalTemplate]:
        """The named remedy, or the default one when the name is unknown."""
        catalog = self.remedy_catalog()
        if name in catalog:
            return name, catalog[name]
        fallback = self.default_remedy if self.default_remedy in catalog else "code_fix_pr"
        return fallback, catalog[fallback]


class StakeholderConfig(BaseModel):
    role: str
    email: str


class ProjectConfig(BaseModel):
    project_id: str
    display_name: str
    owner_team: str
    meeting_provider: str = "google_meet"
    meeting_url: str = ""
    stakeholders: list[StakeholderConfig] = Field(default_factory=list)
    service_catalog: list[str] = Field(default_factory=list)
    job_patterns: list[str] = Field(default_factory=list)
    # Optional extra routing: words in an alert's title/description that mean "this project" (e.g. a
    # warehouse or host name), for alerts that carry no job name.
    routing_keywords: list[str] = Field(default_factory=list)
    issue_types: list[str] = Field(default_factory=list)
    databases: list[DatabaseConfig] = Field(default_factory=list)
    data_checks: list[DataCheckConfig] = Field(default_factory=list)
    # Extra incident families for this project (on top of global_policies.yaml). issue_types (names only)
    # count too.
    incident_families: list[IncidentFamily] = Field(default_factory=list)
    # Read-only queries whose results are always shown to the agents at intake (e.g. the job's status in the
    # scheduler, its last runs). Same fields as data_checks; rows are context, not failures.
    context_queries: list[DataCheckConfig] = Field(default_factory=list)
    grounding: GroundingConfig = Field(default_factory=GroundingConfig)
    remediation: RemediationConfig = Field(default_factory=RemediationConfig)
    guardrails: dict[str, Any] = Field(default_factory=dict)
    eval: dict[str, Any] = Field(default_factory=dict)

    @field_validator("project_id")
    @classmethod
    def _validate_project_id(cls, v: str) -> str:
        if not re.fullmatch(PROJECT_ID_PATTERN, v):
            raise ValueError(
                "project_id must be 2-64 chars of lowercase letters, digits, '-' or '_' and start with a letter/digit"
            )
        return v

    def enabled_stdio_mcp_servers(self) -> list[MCPServerConfig]:
        return [m for m in self.grounding.mcp_servers if m.enabled and m.transport == "stdio"]


class ProjectRegistry:
    """Loads global policies and external per-project YAML manifests."""

    def __init__(self, config_dir: Path | str | None = None):
        self.config_dir = Path(config_dir) if config_dir else DEFAULT_CONFIG_DIR
        self.global_policies = self._load_global_policies()
        self._project_files: dict[str, Path] = {}
        self.projects: dict[str, ProjectConfig] = self._load_projects()

    def _load_global_policies(self) -> GlobalPolicies:
        path = self.config_dir / "global_policies.yaml"
        if not path.exists():
            return GlobalPolicies()
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        return GlobalPolicies(**data)

    def _load_projects(self) -> dict[str, ProjectConfig]:
        projects_dir = self.config_dir / "projects"
        loaded: dict[str, ProjectConfig] = {}
        if not projects_dir.exists():
            return loaded
        for file in sorted(projects_dir.glob("*.yaml")):
            data = yaml.safe_load(file.read_text(encoding="utf-8")) or {}
            cfg = ProjectConfig(**data)
            if cfg.project_id in loaded:
                logger.warning("Duplicate project_id '%s' in %s; keeping %s", cfg.project_id, file, self._project_files[cfg.project_id])
                continue
            loaded[cfg.project_id] = cfg
            self._project_files[cfg.project_id] = file
        return loaded

    def incident_families(self, project: "ProjectConfig | None") -> list[IncidentFamily]:
        """The families triage may choose for this project: global ones, then the project's own."""
        out: dict[str, IncidentFamily] = {f.name: f for f in self.global_policies.incident_families}
        if project:
            for f in project.incident_families:
                out[f.name] = f
            for name in project.issue_types:
                out.setdefault(name, IncidentFamily(name=name))
        out.setdefault("other_unknown", IncidentFamily(name="other_unknown", description="None of the above."))
        return list(out.values())

    def list_projects(self) -> list[ProjectConfig]:
        return list(self.projects.values())

    def get_project(self, project_id: str) -> ProjectConfig | None:
        return self.projects.get(project_id)

    def save_project(self, cfg: ProjectConfig) -> ProjectConfig:
        projects_dir = (self.config_dir / "projects").resolve()
        projects_dir.mkdir(parents=True, exist_ok=True)
        # Overwrite the file the project was loaded from (e.g. settlement_batch.yaml) instead of creating a duplicate.
        out_path = self._project_files.get(cfg.project_id) or projects_dir / f"{cfg.project_id}.yaml"
        out_path = out_path.resolve()
        if out_path.parent != projects_dir:
            raise ValueError(f"Refusing to write project config outside {projects_dir}")
        out_path.write_text(
            yaml.safe_dump(cfg.model_dump(), sort_keys=False, allow_unicode=True),
            encoding="utf-8",
        )
        self.projects[cfg.project_id] = cfg
        self._project_files[cfg.project_id] = out_path
        return cfg

    def resolve_project(
        self, job_id: str, service_name: str, preferred_project_id: str | None = None, text: str = "",
    ) -> ProjectConfig | None:
        """Which project owns this incident: an explicit project, else the most specific match across all
        projects: job pattern, then service, then routing keyword (in the title/description).
        None when no project claims it: the incident then goes to a person, never to a guessed project."""
        if preferred_project_id and preferred_project_id in self.projects:
            return self.projects[preferred_project_id]
        projects = list(self.projects.values())
        for cfg in projects:
            if job_id and any(fnmatch(job_id, pat) for pat in cfg.job_patterns):
                return cfg
        for cfg in projects:
            if service_name and service_name in cfg.service_catalog:
                return cfg
        lowered = (text or "").lower()
        for cfg in projects:
            if lowered and any(k.lower() in lowered for k in cfg.routing_keywords if k.strip()):
                return cfg
        return None
