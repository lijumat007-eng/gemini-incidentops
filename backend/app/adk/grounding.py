from typing import Any
import logging
import shlex

from app.config_loader import ProjectConfig
from app.models import EvidenceReference

logger = logging.getLogger(__name__)


class ProjectGroundingLoader:
    """Loads per-project Data Federation, RAG, and MCP server metadata/toolsets."""

    def describe_active_grounding(self, project: ProjectConfig) -> dict[str, Any]:
        fed = project.grounding.data_federation or {}
        rag = project.grounding.rag or {}
        mcps = [
            {"name": m.name, "transport": m.transport, "enabled": m.enabled}
            for m in project.grounding.mcp_servers
        ]
        return {
            "project_id": project.project_id,
            "data_federation_sources": fed.get("sources", []) if fed.get("enabled") else [],
            "rag_datastore": rag.get("datastore_id") if rag.get("enabled") else None,
            "mcp_servers": mcps,
        }

    def build_mcp_toolsets(self, project: ProjectConfig) -> list[Any]:
        """Dynamically instantiate ADK MCPToolset for enabled MCP servers in project YAML."""
        toolsets: list[Any] = []
        for mcp in project.grounding.mcp_servers:
            if not mcp.enabled:
                continue
            try:
                from google.adk.tools.mcp_tool.mcp_toolset import MCPToolset, StdioServerParameters
                if mcp.transport == "stdio" and mcp.command:
                    parts = shlex.split(mcp.command)
                    toolsets.append(
                        MCPToolset(
                            connection_params=StdioServerParameters(command=parts[0], args=parts[1:])
                        )
                    )
            except Exception:
                logger.exception("Could not start MCP toolset '%s' for %s", mcp.name, project.project_id)
                continue
        return toolsets

    def format_federation_note(self, project: ProjectConfig) -> EvidenceReference | None:
        info = self.describe_active_grounding(project)
        sources = info["data_federation_sources"]
        if not sources and not info["rag_datastore"]:
            return None
        src_names = ", ".join(f"{s.get('type')}:{s.get('site') or s.get('dataset') or s.get('table')}" for s in sources)
        return EvidenceReference(
            source_id=f"GROUND-{project.project_id}",
            source_type="federation",
            title=f"Scoped Grounding ({project.display_name})",
            snippet=f"Data Federation=[{src_names}] | RAG={info['rag_datastore']} | MCPs={len(info['mcp_servers'])}",
            citation_url=f"grounding://{project.project_id}",
            version="yaml",
        )
