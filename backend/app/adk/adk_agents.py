from typing import Any

from app.adk.callbacks import ModelArmorGuard, make_before_model_callback, make_before_tool_callback
from app.adk.context_scoper import ScopedInvestigationContext
from app.adk.grounding import ProjectGroundingLoader
from app.config_loader import GlobalPolicies, ProjectConfig
from app.connectors.db_connector import DBConnectorFactory


def build_adk_rca_agent(
    project: ProjectConfig,
    policies: GlobalPolicies,
    scoped_ctx: ScopedInvestigationContext,
    default_sqlite_path: str,
) -> Any:
    """
    Constructs a native Google ADK 2.0 LlmAgent dynamically configured for `project`:
    - Model Armor (before_model_callback)
    - SQL DDL/DML Guardrail (before_tool_callback)
    - Scoped read-only DB query tool + enabled MCPToolsets
    """
    from google.adk.agents import LlmAgent

    armor = ModelArmorGuard(policies.model_armor)
    connectors = {
        db.id: DBConnectorFactory.create(
            db_config=db,
            default_sqlite_path=default_sqlite_path,
            blocked_keywords=policies.sql_guardrail.blocked_keywords,
            max_rows=policies.context_budgets.max_db_rows,
        )
        for db in project.databases
    }

    def query_project_db(connector_id: str, sql: str) -> dict[str, Any]:
        """Run a strictly read-only SELECT query against an allowed project table."""
        conn = connectors.get(connector_id)
        if not conn:
            return {"error": f"Unknown connector_id '{connector_id}' for project '{project.project_id}'"}
        try:
            rows = conn.execute_read_only(sql)
            return {"connector_id": connector_id, "rows": rows}
        except PermissionError as exc:
            return {"error": str(exc)}

    grounding_loader = ProjectGroundingLoader()
    tools: list[Any] = [query_project_db, *grounding_loader.build_mcp_toolsets(project)]

    instruction = (
        f"You are the ADK 2.0 RCA Sub-Agent for project '{project.display_name}' ({project.project_id}).\n"
        f"Issue Type: {scoped_ctx.issue_type} | Service: {scoped_ctx.service_name}\n"
        f"Allowed Read-Only Tables: {scoped_ctx.allowed_tables}\n"
        f"Schema Glossary: {scoped_ctx.schema_glossary}\n"
        "Never attempt DDL/DML. Cite every evidence ID in your ranked hypotheses."
    )

    return LlmAgent(
        name=f"rca_{project.project_id.replace('-', '_')}",
        model=policies.model_defaults.get("rca_model", "gemini-4-argon"),
        description=f"Scoped RCA agent for {project.display_name}",
        instruction=instruction,
        tools=tools,
        before_model_callback=make_before_model_callback(armor),
        before_tool_callback=make_before_tool_callback(project, policies.sql_guardrail),
    )
