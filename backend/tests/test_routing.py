"""
Which project owns an incident: job pattern, then service, then routing keyword. If none claims it, it goes to a
person as "unassigned". It is never given another project's databases and remedies by default.
"""
from app.config import settings
from app.config_loader import ProjectRegistry

SECRET = {"X-Webhook-Secret": settings.webhook_secret}


def test_routing_order_and_no_silent_fallback(config_dir):
    reg = ProjectRegistry(config_dir)
    assert reg.resolve_project("AUTOSYS_FX_RECON", "").project_id == "settlement-batch"           # job pattern
    assert reg.resolve_project("WHATEVER", "snowflake-etl-service").project_id == "analytics-snowflake"  # service
    # A job pattern beats a service of another project.
    assert reg.resolve_project("AUTOSYS_FX_RECON", "snowflake-etl-service").project_id == "settlement-batch"
    assert reg.resolve_project("PAYROLL_NIGHTLY", "") is None                                     # nobody's
    assert reg.resolve_project("PAYROLL_NIGHTLY", "", preferred_project_id="analytics-snowflake").project_id == "analytics-snowflake"


def test_routing_keywords(config_dir):
    reg = ProjectRegistry(config_dir)
    reg.projects["analytics-snowflake"].routing_keywords = ["PROD_ANALYTICS_WH"]
    hit = reg.resolve_project("PROD_ANALYTICS_WH", "", text="Snowflake prod_analytics_wh queue overload")
    assert hit.project_id == "analytics-snowflake"
    assert reg.resolve_project("X_Y", "", text="unrelated text") is None


def test_unclaimed_incident_goes_to_a_person_not_a_guessed_project(client):
    inc = client.post("/webhooks/autosys", headers=SECRET, json={
        "idempotency_key": "payroll-1", "job_id": "PAYROLL_NIGHTLY", "business_date": "2026-11-29",
        "title": "Payroll nightly failed", "description": "exit 1"}).json()
    assert inc["project_id"] == "unassigned" and inc["status"] == "ESCALATED"
    assert inc["triage"]["is_in_scope"] is False and "No project claims job 'PAYROLL_NIGHTLY'" in inc["triage"]["rationale"]
    assert not inc["evidence"] or all(e["source_type"] != "data_check" for e in inc["evidence"])
