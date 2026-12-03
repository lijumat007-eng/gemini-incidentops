import asyncio
import logging
import re
import shlex
from html import unescape
from typing import Any

import httpx

from app.config import Settings
from app.config_loader import ProjectConfig
from app.models import EvidenceReference, TriageResult

logger = logging.getLogger(__name__)

_HTML_TAG_RE = re.compile(r"<[^>]+>")


def _clean_text(text: str) -> str:
    return re.sub(r"\s+", " ", unescape(_HTML_TAG_RE.sub(" ", text or ""))).strip()


def _extract_snippet(derived: dict[str, Any]) -> str:
    parts: list[str] = []
    for key in ("extractive_segments", "extractive_answers", "snippets"):
        for item in derived.get(key) or []:
            val = item.get("content") or item.get("snippet") or ""
            cleaned = _clean_text(val)
            if cleaned and cleaned not in parts:
                parts.append(cleaned)
    return " | ".join(parts)[:1200]


def _family_keywords(incident_family: str, failed_checks: list[EvidenceReference]) -> list[str]:
    """Focus terms so unrelated business-logic PDFs are filtered out when row checks pinpoint a cause."""
    joined_checks = " ".join(f"{c.source_id} {c.title} {c.snippet}" for c in failed_checks).lower()
    if incident_family == "duplicate_data_load" or "duplicate" in joined_checks:
        return ["duplicate", "upstream_files", "control_total", "reverse_duplicate"]
    if incident_family == "missing_table_mapping":
        return ["missing_table_mapping", "batch_table_registry", "err_map_404", "target_table"]
    if incident_family in {"environmental_transient", "infra_alert"}:
        return ["environmental", "force_success", "rerun", "agent"]
    return []


class ProjectGroundingLoader:
    """Loads per-project Data Federation, RAG Data Store search, and MCP server metadata/toolsets."""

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
        src_names = ", ".join(
            f"{s.get('type')}:{s.get('site') or s.get('dataset') or s.get('table')}" for s in sources
        )
        return EvidenceReference(
            source_id=f"GROUND-{project.project_id}",
            source_type="federation",
            title=f"Scoped Grounding ({project.display_name})",
            snippet=f"Data Federation=[{src_names}] | RAG={info['rag_datastore']} | MCPs={len(info['mcp_servers'])}",
            citation_url=f"grounding://{project.project_id}",
            version="yaml",
        )

    @staticmethod
    def build_scoped_query(
        project: ProjectConfig,
        triage: TriageResult | None,
        failed_checks: list[EvidenceReference],
        job_id: str = "",
    ) -> str:
        """Build a focused query from the classifier's incident_family and any failing SQL row checks."""
        family = triage.incident_family if triage else ""
        check_terms: list[str] = []
        for chk in failed_checks:
            name = chk.title.removeprefix("Data check FAILED:").strip()
            hint = _clean_text(chk.snippet)[:160]
            check_terms.append(f"{name} {hint}".strip())

        parts = [
            project.project_id,
            job_id,
            family.replace("_", " "),
            *check_terms,
        ]
        keywords = _family_keywords(family, failed_checks)
        if keywords:
            parts.append(" ".join(keywords[:4]))
        return " ".join(p for p in parts if p).strip()

    @staticmethod
    def _adc_token() -> str:
        import google.auth
        from google.auth.transport.requests import Request

        creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
        if not creds.valid or not creds.token:
            creds.refresh(Request())
        return str(creds.token)

    async def search_datastore(
        self,
        project: ProjectConfig,
        settings: Settings,
        *,
        triage: TriageResult | None = None,
        failed_checks: list[EvidenceReference] | None = None,
        job_id: str = "",
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> tuple[list[EvidenceReference], dict[str, Any]]:
        """Query the project's Vertex AI Search (Discovery Engine) unstructured datastore, scoped by
        triage classification and failed SQL data checks. Returns (evidence_refs, metadata)."""
        rag = project.grounding.rag or {}
        datastore_id = (getattr(settings, "rag_datastore_id", "") or rag.get("datastore_id") or "").strip()
        meta: dict[str, Any] = {
            "enabled": bool(rag.get("enabled")),
            "datastore_id": datastore_id or None,
            "query": "",
            "hits": 0,
            "docs": [],
        }
        if not rag.get("enabled") or not datastore_id:
            return [], meta
        if transport is None and settings.gemini_mode.lower() not in {"adc", "live"}:
            return [], meta
        if not settings.gcp_project_id:
            return [], meta

        failed = failed_checks or []
        query = self.build_scoped_query(project, triage, failed, job_id=job_id)
        if not query:
            return [], meta
        meta["query"] = query

        location = (getattr(settings, "vertex_search_location", "global") or "global").strip().lower()
        host = (
            "discoveryengine.googleapis.com"
            if location == "global"
            else f"{location}-discoveryengine.googleapis.com"
        )
        url = (
            f"https://{host}/v1/projects/{settings.gcp_project_id}/locations/{location}"
            f"/collections/default_collection/dataStores/{datastore_id}/servingConfigs/default_search:search"
        )
        top_k = max(1, min(int(rag.get("top_k", 3)), 5))
        body = {
            "query": query,
            "pageSize": top_k,
            # Standard-edition Discovery Engine datastores reject extractiveContentSpec (Enterprise-only).
            "contentSearchSpec": {
                "snippetSpec": {"returnSnippet": True},
            },
        }

        try:
            headers = {"Content-Type": "application/json"}
            if transport is None:
                token = await asyncio.to_thread(self._adc_token)
                headers["Authorization"] = f"Bearer {token}"
                headers["X-Goog-User-Project"] = settings.gcp_project_id
            async with httpx.AsyncClient(timeout=10.0, transport=transport) as client:
                resp = await client.post(url, json=body, headers=headers)
                if resp.status_code >= 400:
                    logger.warning(
                        "Vertex AI Search %s returned HTTP %s: %s",
                        datastore_id, resp.status_code, resp.text[:300],
                    )
                    meta["error"] = f"HTTP {resp.status_code}"
                    return [], meta
                payload = resp.json()
        except Exception as exc:
            logger.warning("Vertex AI Search query failed for %s: %s", datastore_id, exc)
            meta["error"] = f"{type(exc).__name__}: {exc}"
            return [], meta

        family = triage.incident_family if triage else ""
        focus_terms = _family_keywords(family, failed)
        refs = self._parse_results(payload.get("results") or [], focus_terms, top_k)
        meta["hits"] = len(refs)
        meta["docs"] = [{"source_id": r.source_id, "title": r.title, "uri": r.citation_url} for r in refs]
        return refs, meta

    @staticmethod
    def _parse_results(
        results: list[dict[str, Any]],
        focus_terms: list[str],
        top_k: int,
    ) -> list[EvidenceReference]:
        parsed: list[tuple[bool, EvidenceReference]] = []
        for idx, entry in enumerate(results, start=1):
            doc = entry.get("document") or {}
            derived = doc.get("derivedStructData") or {}
            link = str(derived.get("link") or doc.get("name") or "")
            raw_title = str(derived.get("title") or link.rsplit("/", 1)[-1] or f"Business Rule Doc {idx}")
            title = _clean_text(raw_title)
            snippet = _extract_snippet(derived)
            if not snippet:
                continue
            haystack = f"{title} {link} {snippet}".lower()
            is_focused = bool(focus_terms and any(term in haystack for term in focus_terms))
            short_id = re.sub(r"[^A-Za-z0-9_-]+", "-", title.removesuffix(".pdf"))[:28].strip("-") or f"DOC-{idx}"
            ref = EvidenceReference(
                source_id=f"DS-{idx:02d}-{short_id}",
                source_type="datastore_rag",
                title=f"Grounded Business Logic: {title}",
                snippet=snippet,
                citation_url=link or None,
                version="gcs-rag",
            )
            parsed.append((is_focused, ref))

        focused = [ref for hit, ref in parsed if hit]
        chosen = focused if focused else [ref for _, ref in parsed]
        return chosen[:top_k]
