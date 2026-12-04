"""
Time to resolution: incidents IncidentOps resolved vs. tickets people resolved in ServiceNow without it.

Both numbers come from data the app already keeps, so the comparison is real rather than a claimed baseline:
- **IncidentOps**: incidents it took through the workflow to a verified fix. Time runs from when the incident
  was created (the alert or ServiceNow pickup) to when the approved fix was executed.
- **Manual (ServiceNow)**: Resolved tickets imported from the group's ServiceNow history. IncidentOps did not
  work them; time runs from the ticket's creation to its resolution in ServiceNow.

Showcase and other seeded incidents are left out, as are tickets that were cancelled or closed elsewhere.
"""
from __future__ import annotations

from datetime import datetime
from statistics import median
from typing import Any, Iterable

from app.models import IncidentRecord, IncidentStatus

# Set by IncidentWorkflowGraph.import_finished_servicenow_ticket on tickets imported from ServiceNow history.
SERVICENOW_HISTORY_AGENT = "servicenow-sync"
EXCLUDED_SOURCES = {"showcase"}


def _parse(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


def _minutes(start: str | None, end: str | None) -> float | None:
    a, b = _parse(start), _parse(end)
    if a is None or b is None:
        return None
    if (a.tzinfo is None) != (b.tzinfo is None):  # mixed naive/aware timestamps: compare as naive
        a, b = a.replace(tzinfo=None), b.replace(tzinfo=None)
    mins = (b - a).total_seconds() / 60
    return mins if mins >= 0 else None


def _summary(durations: list[float]) -> dict[str, Any]:
    return {
        "count": len(durations),
        "median_minutes": round(median(durations), 1) if durations else None,
    }


def resolution_metrics(incidents: Iterable[IncidentRecord], project_id: str | None = None) -> dict[str, Any]:
    """Median time to resolution for IncidentOps-resolved incidents and for manually resolved ServiceNow tickets."""
    ours: list[float] = []
    manual: list[float] = []
    for inc in incidents:
        if project_id and inc.project_id != project_id:
            continue
        if inc.source_system in EXCLUDED_SOURCES or inc.status != IncidentStatus.VERIFIED_RESOLVED:
            continue
        if inc.active_agent == SERVICENOW_HISTORY_AGENT:
            mins = _minutes(inc.created_at, inc.updated_at)
            if mins is not None:
                manual.append(mins)
        else:
            end = inc.execution.executed_at if inc.execution and inc.execution.executed_at else inc.updated_at
            mins = _minutes(inc.created_at, end)
            if mins is not None:
                ours.append(mins)
    result: dict[str, Any] = {"incidentops": _summary(ours), "manual": _summary(manual), "speedup": None}
    if ours and manual and median(ours) > 0:
        result["speedup"] = round(median(manual) / median(ours), 1)
    return result
