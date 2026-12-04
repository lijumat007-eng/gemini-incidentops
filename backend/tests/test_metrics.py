from app.models import ExecutionResult, IncidentRecord, IncidentStatus
from app.tools.metrics import resolution_metrics


def _inc(n, created, end, *, agent="adk-orchestrator", source="servicenow", status=IncidentStatus.VERIFIED_RESOLVED,
         project="p1"):
    return IncidentRecord(
        id=f"INC-{n}", idempotency_key=f"k{n}", project_id=project, job_id="J", business_date="2026-12-04",
        service_name="svc", title="t", description="d", status=status, active_agent=agent, source_system=source,
        created_at=created, updated_at=end,
        execution=ExecutionResult(remedy="r", action_summary="a", post_check_passed=True, post_check_summary="ok",
                                  executed_at=end),
    )


def test_compares_incidentops_with_manual_servicenow_history():
    incidents = [
        # Resolved by IncidentOps: 4 and 6 minutes.
        _inc(1, "2026-12-04T10:00:00+00:00", "2026-12-04T10:04:00+00:00"),
        _inc(2, "2026-12-04T11:00:00+00:00", "2026-12-04T11:06:00+00:00"),
        # Resolved by people in ServiceNow (imported history): 40 and 60 minutes.
        _inc(3, "2026-11-01T10:00:00+00:00", "2026-11-01T10:40:00+00:00", agent="servicenow-sync"),
        _inc(4, "2026-11-02T10:00:00+00:00", "2026-11-02T11:00:00+00:00", agent="servicenow-sync"),
        # Left out: showcase seed, still open, other project.
        _inc(5, "2026-12-04T10:00:00+00:00", "2026-12-04T10:01:00+00:00", source="showcase"),
        _inc(6, "2026-12-04T10:00:00+00:00", "2026-12-04T13:00:00+00:00", status=IncidentStatus.VOICE_BRIDGE_ACTIVE),
        _inc(7, "2026-12-04T10:00:00+00:00", "2026-12-04T10:30:00+00:00", project="p2"),
    ]
    m = resolution_metrics(incidents, project_id="p1")
    assert m["incidentops"] == {"count": 2, "median_minutes": 5.0}
    assert m["manual"] == {"count": 2, "median_minutes": 50.0}
    assert m["speedup"] == 10.0


def test_no_baseline_means_no_speedup():
    m = resolution_metrics([_inc(1, "2026-12-04T10:00:00+00:00", "2026-12-04T10:04:00+00:00")])
    assert m["incidentops"]["count"] == 1
    assert m["manual"] == {"count": 0, "median_minutes": None}
    assert m["speedup"] is None
