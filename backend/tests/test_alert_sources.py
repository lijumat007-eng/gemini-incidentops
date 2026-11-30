"""
Alert intake is configuration (config/alert_sources.yaml): any source's payload maps to an incident, ServiceNow
tickets are linked and polled in PDI mode, and resolving sends ServiceNow's required resolution code and notes.
"""
import asyncio

from app.config import settings

SECRET = {"X-Webhook-Secret": settings.webhook_secret}


def _post(client, source, body):
    return client.post(f"/webhooks/{source}", json=body, headers=SECRET)


def test_autosys_webhook_maps_and_dedupes(client):
    body = {"idempotency_key": "as-1", "job_id": "AUTOSYS_FX_RECON", "business_date": "2026-11-26",
            "title": "AUTOSYS_FX_RECON failed", "description": "Agent restarted during a network blip after the job finished."}
    first = _post(client, "autosys", body).json()
    assert first["job_id"] == "AUTOSYS_FX_RECON" and first["project_id"] == "settlement-batch"
    assert first["service_name"] == "settlement-batch-service"  # first service of the project when none is sent
    again = _post(client, "autosys", body).json()
    assert again["id"] == first["id"]


def test_servicenow_ticket_without_custom_fields_is_read_from_its_text(client):
    ticket = {"sys_id": "abc123", "number": "INC0010001", "priority": "1",
              "short_description": "AutoSys P1 Batch Fail: AUTOSYS_EOD_SETTLEMENT exited with code 127",
              "description": "Business date 2026-11-26. Stage 2 could not resolve the target_table handle."}
    inc = _post(client, "servicenow", ticket).json()
    assert inc["job_id"] == "AUTOSYS_EOD_SETTLEMENT" and inc["business_date"] == "2026-11-26"
    assert inc["severity"] == "P1" and inc["servicenow_number"] == "INC0010001"  # linked, not a new ticket
    assert _post(client, "servicenow", ticket).json()["id"] == inc["id"]


def test_a_new_source_is_config_only(client):
    alert = {"groupKey": "g1", "alerts": [{"fingerprint": "fp-9", "labels": {"job": "AUTOSYS_FX_RECON", "severity": "critical"},
                                           "annotations": {"summary": "FX recon failed"}, "startsAt": "2026-11-26T19:04:11Z"}]}
    inc = _post(client, "alertmanager", alert).json()
    assert inc["job_id"] == "AUTOSYS_FX_RECON" and inc["severity"] == "P1" and inc["business_date"] == "2026-11-26"


def test_unknown_source_and_missing_job_are_clear_errors(client):
    assert _post(client, "nagios", {"x": 1}).status_code == 404
    resp = _post(client, "autosys", {"idempotency_key": "nojob", "title": "something broke"})
    assert resp.status_code == 422 and "no job" in resp.json()["detail"]
    assert client.post("/webhooks/servicenow", json={}).status_code == 401  # still needs the secret


def test_poller_picks_up_new_tickets_once(client, monkeypatch):
    poller = client.app.state.servicenow_poller
    tickets = [{"sys_id": "p1", "number": "INC0020001", "priority": "2",
                "short_description": "AUTOSYS_FX_RECON status FAILURE", "u_job_name": "AUTOSYS_FX_RECON",
                "u_business_date": "2026-11-26", "description": "Agent restarted after the job finished."}]
    seen = {}

    async def fake_query(query, fields, limit):
        seen.update(query=query, fields=fields)
        return tickets

    monkeypatch.setattr(type(poller.adapter), "is_pdi", property(lambda self: True))
    monkeypatch.setattr(poller.adapter, "query_incidents", fake_query)
    monkeypatch.setattr(poller.adapter, "update_incident_state", lambda *a, **k: asyncio.sleep(0, {}))
    first = asyncio.run(poller.poll_once())
    assert first[0]["ticket"] == "INC0020001" and first[0]["incident_id"]
    assert "assignment_group.name=IncidentOps Batch SRE" in seen["query"] and "u_job_name" in seen["fields"]
    second = asyncio.run(poller.poll_once())
    assert second[0]["incident_id"] == first[0]["incident_id"]  # deduped on the ticket's sys_id


def test_poll_endpoint_needs_pdi_mode(client):
    assert client.post("/api/servicenow/poll").status_code == 409


def test_resolving_sends_the_resolution_code_and_notes(client, monkeypatch):
    from app.tools.servicenow_adapter import ServiceNowAdapter

    sent = {}

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def patch(self, url, json=None, **kw):
            sent.update(url=url, json=json)

            class R:
                def raise_for_status(self):
                    pass

                def json(self):
                    return {"result": {}}

            return R()

    import app.tools.servicenow_adapter as sn

    monkeypatch.setattr(sn.httpx, "AsyncClient", FakeClient)
    monkeypatch.setattr(settings, "servicenow_mode", "pdi")
    monkeypatch.setattr(settings, "servicenow_instance_url", "https://dev1.service-now.com")
    monkeypatch.setattr(settings, "servicenow_user", "incidentops.integration")
    adapter = ServiceNowAdapter(settings, client.app.state.graph.store)
    asyncio.run(adapter.update_incident_state("SYS1", state="6", work_note="done", close_code="Solution provided",
                                              close_notes="Forced SUCCESS; post-check passed."))
    assert sent["json"] == {"state": "6", "work_notes": "done", "close_code": "Solution provided",
                            "close_notes": "Forced SUCCESS; post-check passed."}
    assert sent["url"].endswith("/api/now/table/incident/SYS1")


def test_servicenow_ticket_with_no_job_goes_to_a_person(client):
    """No custom fields, no job-like word: still an incident (so it isn't re-polled forever), sent to a person."""
    inc = _post(client, "servicenow", {"sys_id": "nj", "number": "INC0030001", "short_description": "Something is slow"}).json()
    assert inc["job_id"] == "UNIDENTIFIED" and inc["project_id"] == "unassigned"
    assert inc["status"] == "ESCALATED" and inc["triage"]["routed_subagent"] == "human-triage"


def test_job_from_the_built_in_correlation_id(client):
    inc = _post(client, "servicenow", {"sys_id": "cid", "number": "INC0030002", "correlation_id": "AUTOSYS_FX_RECON",
                                       "short_description": "Batch failure", "description": "2026-11-26"}).json()
    assert inc["job_id"] == "AUTOSYS_FX_RECON" and inc["project_id"] == "settlement-batch"
