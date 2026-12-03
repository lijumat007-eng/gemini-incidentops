"""
Turn any alert source's payload into an IncidentOps incident, from config/alert_sources.yaml (no code per source).

    map_alert("servicenow", source_cfg, payload) -> MappedAlert(job_id=..., business_date=..., ...)

Field specs (see the YAML header): a path string, or {from, regex, map, default}. Paths accept an exact key
("cmdb_ci.name", as ServiceNow returns dot-walked fields) or a dotted walk through dicts and list indexes
("alerts.0.labels.job"). ServiceNow reference fields ({"value", "display_value"}) yield their display value.
"""
import datetime as dt
import hashlib
import json
import re
from typing import Any

import yaml
from pydantic import BaseModel, Field

SEVERITIES = {"P1", "P2", "P3"}


class PollConfig(BaseModel):
    enabled: bool = False
    interval_sec: int = 30
    query: str = ""
    fields: list[str] = Field(default_factory=list)
    limit: int = 5
    history_query: str = ""
    history_limit: int = 25


class AlertSourceConfig(BaseModel):
    fields: dict[str, Any] = Field(default_factory=dict)
    links_servicenow: bool = False
    # ServiceNow assignment group IncidentOps works for. A linked ticket moved to another group is handed off.
    owner_group: str = ""
    poll: PollConfig = Field(default_factory=PollConfig)


class MappedAlert(BaseModel):
    idempotency_key: str
    job_id: str
    business_date: str
    service_name: str = ""
    title: str
    description: str
    severity: str = "P2"
    project_id: str | None = None
    external_id: str = ""
    external_number: str = ""
    external_state: str = ""


class AlertMappingError(ValueError):
    """The payload lacks a required field (e.g. no job could be found)."""


def load_alert_sources(config_dir: Any) -> dict[str, AlertSourceConfig]:
    from pathlib import Path

    path = Path(config_dir) / "alert_sources.yaml"
    if not path.exists():
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return {name: AlertSourceConfig(**(cfg or {})) for name, cfg in (data.get("sources") or {}).items()}


def _scalar(value: Any) -> Any:
    if isinstance(value, dict) and ("display_value" in value or "value" in value):
        return value.get("display_value") or value.get("value")
    return value


def get_path(payload: Any, path: str) -> Any:
    """Exact key first (ServiceNow dot-walked fields), then a dotted walk through dicts and list indexes."""
    if isinstance(payload, dict) and path in payload:
        return _scalar(payload[path])
    cur = payload
    for part in path.split("."):
        if isinstance(cur, dict):
            cur = cur.get(part)
        elif isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
            cur = cur[int(part)]
        else:
            return None
        if cur is None:
            return None
    return _scalar(cur)


def _resolve(spec: Any, payload: Any) -> str:
    if spec is None:
        return ""
    if isinstance(spec, str):
        value = get_path(payload, spec)
        return "" if value is None else str(value).strip()
    paths = spec.get("from") or []
    paths = [paths] if isinstance(paths, str) else list(paths)
    pattern = re.compile(spec["regex"]) if spec.get("regex") else None
    result = ""
    for path in paths:
        value = get_path(payload, path)
        if value is None or str(value).strip() == "":
            continue
        text = str(value).strip()
        if pattern:
            m = pattern.search(text)
            if not m:
                continue
            text = m.group(1) if m.groups() else m.group(0)
        result = text
        break
    if result and spec.get("map"):
        mapping = {str(k).lower(): str(v) for k, v in spec["map"].items()}
        result = mapping.get(result.lower(), result)
    if not result and spec.get("default") is not None:
        default = str(spec["default"])
        result = dt.date.today().isoformat() if default == "today" else default
    return result


def map_alert(source: str, cfg: AlertSourceConfig, payload: dict[str, Any]) -> MappedAlert:
    f = {name: _resolve(spec, payload) for name, spec in cfg.fields.items()}
    job_id = f.get("job_id", "")
    if not job_id:
        raise AlertMappingError(f"{source}: no job could be found in the payload (fields.job_id)")
    title = f.get("title") or f"{source} alert for {job_id}"
    severity = (f.get("severity") or "P2").upper()
    if severity not in SEVERITIES:
        severity = "P2"
    external_id = f.get("external_id", "")
    if not external_id:
        external_id = hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()[:16]
    return MappedAlert(
        idempotency_key=f"{source}-{external_id}",
        job_id=job_id,
        business_date=f.get("business_date") or dt.date.today().isoformat(),
        service_name=f.get("service_name", ""),
        title=title,
        description=f.get("description") or title,
        severity=severity,
        project_id=f.get("project_id") or None,
        external_id=external_id,
        external_number=f.get("external_number", ""),
        external_state=f.get("external_state", ""),
    )
